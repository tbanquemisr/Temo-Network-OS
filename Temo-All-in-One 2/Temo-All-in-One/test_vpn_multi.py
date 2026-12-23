"""Unit/isolated-kernel checks for optional multi-path Xray; no real remote VPN."""
import asyncio, json, os, subprocess, sys
from pathlib import Path as FSPath
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
import pytest
from temo import vpn_multi as m
from temo.routed_vpn import RoutedVpn
from temo.routed import Plan, RoutedError
from temo.vpn_path import engine_config, import_node, TUN, KernelVpn
from temo.wan_policy import Policy, ruleset as wan_ruleset, mark
from test_multiwan import BASE
from test_vpn_fix import LINK


def plan():
    data={**BASE, 'wans': [*BASE['wans'], {'name':'wan2','interface':'wan1','address':'192.168.22.10/24','gateway':'192.168.22.1'}]}
    return Plan(data)

def manager(tmp):
    p=plan(); return RoutedVpn(NS(),NS(profile=p,probe_url='https://1.1.1.1/'),tmp/'policy.json',kernel=NS(),process=NS())

def policy(**kw):
    return {'mode':'all','node_id':1,'path_mode':'weighted',**kw}

def test_legacy_policy_and_off_rollback(tmp_path):
    v=manager(tmp_path)
    assert 'path_mode' not in v.validate({'mode':'all','node_id':1})
    assert 'path_mode' not in v.validate({'mode':'off','path_mode':'weighted','wan_nodes':{'wan1':2}})
    assert v.validate(policy(weights={'wan1':7},wan_nodes={'wan2':2}))['wan_nodes']=={'wan2':2}

@pytest.mark.parametrize('kw',[{'path_mode':'invalid'},{'wan':'wan1'},{'weights':{'bad':1}},{'weights':{'wan1':0}},{'weights':{'wan1':True}},{'weights':{'wan2':10001}},{'wan_nodes':{'wan2':0}},{'wan_nodes':[]},{'weights':None}])
def test_invalid(tmp_path,kw):
    with pytest.raises(ValueError): manager(tmp_path).validate(policy(**kw))

def test_distinct_bindings():
    p=plan(); node=import_node('xray',LINK,'203.0.113.10'); paths=[m.Path(i) for i in range(16)]
    for field in ('tun','ip','mark','table'):
        assert len({getattr(path,field) for path in paths})==16
    assert len({pref for path in paths for pref,_ in path.rules()})==64
    for i,w in enumerate(p.wans):
        path=paths[i]; cfg=engine_config(node,w,i,tun=path.tun,prefix=path.prefix)
        assert cfg['inbounds'][0]['settings']['name']==path.tun
        assert cfg['inbounds'][0]['settings']['gateway']==[path.prefix]
        assert cfg['outbounds'][0]['sendThrough']==w.ip
        assert cfg['outbounds'][0]['streamSettings']['sockopt']=={'interface':w.interface,'mark':mark(i)}
    assert engine_config(node,p.wans[0],0)['inbounds'][0]['settings']['name']==TUN

def test_weighted_sticky_and_no_direct_leak():
    a,b=m.Path(0),m.Path(1); p=plan(); direct=('02:00:00:00:00:09',)
    s=m.ruleset(p,'1.1.1.1',direct,[a,b],[(a,7),(b,3)],False)
    assert 'numgen random mod 10 vmap { 0-6 : jump vpn_pick_0, 7-9 : jump vpn_pick_1 }' in s
    assert 'ct mark & 0xffff0000 == 0x75100000 meta mark set' in s
    assert 'ct mark & 0xffff0000 == 0x75110000 meta mark set' in s
    assert s.index('ct mark & 0xfff00000 == 0x75100000 drop') < s.index('numgen random')
    assert 'ether saddr != { 02:00:00:00:00:09 }' in s and 'dnat ip to 1.1.1.1' in s
    failed=m.ruleset(p,'1.1.1.1',direct,[b],[(b,1)],False)
    assert 'vpn_pick_0' not in failed and 'ct mark & 0xfff00000 == 0x75100000 drop' in failed
    hold=m.ruleset(p,'1.1.1.1',direct,[],[],False)
    assert 'drop' in hold and 'jump choose_path' not in hold
    assert 'drop' not in m.ruleset(p,'1.1.1.1',direct,[],[],True)
    wan=wan_ruleset(p,Policy.parse({'mode':'weighted'},p),{'wan1','wan2'})
    assert wan.index('meta mark & 0xfff00000 == 0x75100000 return') < wan.index('ct mark & 0xfff00000 == 0x75100000 ct mark set')

