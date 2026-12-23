"""Controller and SQLite integration, with network and Xray process doubles."""
import asyncio
from contextlib import nullcontext
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock, AsyncMock

import pytest
from quota.db import Database
from temo import routed_vpn as rv, vpn_multi as m
from temo.routed import RoutedError
from temo.wan_policy import Policy
from test_vpn_multi import plan, policy, manager, LINK


def test_failover_primary_independent_from_direct_wan(tmp_path):
    v = manager(tmp_path)
    v.multi.ready = {'wan1':m.Path(0), 'wan2':m.Path(1)}
    status = {'policy':{'preferred':'wan1'}, 'wans':[{'name':'wan1'}, {'name':'wan2'}]}
    saved = v.validate(policy(path_mode='failover', primary='wan2'))
    assert v.multi.choices(saved, status) == [(m.Path(1),1)]
    del v.multi.ready['wan2']
    assert v.multi.choices(saved, status) == [(m.Path(0),1)]
    with pytest.raises(ValueError):
        v.validate(policy(path_mode='failover', primary='unknown'))
    with pytest.raises(ValueError):
        v.validate(policy(path_mode='weighted', primary='wan1'))


def test_route_conflict_preflight_does_not_leave_partial_rules():
    kernel = NS(run=Mock(return_value=json.dumps([{'priority':12417, 'protocol':34}])))
    with pytest.raises(RoutedError,match='occupied'):
        m.routing_rules(kernel,[m.Path(0),m.Path(1)])
    assert kernel.run.call_count == 1


def test_midway_failure_unwinds_only_new_rules():
    calls = []
    def command(args):
        calls.append(args)
        if 'show' in args:
            return json.dumps([{'priority':12410, 'protocol':197, 'fwmark':'0x75100000',
                                'fwmask':'0xffff0000','table':3050}])
        if 'add' in args and '12413' in args:
            raise RoutedError('midway')
    with pytest.raises(RoutedError,match='midway'):
        m.routing_rules(NS(run=command),[m.Path(0)])
    assert [a[a.index('pref')+1] for a in calls if 'del' in a] == ['12412','12411']


def test_nft_failure_removes_only_just_added_rules():
    k=NS(profile=plan(),run=Mock(return_value='[]'),_guard_removals=lambda:[],
         nft=Mock(side_effect=RoutedError('nft rejected')))
    with pytest.raises(RoutedError,match='nft rejected'):
        m.install(k,'1.1.1.1',(),[],[],False)
    assert sum('del' in c.args[0] for c in k.run.call_args_list)==8


def test_hold_during_first_probe_before_explicit_fallback(tmp_path,monkeypatch):
    v=manager(tmp_path)
    monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
    v.kernel.present=lambda:True
    v._rules=Mock()
    v._node=AsyncMock(return_value={})
    v.multi.check=AsyncMock()
    v.state,v.phase='waiting','wan'
    status={'policy':{},'wans':[{'name':'wan1','online':True}]}
    asyncio.run(v._tick_multi(v.validate(policy(fallback=True)),(),status))
    assert v._rules.call_args_list[0].args[0]['fallback'] is False
    assert v._rules.call_args_list[-1].args[0]['fallback'] is True


