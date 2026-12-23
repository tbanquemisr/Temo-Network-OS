"""The original network snapshot must survive later dashboard enrollments."""
import json
from unittest.mock import Mock
import pytest

from temo.dashboard_wan import build_candidate, DashboardTransaction
from temo.network_transaction import (Transaction, Profile, MANIFEST, NETPLAN, CONFIG,
                                       SERVICES, ACTIVE_WAN, DNSMASQ, GUARD, RoutedError)
from test_multiwan import BASE, request


def setup(root):
    linux = Mock()
    linux.identity.side_effect = lambda device: dict(mac=BASE['interface_macs'].get(device,request()['mac']),
                                                     permanent_mac=True, driver='ether', ifindex=4)
    linux.link_kind.return_value = None
    linux.services.return_value = dict.fromkeys(SERVICES, False)
    linux.forwarding.return_value = 0
    linux.tables.return_value = set()
    for parent in ['etc/netplan','etc/temo','var/lib/temo']:
        (root/parent).mkdir(parents=True)
    bootstrap = root/'etc/netplan/89-temo-desktop-bootstrap.yaml'
    bootstrap.write_text('network:\n  version: 2\n  ethernets:\n    wan0:\n      dhcp4: true\n')
    baseline = bootstrap.read_bytes()
    def transaction(cls):
        return cls(root, linux, boot_id=lambda:'boot')
    tx = transaction(Transaction)
    tx.apply(Profile(BASE), 300)
    tx.confirm()
    assert bootstrap.read_bytes() != baseline
    linux.forwarding.return_value = 1
    linux.services.return_value = dict.fromkeys(SERVICES, True)
    return transaction(DashboardTransaction), bootstrap, baseline


@pytest.mark.parametrize("confirm", [True, False])
def test_desktop_restore_retains_original_baseline(tmp_path, monkeypatch, confirm):
    tx, bootstrap, baseline = setup(tmp_path)
    saved = tmp_path/'var/lib/temo/quota.db'
    saved.write_bytes(b'unrelated persistent account data')
    ident = 'a'*32
    tx.apply(build_candidate(Profile(BASE),request()), 300, dashboard_id=ident)
    if confirm:
        tx.confirm(dashboard_id=ident)
    else:
        tx.revert(dashboard_id=ident)
        assert json.loads((tmp_path/MANIFEST).read_bytes()) == BASE
    assert (tmp_path/NETPLAN).exists()
    assert bootstrap.read_bytes() != baseline
    restored = tx.restore_setup()
    assert restored['phase'] == 'reverted'
    assert bootstrap.read_bytes() == baseline
    for name in (MANIFEST, NETPLAN, GUARD, CONFIG, ACTIVE_WAN, DNSMASQ):
        assert not (tmp_path/name).exists()
    assert saved.read_bytes() == b'unrelated persistent account data'


def test_desktop_restore_refuses_unrelated_netplan_change(tmp_path,monkeypatch):
    tx, bootstrap, _ = setup(tmp_path)
    ident = 'a'*32
    tx.apply(build_candidate(Profile(BASE),request()), 300, dashboard_id=ident)
    tx.confirm(dashboard_id=ident)
    bootstrap.write_bytes(b'unrelated network change')
    old = (tmp_path/MANIFEST).read_bytes()
    with pytest.raises(RoutedError):
        tx.restore_setup()
    assert bootstrap.read_bytes() == b'unrelated network change'
    assert (tmp_path/MANIFEST).read_bytes() == old
    assert tx.status()['phase'] == 'confirmed'


def test_partial_history_must_not_start_desktop_conversion(monkeypatch):
    import easy_setup as setup_menu
    history = {'state':'installed', 'dashboard_wan':True, 'desktop_confirmed':True}
    wizard = Mock()
    monkeypatch.setattr(setup_menu,'get_state',lambda q:history)
    monkeypatch.setattr(setup_menu,'approve',lambda text:True)
    with pytest.raises(ValueError):
        setup_menu.restore_network(wizard)
    assert not wizard.mock_calls


def test_explicit_desktop_restore_in_order(monkeypatch):
    import easy_setup as setup_menu
    history = {'state':'installed', 'dashboard_wan':True, 'desktop_confirmed':True, 'setup_snapshot':True}
    steps = []
    class Wizard:
        def network(self, action): steps.append(('network',action))
        def desktop(self, action): steps.append(('desktop',action))
        def restore(self): steps.append(('legacy','restore'))
    monkeypatch.setattr(setup_menu,'get_state',lambda q:history)
    monkeypatch.setattr(setup_menu,'approve',lambda text:True)
    setup_menu.restore_network(Wizard())
    assert steps == [('network','restore-setup'),('desktop','restore')]
