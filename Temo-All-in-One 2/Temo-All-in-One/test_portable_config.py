"""Real SQLite and ASGI acceptance tests, never configure host network."""
import asyncio
import copy
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from api.app import create_app
from api.schemas import DeviceCreate, UserCreate
from core.config import WafConfig
from quota.db import Database
from quota.engine import SnapshotHolder
from quota.service import QuotaService
from temo import portable_config as p

MAC1='02:00:00:aa:00:01'; MAC2='02:00:00:aa:00:02'
ALL=['people','devices','limits','settings']

@asynccontextmanager
async def db(path):
    obj=Database(path);await obj.connect()
    try:yield obj
    finally:await obj.close()

async def populate(d):
    user=await d.create_user('أحمد, محمد', 'fixed', 25, limit_down_mbps=20,limit_up_mbps=5,vpn_bypass=True)
    await d.update_user(user.id,daily_mode='fixed',daily_gb=2,daily_split='fixed',daily_heavy={'2026-12-20':3})
    await d.set_setting(f'plan.lifecycle.{user.id}',json.dumps({'paused':True,'rollover':'carry','expires_at':1800000000}))
    a=await d.upsert_device(MAC1,'Phone',user_id=user.id,limit_down_mbps=7,limit_up_mbps=2)
    b=await d.upsert_device(MAC2,'Laptop',user_id=user.id)
    await d.update_device(a.id,daily_share_gb=1,vpn_bypass=True)
    await d.update_device(b.id,block_state='admin_off')
    await d.add_usage(a.id,'2026-12-14',500,1000)
    await d.set_setting('session_token','never export this')
    await d.set_setting('daily_quota_enabled','1')
    await d.set_setting('shaping_enabled','1')
    await d.set_setting('backup.hour','4')
    await d.create_user('Guest',guest=True)
    return user,a,b


def test_round_trip_with_different_ids_and_live_usage(tmp_path):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            u,a,b=await populate(src)
            keep=await dst.create_user('Existing','fixed',11)
            existing=await dst.upsert_device('02:11:22:33:44:55',user_id=keep.id)
            await dst.add_usage(existing.id,'2026-12-14',987,123)
            await dst.set_setting('session_token','keep secret')
            doc=await p.export(src,ALL)
            assert len(doc['people'])==1 and len(doc['devices'])==2
            assert 'never export this' not in p.canonical(doc).decode()
            info=await p.preview(dst,doc)
            assert not info['conflicts']
            assert len(await dst.list_users())==2
            await p.apply(dst,doc,info['token'])
            new=await dst.get_device(mac=MAC1);other=await dst.get_device(mac=MAC2)
            assert new.user_id==other.user_id!=u.id
            user=await dst.get_user(new.user_id)
            assert (user.name,user.fixed_gb,user.limit_down_mbps,user.limit_up_mbps,user.daily_gb,user.vpn_bypass)==('أحمد, محمد',25,20,5,2,True)
            assert (new.limit_down_mbps,new.limit_up_mbps,new.daily_share_gb,new.vpn_bypass,other.block_state)==(7,2,1,True,'admin_off')
            assert await dst.get_setting(f'plan.lifecycle.{user.id}') == p.canonical(doc['people'][0]['lifecycle']).decode()
            assert (await dst.get_usage(existing.id))=={'up_bytes':987,'down_bytes':123,'total_bytes':1110}
            assert (await dst.get_usage(new.id))=={'up_bytes':0,'down_bytes':0,'total_bytes':0}
            assert (await dst.get_user(keep.id)).fixed_gb==11
            assert await dst.get_setting('session_token')=='keep secret'
            assert await dst.get_setting('backup.hour')=='4'
            assert (await p.apply(dst,doc,info['token']))['already_imported']
            assert len(await dst.list_users())==3
            service=QuotaService(dst,temo_strict=True)
            assert await service.recover_portable_allowances()
            assert not await dst.get_setting(p.PENDING)
            assert (await dst.get_bundle()).allowances[user.id]==25
    asyncio.run(run())

@pytest.mark.parametrize('kind',['registered','deny','infra','changed_setting'])
def test_conflicts_no_partial_writes(tmp_path,kind):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            await populate(src); doc=await p.export(src,ALL); preview=await p.preview(dst,doc)
            if kind=='registered': await dst.upsert_device(MAC2)
            elif kind=='deny': await dst.add_mac_list('deny',[MAC2])
            elif kind=='infra':
                await dst.conn.execute('INSERT INTO infrastructure_devices(name,management_ip,mac) VALUES (?,?,?)',('AP','10.10.0.5',MAC2));await dst.conn.commit()
            else: await dst.set_setting('backup.hour','9')
            before=len(await dst.list_users())
            with pytest.raises(p.Conflict): await p.apply(dst,doc,preview['token'])
            assert len(await dst.list_users())==before and not await dst.get_setting(p.PENDING)
            assert await dst.get_device(mac=MAC1) is None
    asyncio.run(run())