def test_two_nodes_failover_recovery_and_scope(tmp_path,monkeypatch):
    monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
    monkeypatch.setattr(rv,'executable',lambda name:'/test/xray')
    monkeypatch.setattr(m,'TunnelProcess',lambda *a,**kw:NS(start=Mock(),stop=Mock(),running=lambda:True))
    async def test():
        db=Database(str(tmp_path/'test.db'))
        await db.connect()
        try:
            subscriber=await db.create_user('Subscriber')
            bypass=await db.create_user('Skip account',vpn_bypass=True)
            d=await db.upsert_device('02:00:00:00:50:01',user_id=subscriber.id,limit_down_mbps=5,limit_up_mbps=2)
            skip=await db.upsert_device('02:00:00:00:50:02',user_id=subscriber.id)
            await db.update_device(skip.id,vpn_bypass=True)
            await db.upsert_device('02:00:00:00:50:03',user_id=bypass.id)
            await db.add_usage(d.id,'2026-12-13',256,512)
            p=plan()
            wan=NS(profile=p,policy=Policy.parse({},p),probe_url='https://192.0.2.10/')
            health=[{'name':w.name,'online':True,'weight':1} for w in p.wans]
            wan.status=lambda:dict(wans=health,policy=wan.policy.as_dict(),active_paths=['wan1'])
            k=NS(profile=p,run=Mock(return_value='[]'),nft=Mock(),_guard_removals=lambda:[],
                 prepare_xray_tun=lambda **kw:True,present=lambda:True,clear=Mock(),set=Mock())
            v=rv.RoutedVpn(db,wan,tmp_path/'selection.json',kernel=k,process=NS(stop=Mock()))
            v.multi._probe=AsyncMock()
            ids=[]
            for i in (1,2):
                node=await v.save_node(dict(name='test'+str(i),outbound=LINK,endpoint_ipv4=f'203.0.113.{i}'))
                ids.append(node['id'])
            await v.configure(policy(node_id=ids[0],weights={'wan1':70,'wan2':30},wan_nodes={'wan2':ids[1]}))
            assert 'jump budget_up' not in k.nft.call_args.args[0]
            assert json.loads(v.path.read_text())==v.policy
            assert rv.RoutedVpn(db,wan,v.path,kernel=k).policy==v.policy
            await v.tick()
            assert v.state=='connected' and v.multi_choices==[(m.Path(0),70),(m.Path(1),30)]
            s=k.nft.call_args.args[0]
            assert 'random mod 100' in s and '0-69 : jump' in s and '70-99 : jump' in s
            assert skip.mac.lower() in s and '02:00:00:00:50:03' in s and d.mac.lower() not in s
            assert s.count('jump budget_up')==s.count('jump budget_down')==2
            for i,w in enumerate(p.wans):
                node,link,index=v.multi.processes[w.name][1].start.call_args.args
                assert node['endpoint']==f'203.0.113.{i+1}' and link==w and index==i
            with pytest.raises(ValueError):
                await v.remove_node(ids[1])
            with pytest.raises(ValueError):
                await v.configure(policy(node_id=ids[0],wan_nodes={'wan1':99999}))
            assert v.state=='connected' and len(v.multi.ready)==2
            await v.configure(policy(node_id=ids[0],path_mode='failover',primary='wan2'))
            await v.tick()
            assert [r['selected_for_new'] for r in (await v.status())['paths']]==[False,True]
            assert {entry[1].start.call_args.args[0]['endpoint'] for entry in v.multi.processes.values()}=={'203.0.113.1'}
            health[1]['online']=False
            await v.tick()
            assert v.multi_choices==[(m.Path(0),1)]
            health[0]['online']=False
            await v.tick()
            hold=k.nft.call_args.args[0]
            assert v.state=='waiting' and not v.multi.ready
            assert 'jump budget_up' not in hold and 'th dport 53 drop' in hold and 'drop comment' in hold
            assert '02:00:00:00:50:02' in hold and '02:00:00:00:50:03' in hold
            health[0]['online']=health[1]['online']=True
            await v.tick()
            assert v.multi_choices==[(m.Path(1),1)]
            assert '0x75100000 meta mark set' in k.nft.call_args.args[0]
            await v.configure({'mode':'all','node_id':ids[0]})
            assert not v.multi.processes and not (await v.status())['paths']
            assert 'path_mode' not in v.policy and 'primary' not in v.policy
            await v.configure({'mode':'off'})
            assert v.state=='off' and k.clear.called
            assert (await db.get_usage(d.id))['total_bytes']==768
            dev=next(x for x in await db.list_devices() if x.id==d.id)
            assert (dev.user_id,dev.limit_down_mbps,dev.limit_up_mbps)==(subscriber.id,5,2)
        finally:
            await db.close()
    asyncio.run(test())

