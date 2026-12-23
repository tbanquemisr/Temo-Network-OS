import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock
from contextlib import nullcontext
import pytest
from quota.db import Database
from quota.shaping import TcShaper, _device_class, _user_class
from temo.routed_vpn import RoutedVpn
import temo.routed_vpn as rv

@pytest.mark.parametrize('mode,accounts,devices,expected',[
 ('off',[],[],()),('all',[],[],('02:00:00:00:00:02','02:00:00:00:00:03')),
 ('selected',[1],[],('02:00:00:00:00:02','02:00:00:00:00:03','02:00:00:00:00:04')),
 ('selected',[],[1,2,3,4],('02:00:00:00:00:02','02:00:00:00:00:03')),
])
def test_scope(mode,accounts,devices,expected):
    async def run():
        db=Database(':memory:'); await db.connect()
        try:
            u1=await db.create_user('one'); u2=await db.create_user('two',vpn_bypass=True); u3=await db.create_user('three')
            for n,u in [(1,u1),(2,u1),(3,u2),(4,u3)]:
                d=await db.upsert_device(f'02:00:00:00:00:{n:02x}', user_id=u.id)
                if n==2: await db.update_device(d.id,vpn_bypass=True)
            m=object.__new__(RoutedVpn); m.database=db
            # Use actual generated ids, not assumed ids (Gateway may be reserved).
            ds={int(d.mac[-2:]): d.id for d in await db.list_devices() if d.mac.startswith('02:00:00:00:00:')}
            ids={1:u1.id,2:u2.id,3:u3.id}
            result=await m._direct_macs({'mode':mode,'account_ids':[ids[i] for i in accounts],'device_ids':[ds[i] for i in devices]})
            assert tuple(x for x in result if x.startswith('02:00:00:00:00:'))==expected
        finally: await db.close()
    asyncio.run(run())

def test_scope_transition(monkeypatch):
    async def run():
        db=Database(':memory:'); await db.connect()
        try:
            user=await db.create_user('test'); d=await db.upsert_device('02:00:00:00:01:01',user_id=user.id); await db.update_device(d.id,vpn_bypass=True)
            m=object.__new__(RoutedVpn); m.database=db; m._lock=asyncio.Lock(); m.policy={'mode':'all','account_ids':[],'device_ids':[],'fallback':False}; m.state='connected'; m._rules=Mock()
            monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
            async def change():
                assert m._rules.call_count==1 and d.mac not in m._rules.call_args.args[1]
                return await db.update_device(d.id,vpn_bypass=False)
            await m.change_device_scope(d.mac,change)
            assert m._rules.call_count==2 and d.mac not in m._rules.call_args.args[1]
        finally: await db.close()
    asyncio.run(run())

def test_preserve_caps():
    async def run():
        db=Database(':memory:'); await db.connect()
        try:
            d=await db.upsert_device('02:00:00:00:02:01',limit_down_mbps=3,limit_up_mbps=1)
            d=await db.upsert_device(d.mac,name='new'); assert (d.limit_down_mbps,d.limit_up_mbps)==(3,1)
            d=await db.upsert_device(d.mac,limit_down_mbps=0); assert (d.limit_down_mbps,d.limit_up_mbps)==(0,1)
        finally: await db.close()
    asyncio.run(run())

def shaper(rows):
    s=object.__new__(TcShaper); s._vpn_active=False; s._ppp=None; s._total_up=100; s._lan_rate_mbps=1000; s.client_subnet='10.10.0.0/23'; s._rate_map=rows; s._fair_sharing=False; s.own_addresses=[]; s.uplink_subnet=''; return s

@pytest.mark.parametrize('field,total,device_cap,account_cap,expected', [('dst',100,3,20,'3mbit'),('src',100,2,5,'2mbit'),('dst',100,30,20,'20mbit'),('dst',100,3,0,'3mbit')])
def test_leaf_caps(field,total,device_cap,account_cap,expected):
    row={'user_id':1,'device_id':2,'down':device_cap,'up':device_cap,'user_down':account_cap,'user_up':account_cap}
    s=shaper([dict(row,ip='10.10.0.100'),dict(row,ip='10.10.0.101')])
    c=s._tree_cmds('lan0',total,field); cid=_device_class(2)
    classes=[x for x in c if 'classid' in x and x[x.index('classid')+1]==cid]
    assert len(classes)==1 and classes[0][classes[0].index('ceil')+1]==expected
    filters=[x for x in c if 'flowid' in x and x[-1]==cid]
    assert len(filters)==2 and {x[-3] for x in filters}=={'10.10.0.100','10.10.0.101'}
    assert classes[0][classes[0].index('parent')+1]==_user_class(1)

def test_two_devices_share_parent():
    rows=[{'user_id':1,'device_id':i,'ip':f'10.10.0.{100+i}','down':cap,'user_down':20} for i,cap in [(2,3),(3,10)]]
    c=shaper(rows)._tree_cmds('lan0',100,'dst')
    parent=[x for x in c if 'classid' in x and x[x.index('classid')+1]==_user_class(1)][0]
    assert parent[parent.index('ceil')+1]=='20mbit'
    for i,cap in [(2,'3mbit'),(3,'10mbit')]:
        leaf=[x for x in c if 'classid' in x and x[x.index('classid')+1]==_device_class(i)][0]
        assert leaf[leaf.index('ceil')+1]==cap
