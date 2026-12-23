import copy, json, os, subprocess, sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest
from temo.dashboard_wan import build_candidate, revision, local_client, launch, DashboardTransaction, adapters, worker
from temo.network_transaction import Profile, Transaction, File, MANIFEST, CONFIG, NETPLAN, ACTIVE_WAN, dump, RoutedError
from temo.routed import Plan, command, LinuxSwitch
from temo.wan_policy import Policy, LinkHealth, WanController, ruleset, mark
from temo import wan_dhcp

BASE={'lan_ports':['lan0'],'lan_address':'10.10.0.1/24','pool_start':'10.10.0.100','pool_end':'10.10.0.200','wans':[{'name':'wan1','interface':'wan0','address':'192.168.11.10/24','gateway':'192.168.11.1'}],'initial_wan':'wan1','dns':['1.1.1.1'],'interface_macs':{'lan0':'02:00:00:00:00:01','wan0':'02:00:00:00:00:02'}}
def request(**kw):
    return {'interface':'enx020000000003','mac':'02:00:00:00:00:03','name':'wan2','address':'dhcp','gateway':'192.168.22.1','upstream_subnet':'192.168.22.0/24','revision':revision(Profile(BASE)),**kw}
def test_append_preserves_existing():
    old=Profile(copy.deepcopy(BASE));p=build_candidate(old,request())
    assert old.manifest==BASE and p.manifest['wans'][:1]==BASE['wans']
    assert p.plan.wans[0]==old.plan.wans[0] and p.plan.lans==old.plan.lans
    assert p.plan.wans[1].table==3001 and p.plan.initial=='wan1'
    net=p.plan.netplan()['network']['ethernets'];new=net[p.plan.wans[1].interface]
    assert net['wan0']==old.plan.netplan()['network']['ethernets']['wan0']
    assert new['dhcp4'] and not new['dhcp4-overrides']['use-routes'] and not new['dhcp4-overrides']['use-dns']
    assert all(r.get('table')==3001 for r in new['routes'])
    assert 'enx020000000003' in p.plan.guard() and '192.168.22.0/24' in p.plan.guard()
    assert 'except-interface=enx020000000003' in p.plan.dnsmasq()
@pytest.mark.parametrize('kw',[{'interface':'lan0'},{'interface':'wan0'},{'mac':'02:00:00:00:00:02'},{'name':'wan1'},{'revision':'bad'},{'gateway':'192.168.11.1','upstream_subnet':'192.168.11.0/24'},{'gateway':'10.10.0.1','upstream_subnet':'10.10.0.0/24'},{'gateway':'192.168.33.1'},{'address':'1.2.3.4/24','upstream_subnet':''},{'interface':'x;id'},{'name':'x\nfoo'},{'mac':'bad'}])
def test_reject_invalid(kw):
    with pytest.raises((RoutedError,ValueError)):build_candidate(Profile(BASE),request(**kw))
def test_static_and_local_access():
    p=build_candidate(Profile(BASE),request(address='192.168.22.10/24',upstream_subnet=''))
    assert p.plan.wans[-1].ip=='192.168.22.10'
    assert local_client('10.10.0.20',p) and not local_client('192.168.22.1',p)
    assert not local_client('::1',p)
def test_modes_and_usb_loss():
    p=build_candidate(Profile(BASE),request()).plan
    assert Policy.parse({},p).candidates(p,{'wan1','wan2'})==['wan1']
    policy=Policy.parse({'mode':'weighted','weights':{'wan1':3,'wan2':1}},p)
    s=ruleset(p,policy,{'wan1','wan2'});assert '0-2 : jump path_0' in s and '3 : jump path_1' in s
    assert 'path_1' not in ruleset(p,policy,{'wan1'})
    f=Policy.parse({'mode':'failover'},p)
    assert f.candidates(p,{'wan2'})==['wan2'] and f.candidates(p,{'wan1','wan2'})==['wan1']
    h=LinkHealth();[h.record(True,1,f) for _ in range(3)];assert h.online
    h.record(False,None,f,link_down=True);assert not h.online
    [h.record(True,1,f) for _ in range(3)];assert h.online

def test_missing_usb_dhcp_does_not_abort():
    p=build_candidate(Profile(BASE),request()).plan
    c=object.__new__(WanController)
    def run(argv):
        if 'addr' in argv:raise RoutedError('missing adapter')
        return '[]'
    c.run=run
    result=wan_dhcp.sync(p,c._status_command)
    assert result==[{'name':'wan2','interface':p.wans[1].interface,'status':'no_lease'}]
    with pytest.raises(RoutedError):
        c.run=lambda argv: (_ for _ in ()).throw(RoutedError('bad rule query'))
        c._status_command(['ip','-j','-4','rule','show'])

def test_identity_mismatch_never_probes():
    p=Profile(BASE).plan;c=object.__new__(WanController);c.expected_macs={'wan0':'02:00:00:00:00:02'}
    c.run=Mock(return_value=json.dumps([{'flags':['LOWER_UP'],'address':'02:00:00:00:00:99'}]))
    assert c._probe(p.wans[0])[:3]==(False,None,True);assert c.run.call_count==1