@pytest.mark.parametrize('bad',['orphan','duplicate','nan','infinity','negative','secret','gateway','multicast','invalid_enum','boolean','oversized'])
def test_reject_invalid_document(tmp_path,bad):
    async def run():
        async with db(tmp_path/'src.db') as src:
            await populate(src); doc=await p.export(src,ALL)
            if bad=='orphan':doc['devices'][0]['owner']=999
            elif bad=='duplicate':doc['devices'].append(copy.deepcopy(doc['devices'][0]))
            elif bad=='nan':doc['people'][0]['fixed_gb']=float('nan')
            elif bad=='infinity':doc['people'][0]['limit_up_mbps']=float('inf')
            elif bad=='negative':doc['people'][0]['fixed_gb']=-1
            elif bad=='secret':doc['settings']['admin_password']='bad'
            elif bad=='gateway':doc['devices'][0]['mac']='00:00:00:00:00:00'
            elif bad=='multicast':doc['devices'][0]['mac']='01:00:00:00:00:01'
            elif bad=='invalid_enum':doc['people'][0]['quota_mode']='whatever'
            elif bad=='boolean':doc['people'][0]['vpn_bypass']=1
            else:doc['people']*=5001
            with pytest.raises(p.Invalid):p.validate(doc)
    asyncio.run(run())


def test_atomic_failure_and_retry(tmp_path):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            await populate(src);doc=await p.export(src,ALL);prev=await p.preview(dst,doc)
            await dst.conn.execute(f"CREATE TRIGGER reject_test BEFORE INSERT ON devices WHEN NEW.mac='{MAC2}' BEGIN SELECT RAISE(ABORT,'test failure'); END")
            await dst.conn.commit()
            with pytest.raises(sqlite3.IntegrityError):await p.apply(dst,doc,prev['token'])
            assert len(await dst.list_users())==1 and len(await dst.list_devices())==1
            assert not await dst.get_setting('backup.hour') and not await dst.get_setting(p.PENDING)
            await dst.conn.execute('DROP TRIGGER reject_test');await dst.conn.commit()
            await p.apply(dst,doc,prev['token']); assert len(await dst.list_users())==2
    asyncio.run(run())


def test_select_without_limits_creates_disabled_accounts(tmp_path):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            await populate(src);doc=await p.export(src,ALL)
            selected=p.select(doc,['people','devices'])
            preview=await p.preview(dst,selected);await p.apply(dst,selected,preview['token'])
            d=await dst.get_device(mac=MAC1);u=await dst.get_user(d.user_id)
            assert u.quota_mode=='disabled' and not u.exempt_quota and not d.bypass and not d.vpn_bypass
            assert await dst.get_setting('backup.hour')==''
    asyncio.run(run())


def test_parallel_import_and_retry(tmp_path):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            await populate(src);doc=await p.export(src,ALL);prev=await p.preview(dst,doc)
            result=await asyncio.gather(p.apply(dst,doc,prev['token']),p.apply(dst,doc,prev['token']))
            assert sum(r['already_imported'] for r in result)==1 and len(await dst.list_users())==2
    asyncio.run(run())


def test_atomic_new_device_owner_rollback(tmp_path):
    async def run():
        async with db(tmp_path/'a.db') as d:
            await d.conn.execute(f"CREATE TRIGGER reject_test BEFORE INSERT ON devices WHEN NEW.mac='{MAC1}' BEGIN SELECT RAISE(ABORT,'test failure'); END");await d.conn.commit()
            with pytest.raises(sqlite3.IntegrityError):await d.upsert_device(MAC1)
            assert len(await d.list_users())==1 and len(await d.list_devices())==1
            with pytest.raises(sqlite3.IntegrityError):await d.upsert_device(MAC2,user_id=999)
            assert len(await d.list_users())==1
    asyncio.run(run())


def test_http_auth_csrf_preview_import_and_transfer(tmp_path):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            await populate(src);doc=await p.export(src,ALL)
            await dst.set_setting('session_token','test-session')
            service=QuotaService(dst,temo_strict=True)
            app=create_app(dst,service,SnapshotHolder(),waf_config=WafConfig(mode='strict'))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                base='/api/portable'; payload={'file':doc,'options':ALL}
                assert (await client.post(base+'/preview',json=payload,headers={'x-qm-csrf':'1'})).status_code==401
                client.cookies.set('qmsession','test-session')
                assert (await client.post(base+'/preview',json=payload)).status_code==403
                client.headers['x-qm-csrf']='1'
                prev=await client.post(base+'/preview',json=payload);assert prev.status_code==200,prev.text
                res=await client.post(base+'/import',json={**payload,'token':prev.json()['token'],'confirm':'IMPORT'});assert res.status_code==200,res.text
                assert res.json()['committed'] and not res.json()['reconciliation_pending']
                output=await client.post(base+'/export',json={'options':ALL});assert output.status_code==200,output.text
                assert output.headers['cache-control']=='no-store'
                old=await dst.get_device(mac=MAC1);u=await dst.create_user('Other','fixed',5)
                res=await client.patch(f'/api/devices/{old.id}',json={'user_id':u.id,'fixed_gb':9});assert res.status_code==200,res.text
                assert (await dst.get_user(old.user_id)).fixed_gb==25 and (await dst.get_user(u.id)).fixed_gb==9
                assert (await client.patch(f'/api/devices/{old.id}',json={'user_id':999})).status_code==400
                assert (await client.post('/api/devices/import',json={'csv':'mac,name,quota_mode,fixed_gb,limit_down_mbps\n02:11:22:33:44:55,x,fixed,nan,0\n02:11:22:33:44:56,x,auto,,inf'})).json()['rejected']==2
    asyncio.run(run())


