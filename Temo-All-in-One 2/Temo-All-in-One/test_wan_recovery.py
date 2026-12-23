"""Use simulated iproute2 responses. Never touch host networking."""
import json

import pytest

from temo import wan_dhcp
from temo.dashboard_wan import build_candidate, revision
from temo.network_transaction import Linux, Profile, RoutedError
from temo.wan_policy import WanController
from test_multiwan import BASE, request


@pytest.fixture(autouse=True)
def fresh_leases(monkeypatch):
    monkeypatch.setattr(wan_dhcp, '_LEASES', {})


class Router:
    def __init__(self):
        self.profile = build_candidate(Profile(BASE), request())
        self.nic = self.profile.plan.wans[-1].interface
        self.macs = dict(self.profile.expected_macs)
        self.defaults = []
        self.addrs = {self.nic: '192.168.22.12'}
        self.actions = []
        self.rules = []
        self.fail_routes = set()
        self.applied = []

    def run(self, argv):
        if 'link' in argv:
            return json.dumps([dict(ifname=dev, address=mac, flags=['LOWER_UP'])
                               for dev, mac in self.macs.items() if 'dev' not in argv or dev == argv[-1]])
        if 'addr' in argv:
            ip = self.addrs.get(argv[-1])
            return json.dumps([{'addr_info': [dict(family='inet', scope='global', local=ip,
                                                  prefixlen=24)] if ip else []}])
        if 'rule' in argv and 'show' in argv:
            return json.dumps(self.rules)
        if 'route' in argv and 'show' in argv:
            return json.dumps(self.defaults)
        if argv[0] == 'nft':
            return '{"nftables":[]}'
        if 'route' in argv and 'get' in argv:
            wan = next(w for w in self.profile.plan.wans if w.ip == argv[-1])
            return json.dumps([{'dev':wan.interface, 'gateway':wan.gateway}])
        if argv[0] == 'curl':
            return '200 ' + argv[argv.index('--interface')+1] + ' 0.2'
        self.actions.append(argv)
        if 'replace' in argv and 'metric' in argv:
            self.defaults = [dict(dev=argv[argv.index('dev')+1], gateway=argv[argv.index('via')+1],
                                  metric=10, protocol='static')]
        elif 'route' in argv and 'replace' in argv and argv[argv.index('dev')+1] in self.fail_routes:
            raise RoutedError('Adapter disconnected')
        return ''

    def controller(self, root):
        manifest = root/'routed.json'
        manifest.write_text(json.dumps(self.profile.manifest))
        return WanController(manifest, root/'active-wan', run=self.run,
                             nft=self.applied.append, network_lock=None)


def test_boot_rebuilds_absent_default(tmp_path, monkeypatch):
    router = Router()
    linux = Linux(tmp_path)
    linux.run = router.run
    monkeypatch.setattr('temo.network_transaction.time.sleep', lambda _: None)
    try:
        linux.restore_wan(router.profile, 'wan1')
    except RoutedError as exc:
        pytest.fail(f'No route was restored: {exc}')
    assert router.defaults == [dict(dev='wan0', gateway='192.168.11.1', metric=10, protocol='static')]


def test_boot_refuses_foreign_default(tmp_path, monkeypatch):
    router = Router()
    router.defaults = [dict(dev='wifi0',gateway='10.3.0.1',metric=10,protocol='static')]
    linux = Linux(tmp_path)
    linux.run = router.run
    monkeypatch.setattr('temo.network_transaction.time.sleep', lambda _: None)
    with pytest.raises(RoutedError):
        linux.restore_wan(router.profile, 'wan1')
    assert not router.actions and router.defaults[0]['dev'] == 'wifi0'


def test_same_name_other_hardware_never_receives_dhcp_routes(tmp_path):
    router = Router()
    router.macs[router.nic] = '02:00:00:00:00:99'
    c = router.controller(tmp_path)
    c.start()
    assert wan_dhcp.learned_ip(router.nic) == ''
    assert not any(router.nic in cmd or '192.168.22.12/32' in cmd for cmd in router.actions)
    assert 'jump path_0' in router.applied[-1]


def test_hot_swap_stops_manual_path_then_recovers(tmp_path):
    router = Router()
    (tmp_path/'active-wan').write_text('wan2')
    c = router.controller(tmp_path)
    c.start()
    assert 'jump path_1' in router.applied[-1]
    router.macs[router.nic] = '02:00:00:00:00:88'
    router.actions.clear()
    c.tick()
    assert c.status()['nics']['messages']
    assert wan_dhcp.learned_ip(router.nic) == ''
    assert 'jump path_' not in router.applied[-1] and 'choose drop' in router.applied[-1]
    assert not any(router.nic in cmd for cmd in router.actions)
    router.macs[router.nic] = request()['mac']
    c.tick()
    assert not c.status()['nics']['messages']
    assert 'jump path_1' in router.applied[-1]