def test_launch_is_detached_and_bound_to_journal(tmp_path):
    for path in (MANIFEST,'var/lib/temo/network-transaction/journal.json'):
        f=tmp_path/path;f.parent.mkdir(parents=True,exist_ok=True)
        f.write_text(json.dumps(BASE if path==MANIFEST else {'version':1,'phase':'confirmed','installed':True}))
    runner=Mock(return_value=NS(returncode=0))
    r=launch('add',request(),root=tmp_path,runner=runner);argv=runner.call_args.args[0]
    assert argv[0]=='/usr/bin/systemd-run' and '--no-block' in argv and json.loads(argv[-1])==request()
    with pytest.raises(RoutedError):launch('confirm',{'id':r['id']},root=tmp_path,runner=runner)
    assert runner.call_count==1

def test_worker_uses_existing_transaction(tmp_path):
    tx=Mock();tx.root=tmp_path;tx.new_file=lambda b:File(b,uid=os.geteuid(),gid=os.getegid())
    (tmp_path/'var/lib/temo/network-transaction').mkdir(parents=True)
    tx.apply.return_value={'phase':'pending'}
    ident='a'*32;worker('add',ident,request(),tx)
    assert tx.apply.call_args.kwargs['dashboard_id']==ident and tx.apply.call_args.args[1]==300
    tx.confirm.return_value={'phase':'confirmed'};worker('confirm',ident,{'id':ident},tx)
    tx.confirm.assert_called_once_with(dashboard_id=ident)
    tx.revert.side_effect=RoutedError('forced failure')
    with pytest.raises(RoutedError):worker('revert',ident,{'id':ident},tx)
    assert json.loads((tmp_path/'var/lib/temo/network-transaction/dashboard-wan.json').read_text())['phase']=='failed'

def test_existing_config_preserved(monkeypatch):
    import yaml
    from temo.network_transaction import GUARD,DNSMASQ
    old=Profile(BASE);new=build_candidate(old,request());original_net={'network':{'version':2,'ethernets':{'lan0':{'custom':True},'wan0':{'mtu':1400}}}}
    original={CONFIG:File(b'custom-config'),NETPLAN:File(yaml.safe_dump(original_net).encode()),GUARD:File(old.plan.guard().encode()),DNSMASQ:File(b'custom DNS settings\n')}
    staged={CONFIG:File(b'changed-config'),NETPLAN:File(yaml.safe_dump(new.plan.netplan()).encode())}
    monkeypatch.setattr(Transaction,'prepare',lambda *a:({},original,staged,{},set()))
    d=DashboardTransaction();_,_,out,_,_=d.prepare(new,old)
    assert out[CONFIG]==original[CONFIG]
    assert out[DNSMASQ].data==b'custom DNS settings\nexcept-interface=enx020000000003\n'
    net=yaml.safe_load(out[NETPLAN].data)['network']['ethernets']
    assert all(net[k]==v for k,v in original_net['network']['ethernets'].items())
    assert net[new.plan.wans[1].interface]['dhcp4']

def test_actual_kernel_policy_routes():
    # Isolated user+network namespace; no host interface or systemd changes.
    script=Path(__file__).with_name('multiwan-kernel-lab.py')
    result=subprocess.run(['unshare','-Urn',sys.executable,str(script),str(os.stat('/proc/self/ns/net').st_ino)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0, result.stdout+result.stderr
    assert 'KERNEL ROUTES PASS' in result.stdout

@pytest.mark.parametrize('expire',[False,True])
def test_real_journal_restores_baseline(tmp_path,monkeypatch,expire):
    from temo.network_transaction import FILES, GUARD, DNSMASQ, SERVICES
    root=tmp_path;linux=Mock();linux.tables.return_value=set();linux.services.return_value=dict.fromkeys(SERVICES,True);linux.forwarding.return_value=1
    tx=DashboardTransaction(root,linux,elapsed=lambda:clock[0],wall_clock=lambda:1000,boot_id=lambda:'boot')
    clock=[0];tx.journal.path.mkdir(parents=True,mode=0o700)
    old=Profile(BASE);new=build_candidate(old,request());original={};staged={}
    for name in FILES:
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True)
        data=dump(BASE) if name==MANIFEST else b'wan1\n' if name==ACTIVE_WAN else f'old {name}'.encode()
        path.write_bytes(data);original[name]=tx.read(name)
        staged[name]=tx.new_file(dump(new.manifest) if name==MANIFEST else data if name in {ACTIVE_WAN,CONFIG} else b'new')
    tx.journal.write({'version':1,'phase':'confirmed','installed':True})
    monkeypatch.setattr(tx,'prepare',lambda *a:({},original,staged,{},set()))
    monkeypatch.setattr(tx,'preflight',lambda *a:set())
    def live(record,*args):
        record['touched']=True;tx.save(record,'applying');tx.replace(record,staged)
        if not expire:raise RoutedError('injected failed new line')
    monkeypatch.setattr(tx,'apply_live',live)
    ident='b'*32
    if expire:
        assert tx.apply(new,300,dashboard_id=ident)['phase']=='pending'
        with pytest.raises(RoutedError,match='no longer matches'):tx.confirm(dashboard_id='c'*32)
        clock[0]=301;assert tx.watchdog()['phase']=='reverted'
    else:
        with pytest.raises(RoutedError,match='apply reverted'):tx.apply(new,300,dashboard_id=ident)
    assert tx.status()['phase']=='reverted'
    for name,image in original.items():assert tx.read(name)==image
    linux.release_added_wan.assert_called_once_with(new.plan.wans[-1],request()['mac'])
    linux.start_services.assert_called_once()