def test_model_rejects_nonfinite():
    for cls in (DeviceCreate,UserCreate):
        for field in ('fixed_gb','limit_down_mbps'):
            with pytest.raises(ValueError):cls.model_validate({'mac':MAC1,field:float('inf')})


def test_json_duplicate_keys_and_limit():
    for raw in (b'{"a":1,"a":2}',b'{"a":NaN}',b' '*800001):
        with pytest.raises(p.Invalid):p.decode(raw)


def test_transfer_atomic_and_preserves_old_attribution(tmp_path):
    async def run():
        async with db(tmp_path/'a.db') as d:
            a=await d.create_user('A','fixed',5);b=await d.create_user('B','fixed',8)
            dev=await d.upsert_device(MAC1,user_id=a.id)
            await d.add_usage(dev.id,'2026-12-14',20,30)
            await d.conn.execute(f"CREATE TRIGGER reject_test BEFORE UPDATE ON users WHEN NEW.id={b.id} BEGIN SELECT RAISE(ABORT,'quota update failure'); END");await d.conn.commit()
            with pytest.raises(sqlite3.IntegrityError):await d.edit_device_policy(dev.id,{'user_id':b.id,'fixed_gb':9})
            assert (await d.get_device(dev.id)).user_id==a.id and (await d.get_user(b.id)).fixed_gb==8
            assert not await d.conn.execute_fetchall('SELECT * FROM transferred_usage')
            await d.conn.execute('DROP TRIGGER reject_test');await d.conn.commit()
            await d.edit_device_policy(dev.id,{'user_id':b.id,'fixed_gb':9})
            await d.add_usage(dev.id,'2026-12-14',10,15)
            rows=await d.conn.execute_fetchall('SELECT user_id,up,down FROM account_usage WHERE device_id=? ORDER BY user_id',(dev.id,))
            assert [tuple(r) for r in rows]==[(a.id,20,30),(b.id,10,15)]
            assert (await d.get_user(a.id)).fixed_gb==5 and (await d.get_user(b.id)).fixed_gb==9
    asyncio.run(run())


def test_failed_allowance_recovery_retries_without_duplicate(tmp_path):
    async def run():
        async with db(tmp_path/'src.db') as src, db(tmp_path/'dst.db') as dst:
            await populate(src);doc=await p.export(src,ALL);prev=await p.preview(dst,doc)
            await p.apply(dst,doc,prev['token']);service=QuotaService(dst,temo_strict=True)
            async def fail():raise RuntimeError('failure injection')
            with patch.object(service,'recompute_allowances',fail):
                with pytest.raises(RuntimeError):await service.recover_portable_allowances()
            assert await dst.get_setting(p.PENDING)
            assert (await p.apply(dst,doc,prev['token']))['already_imported']
            assert await service.recover_portable_allowances()
            assert not await dst.get_setting(p.PENDING)
    asyncio.run(run())


def test_failed_vpn_scope_restores_original_policy(tmp_path, monkeypatch):
    from temo import routed_vpn as rv
    from contextlib import nullcontext
    from unittest.mock import Mock
    async def run():
        async with db(tmp_path/'a.db') as d:
            u=await d.create_user('A');dev=await d.upsert_device(MAC1,user_id=u.id)
            await d.update_device(dev.id,vpn_bypass=True)
            manager=object.__new__(rv.RoutedVpn);manager.database=d;manager._lock=asyncio.Lock()
            manager.policy={'mode':'all','account_ids':[],'device_ids':[],'fallback':True};manager.state='connected';manager._rules=Mock()
            monkeypatch.setattr(rv,'wan_switch_lock',nullcontext)
            async def fail():raise p.Conflict('conflict')
            with pytest.raises(p.Conflict):await manager.change_scope([MAC1],fail)
            assert manager._rules.call_count==2
            assert MAC1 not in manager._rules.call_args_list[0].args[1]
            assert manager._rules.call_args.args[0]['fallback'] and MAC1 in manager._rules.call_args.args[1]
    asyncio.run(run())