@pytest.mark.parametrize('wrong',['source','mark',None])
def test_probe_checks_both_routes_before_request(wrong):
    path=m.Path(1)
    def run(cmd,**kw):
        if 'show' in cmd:
            return '[]'
        if 'get' in cmd:
            kind='source' if 'from' in cmd else 'mark'
            return json.dumps([{'dev':'wan0' if wrong==kind else path.tun}])
        assert cmd[0]=='curl' and cmd[cmd.index('--interface')+1]==path.ip
        return '204 '+path.ip
    kernel=NS(run=Mock(side_effect=run),route_tunnel=Mock())
    coro=m.MultiTunnel(kernel,'https://192.0.2.1/')._probe(path,3)
    if wrong:
        with pytest.raises(RoutedError,match='route'):
            asyncio.run(coro)
    else:
        asyncio.run(coro)
    assert sum('get' in call.args[0] for call in kernel.run.call_args_list)==(1 if wrong=='source' else 2)
    assert any(call.args[0][0]=='curl' for call in kernel.run.call_args_list)==(wrong is None)


def test_does_not_admit_removed_path():
    with pytest.raises(ValueError):
        m.ruleset(plan(),'1.1.1.1',(),[m.Path(1)],[(m.Path(0),1)],False)


def test_save_failure_restores_original_direct_policy(tmp_path,monkeypatch):
    monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
    monkeypatch.setattr(rv,'executable',lambda name:'/test/xray')
    monkeypatch.setattr(rv,'replace_file',Mock(side_effect=OSError('write failed')))
    v=manager(tmp_path)
    k=v.kernel=NS(profile=v.wan.profile,run=Mock(return_value='[]'),nft=Mock(),
                  _guard_removals=lambda:[],clear=Mock())
    v._node=AsyncMock(return_value={'backend':'xray'})
    v._direct_macs=AsyncMock(return_value=())
    with pytest.raises(OSError,match='write failed'):
        asyncio.run(v.configure(policy()))
    assert v.policy['mode']=='off' and not v.path.exists() and not v.multi.processes
    k.clear.assert_called_once()
    assert sum('del' in c.args[0] for c in k.run.call_args_list)==8


def test_dead_engine_is_unpublished_before_restarting(tmp_path,monkeypatch):
    v=manager(tmp_path)
    monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
    v.kernel.present=lambda:True
    v._rules=Mock()
    v._node=AsyncMock(return_value={'backend':'xray'})
    v.state,v.phase='connected','connected'
    for i,w in enumerate(v.wan.profile.wans):
        proc=NS(stop=Mock(),running=Mock(return_value=i==1))
        v.multi.processes[w.name]=m.Path(i),proc,(w.interface,w.ip,w.gateway,i)
        v.multi.ready[w.name]=m.Path(i)
    v.multi_published=set(v.multi.ready)
    async def check(w,i,node,timeout):
        assert set(v.multi.ready)=={'wan2'}
        assert v.multi_choices==[(m.Path(1),1)]
    v.multi.check=check
    status={'policy':{},'wans':[{'name':w.name,'online':True} for w in v.wan.profile.wans]}
    v.wan.status=lambda:status
    asyncio.run(v._tick_multi(v.validate(policy()),(),status))


def test_wan_lost_during_probe_cannot_be_published(tmp_path,monkeypatch):
    v=manager(tmp_path)
    monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
    v.kernel.present=lambda:True
    v._rules=Mock()
    v._node=AsyncMock(return_value={'backend':'xray'})
    v.state,v.phase='waiting','wan'
    async def check(w,i,node,timeout):
        v.multi.ready[w.name]=m.Path(i)
        v.multi.processes[w.name]=(m.Path(i),NS(stop=Mock(),running=lambda:True),(w.interface,w.ip,w.gateway,i))
    v.multi.check=check
    status={'policy':{},'wans':[{'name':w.name,'online':True} for w in v.wan.profile.wans]}
    v.wan.status=lambda:{'policy':{},'wans':[{'name':'wan1','online':False},{'name':'wan2','online':True}]}
    asyncio.run(v._tick_multi(v.validate(policy()),(),status))
    assert v.multi_published=={'wan2'} and 'wan1' not in v.multi.processes