def test_admission_accounting_uses_existing_chains():
    p=plan(); a,b=m.Path(0),m.Path(1); k=NS(profile=p,_guard_removals=lambda:[],nft=Mock(),run=Mock(return_value='[]'))
    m.install(k,'1.1.1.1',(),[a,b],[(a,1),(b,1)],False)
    s=k.nft.call_args.args[0]
    assert 'oifname != { "temovpn1", "temovpn2" } drop' in s
    assert s.count('jump budget_up')==s.count('jump budget_down')==2
    assert s.count('@approved_pairs')==s.count('@approved_ips')==2
    m.install(k,'1.1.1.1',(),[],[],False)
    s=k.nft.call_args.args[0]; assert 'jump budget_up' not in s and ' drop comment' in s

def test_failover_and_weight_selection():
    v=m.MultiTunnel(NS(),''); a,b=m.Path(0),m.Path(1); v.ready={'wan1':a,'wan2':b}
    st={'policy':{'preferred':'wan1'},'wans':[{'name':'wan1','weight':5},{'name':'wan2','weight':3}]}
    assert v.choices({'path_mode':'weighted','weights':{}},st)==[(a,5),(b,3)]
    assert v.choices({'path_mode':'weighted','weights':{'wan1':7}},st)==[(a,7),(b,3)]
    assert v.choices({'path_mode':'failover'},st)==[(a,1)]
    del v.ready['wan1']; assert v.choices({'path_mode':'failover'},st)==[(b,1)]
    v.ready['wan1']=a; assert v.choices({'path_mode':'failover'},st)==[(a,1)]

def test_failed_probe_stops_only_affected_process():
    p=plan(); v=m.MultiTunnel(NS(prepare_xray_tun=Mock(return_value=True)),''); node=import_node('xray',LINK,'203.0.113.10')
    async def probe(path,timeout):
        if path.index==1: raise RoutedError('down')
    v._probe=probe
    with patch.object(m,'TunnelProcess',side_effect=lambda *args,**kw:NS(start=Mock(),stop=Mock(),running=lambda:True)):
        async def run():
            await asyncio.gather(*(v.check(w,i,node,3) for i,w in enumerate(p.wans)))
            assert list(v.ready)==['wan1'] and 'wan2' in v.errors and 'wan2' not in v.processes
            first=v.processes['wan1'][1]
            v._probe=AsyncMock()
            await asyncio.gather(*(v.check(w,i,node,3) for i,w in enumerate(p.wans)))
            assert set(v.ready)=={'wan1','wan2'} and v.processes['wan1'][1] is first
            first.start.assert_called_once()
            await v.stop(); assert not v.ready and not v.processes
        asyncio.run(run())

def test_reject_foreign_rule():
    k=NS(run=Mock(return_value=json.dumps([{'priority':12410,'protocol':99,'fwmark':'0x75100000','fwmask':'0xffff0000','table':'3050'}])))
    with pytest.raises(RoutedError,match='occupied'): m.routing_rules(k,[m.Path(0)])
    assert k.run.call_count==1

def test_kernel_route_isolation():
    script=FSPath(__file__).with_name('vpn-multi-kernel-lab.py')
    r=subprocess.run(['unshare','-Urn',sys.executable,str(script),str(os.stat('/proc/self/ns/net').st_ino)],capture_output=True,text=True,timeout=20)
    assert r.returncode==0, r.stdout+r.stderr
    assert 'VPN KERNEL ROUTES PASS' in r.stdout