@pytest.mark.parametrize('address', [None, '192.168.33.5', '192.168.22.1', '192.168.22.0', '192.168.22.255'])
def test_manual_dhcp_bad_lease_never_forwarded(tmp_path, address):
    router = Router()
    router.addrs[router.nic] = address
    (tmp_path/'active-wan').write_text('wan2')
    c = router.controller(tmp_path)
    c.start()
    assert wan_dhcp.learned_ip(router.nic) == ''
    assert 'jump path_' not in router.applied[-1] and 'choose drop' in router.applied[-1]


def test_one_failing_lease_does_not_stale_another(tmp_path):
    router = Router()
    router.profile = build_candidate(router.profile, request(
        revision=revision(router.profile),
        interface='usb2', mac='02:00:00:00:00:04', name='wan3',
        upstream_subnet='192.168.33.0/24', gateway='192.168.33.1'))
    router.macs['usb2'] = '02:00:00:00:00:04'
    router.addrs['usb2'] = '192.168.33.11'
    c = router.controller(tmp_path)
    c.start()
    assert wan_dhcp.learned_ip('usb2') == '192.168.33.11'
    router.fail_routes.add(router.nic)
    router.addrs['usb2'] = '192.168.33.12'
    c.tick()
    assert wan_dhcp.learned_ip(router.nic) == ''
    assert wan_dhcp.learned_ip('usb2') == '192.168.33.12'


def test_failed_rule_listing_does_not_duplicate_rules():
    router = Router()
    def runner(argv):
        if 'rule' in argv and 'show' in argv:
            return 1, ''
        return 0, router.run(argv)
    with pytest.raises(RuntimeError):
        wan_dhcp.sync(router.profile.plan, runner)
    assert not router.actions


def test_retry_dhcp_route_publication(monkeypatch):
    router = Router()
    linux = Linux()
    monkeypatch.setattr('temo.network_transaction.time.sleep', lambda _: None)
    monkeypatch.setattr(linux, 'verify_wan_routes', lambda p: None)
    monkeypatch.setattr(linux, 'probe', lambda *args: None)
    failures = [1]
    def execute(argv, **kw):
        if 'replace' in argv and failures:
            return failures.pop(), ''
        return 0, router.run(argv)
    monkeypatch.setattr('temo.network_transaction.execute', execute)
    try:
        linux.verify_uplinks(router.profile)
    except RuntimeError as exc:
        pytest.fail(f'Aborted before DHCP route became available: {exc}')
    assert wan_dhcp.learned_ip(router.nic) == '192.168.22.12'


def test_clear_does_not_modify_replacement_static_wan(tmp_path):
    linux = Linux(tmp_path)
    actions = []
    def kernel(*args):
        if 'rule' in args:
            return []
        if 'route' in args:
            return [dict(dev='wan0', table=3000, dst='default', protocol=4, gateway='192.168.11.1')]
        if 'address' in args:
            return [{'addr_info':[{'local':'192.168.11.10', 'prefixlen':24}]}]
        raise AssertionError(args)
    linux.ip = kernel
    linux.link_kind = lambda dev: 'ether' if dev == 'wan0' else None
    linux.identity = lambda dev: {'mac': '02:00:00:00:00:99'}
    linux.run = actions.append
    linux.clear_profile(Profile(BASE))
    assert not actions


def test_snapshot_reports_initial_wan_even_if_second(tmp_path):
    from temo.dashboard_wan import snapshot
    from temo.network_transaction import Transaction, MANIFEST
    router = Router()
    linux = Linux(tmp_path)
    linux.ip = lambda *args: []
    tx = Transaction(tmp_path, linux)
    tx.journal.path.mkdir(parents=True, mode=0o700)
    tx.journal.write({'version':1, 'phase':'confirmed'})
    (tmp_path/MANIFEST).parent.mkdir(parents=True)
    data = dict(router.profile.manifest, initial_wan='wan2')
    (tmp_path/MANIFEST).write_text(json.dumps(data))
    assert snapshot(tmp_path, linux).get('initial_wan') == 'wan2'


def test_rollback_recognizes_routes_created_from_lease(tmp_path):
    router = Router()
    linux = Linux(tmp_path)
    linux.identity = lambda dev: dict(mac=router.macs[dev])
    linux.link_kind = lambda dev: None
    routes = []
    def command(argv):
        if 'route' in argv and 'replace' in argv:
            # iproute2 defaults to RTPROT_BOOT unless specified.
            proto = argv[argv.index('proto')+1] if 'proto' in argv else 'boot'
            routes.append(dict(dev=router.nic, protocol=proto, table=3001, dst=argv[4],
                               **({'gateway':'192.168.22.1'} if 'via' in argv else {})))
        return 0,router.run(argv)
    wan_dhcp.sync(router.profile.plan,command)
    assert len(routes)==2
    linux.ip = lambda *a: list(routes) if 'route' in a else []
    def delete(argv):
        if 'route' in argv and 'del' in argv:
            routes[:] = [r for r in routes if r['dst'] != argv[4]]
    linux.run = delete
    linux.clear_profile(router.profile)
    assert routes == []
