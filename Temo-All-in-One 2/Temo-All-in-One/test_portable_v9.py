import asyncio, copy, sqlite3
import pytest
from test_portable_config import db, populate, MAC1, MAC2, ALL
from temo import portable_config as p
from quota.service import QuotaService

async def apply(dst,doc):
    pre=await p.preview(dst,doc)
    return await p.apply(dst,doc,pre['token'])

def test_quota_block_not_manual_and_fixed_null(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            u=await a.create_user('fixed null','fixed',None)
            d=await a.upsert_device(MAC1,user_id=u.id)
            await a.set_device_state(d.id,'quota')
            v=await a.create_user('fixed positive','fixed',10)
            e=await a.upsert_device(MAC2,user_id=v.id)
            await a.set_device_state(e.id,'quota')
            doc=await p.export(a,['people','devices','limits'])
            assert all(not d['blocked'] for d in doc['devices'])
            assert doc['people'][0]['fixed_gb']==0
            await apply(b,doc); svc=QuotaService(b,temo_strict=True)
            await svc.recover_portable_allowances()
            assert (await b.get_device(mac=MAC2)).block_state=='ok'
            assert not (await svc.snapshot_state())[MAC2]['blocked']
            assert (await b.get_user((await b.get_device(mac=MAC1)).user_id)).fixed_gb==0
    asyncio.run(run())

def test_reimport_deleted_with_and_without_deny(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            await populate(a);doc=await p.export(a,ALL);await apply(b,doc)
            d=await b.get_device(mac=MAC1);old=d.user_id
            await b.delete_user(old,deny_list_macs=False)
            pre=await p.preview(b,doc);assert not pre['already_imported'] and pre['people']==1
            await p.apply(b,doc,pre['token']);d=await b.get_device(mac=MAC1);assert d.user_id!=old
            await b.delete_user(d.user_id,deny_list_macs=True)
            with pytest.raises(p.Conflict):await apply(b,doc)
            assert await b.get_device(mac=MAC1) is None
    asyncio.run(run())

@pytest.mark.parametrize('first',[['people'],['people','devices'],['people','limits']])
def test_partial_then_full_and_stable_separate_exports(tmp_path,first):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            await populate(a);partial=await p.export(a,first);doc=await p.export(a,ALL)
            assert partial['people'][0]['identity']==doc['people'][0]['identity']
            await apply(b,partial);u=next(u for u in await b.list_users() if not u.protected)
            await apply(b,doc)
            assert len(await b.list_users())==2 and (await b.get_device(mac=MAC1)).user_id==u.id
            assert (await b.get_user(u.id)).fixed_gb==25 and (await b.get_device(mac=MAC1)).limit_down_mbps==7
            assert (await apply(b,doc))['already_imported']
            await b.update_user(u.id,fixed_gb=99);await apply(b,doc)
            assert (await b.get_user(u.id)).fixed_gb==99
    asyncio.run(run())

def test_changed_placeholder_is_not_overwritten(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            await populate(a);doc=await p.export(a,ALL);await apply(b,p.select(doc,['people','devices']))
            d=await b.get_device(mac=MAC1);await b.update_user(d.user_id,quota_mode='fixed',fixed_gb=99)
            prev=await p.preview(b,doc);assert prev['conflicts']
            with pytest.raises(p.Conflict):await p.apply(b,doc,prev['token'])
            assert (await b.get_user(d.user_id)).fixed_gb==99
            assert (await b.get_device(mac=MAC1)).limit_down_mbps==0
    asyncio.run(run())

def test_daily_toggle_atomic_and_preserves_usage(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a:
            u=await a.create_user('X','fixed',10);d=await a.upsert_device(MAC1,user_id=u.id)
            await a.add_usage(d.id,'2026-12-14',20,30)
            await a.set_setting('daily_quota_enabled','0');await a.set_daily_cap(u.id,'2026-12-14',1,10,'fixed',1,0,'test')
            doc={'format':p.FORMAT,'options':['settings'],'people':[],'devices':[],'settings':{'daily_quota_enabled':'1'}}
            await a.conn.execute("CREATE TRIGGER reject_test BEFORE DELETE ON daily_caps BEGIN SELECT RAISE(ABORT,'test failure'); END");await a.conn.commit()
            with pytest.raises(sqlite3.IntegrityError):await apply(a,doc)
            assert await a.get_setting('daily_quota_enabled')=='0' and await a.get_daily_cap(u.id,'2026-12-14')
            await a.conn.execute('DROP TRIGGER reject_test');await a.conn.commit();await apply(a,doc)
            assert await a.get_setting('daily_quota_enabled')=='1' and not await a.get_daily_cap(u.id,'2026-12-14')
            assert (await a.get_usage(d.id))['total_bytes']==50
            await a.set_daily_cap(u.id,'2026-12-14',1,10,'fixed',1,0,'test');await apply(a,doc)
            assert await a.get_daily_cap(u.id,'2026-12-14')
            await QuotaService(a).set_daily_enabled(True);assert not await a.get_daily_cap(u.id,'2026-12-14')
    asyncio.run(run())

def test_legacy_same_file_partial_and_old_receipts(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            await populate(a);doc=await p.export(a,ALL);doc['format']=p.LEGACY_FORMAT
            for u in doc['people']:del u['identity']
            await apply(b,p.select(doc,['people']));await apply(b,p.select(doc,ALL));assert len(await b.list_users())==2
            await b.set_setting(p.RECEIPT+'x','1')
            with pytest.raises(p.Conflict):await p.preview(b,doc)
    asyncio.run(run())

def test_distinct_source_same_name_never_merge(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b, db(tmp_path/'c') as c:
            await a.create_user('same');await b.create_user('same')
            x=await p.export(a,['people']);y=await p.export(b,['people'])
            assert x['people'][0]['identity']!=y['people'][0]['identity']
            await apply(c,x);await apply(c,y);assert len(await c.list_users())==3
    asyncio.run(run())

def test_device_reassigned_no_silent_reclaim(tmp_path):
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            await populate(a);doc=await p.export(a,ALL);await apply(b,doc)
            d=await b.get_device(mac=MAC1);new=await b.create_user('other')
            await b.edit_device_policy(d.id,{'user_id':new.id})
            with pytest.raises(p.Conflict):await apply(b,doc)
            assert (await b.get_device(mac=MAC1)).user_id==new.id
    asyncio.run(run())

def test_scope_when_completing_person_without_devices(tmp_path):
    import httpx
    from api.portable_config import install_routes
    from fastapi import FastAPI
    async def run():
        async with db(tmp_path/'a') as a, db(tmp_path/'b') as b:
            await populate(a);doc=await p.export(a,ALL);await apply(b,p.select(doc,['people','devices']))
            calls=[]
            class Routed:
                async def change_scope(self,macs,operation):
                    calls.append(macs);return await operation()
            app=FastAPI();service=QuotaService(b,temo_strict=True)
            async def auth():return True
            install_routes(app,auth,b,service,Routed(),lambda:None)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test',headers={'x-qm-csrf':'1'}) as c:
                payload={'file':doc,'options':['people','limits']}
                pre=await c.post('/api/portable/preview',json=payload);assert pre.status_code==200
                res=await c.post('/api/portable/import',json={**payload,'token':pre.json()['token'],'confirm':'IMPORT'})
                assert res.status_code==200,res.text
                assert calls==[None]
    asyncio.run(run())

def test_real_sqlite_full_rolls_back_entire_import(tmp_path):
    from contextlib import asynccontextmanager
    import uuid
    async def run():
        async with db(tmp_path/'a') as a:
            doc={'format':p.FORMAT,'options':['people'],'people':[{'ref':i+1,'identity':uuid.uuid4().hex,'name':'X'*250,'blocked':False} for i in range(600)],'devices':[],'settings':{}}
            pre=await p.preview(a,doc); original=a.isolated_writer
            @asynccontextmanager
            async def no_space():
                async with original() as conn:
                    async with conn.execute('PRAGMA page_count') as cursor:pages=(await cursor.fetchone())[0]
                    await conn.execute(f'PRAGMA max_page_count={pages}')
                    yield conn
            a.isolated_writer=no_space
            try:
                with pytest.raises(sqlite3.OperationalError) as error:await p.apply(a,doc,pre['token'])
                assert error.value.sqlite_errorcode==sqlite3.SQLITE_FULL
            finally:a.isolated_writer=original
            assert len(await a.list_users())==1 and not await a.get_setting(p.PENDING)
            assert not await a.conn.execute_fetchall("SELECT key FROM settings WHERE key LIKE 'portable.person.%'")
            await p.apply(a,doc,pre['token']);assert len(await a.list_users())==601
    asyncio.run(run())

def test_killed_import_transaction_recovers_on_reopen(tmp_path):
    import json, os, subprocess, sys, time
    async def setup():
        async with db(tmp_path/'src') as src,db(tmp_path/'dst') as dst:
            await populate(src);doc=await p.export(src,ALL);pre=await p.preview(dst,doc)
            (tmp_path/'doc').write_text(json.dumps(doc));return pre['token']
    token=asyncio.run(setup())
    code='''import asyncio,json,sys,time
from pathlib import Path
from quota.db import Database
from temo import portable_config as p
async def main():
    d=Database(Path(sys.argv[1]));await d.connect()
    orig=p.insert
    async def pause(conn,table,data):
        result=await orig(conn,table,data)
        if table=='users':
            Path(sys.argv[3]).write_text('inside uncommitted transaction')
            await asyncio.sleep(90)
        return result
    p.insert=pause
    await p.apply(d,json.loads(Path(sys.argv[2]).read_text()),sys.argv[4])
asyncio.run(main())'''
    ready=tmp_path/'ready'
    child=subprocess.Popen([sys.executable,'-B','-c',code,str(tmp_path/'dst'),str(tmp_path/'doc'),str(ready),token],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        end=time.monotonic()+12
        while not ready.exists() and child.poll() is None and time.monotonic()<end:time.sleep(.03)
        assert ready.exists(),child.communicate(timeout=1) if child.poll() is not None else 'child never entered transaction'
    finally:
        if child.poll() is None:child.kill()
        child.communicate(timeout=5)
    assert child.returncode!=0
    async def verify():
        async with db(tmp_path/'dst') as dst:
            assert len(await dst.list_users())==1 and await dst.get_device(mac=MAC1) is None
            assert [tuple(x) for x in await dst.conn.execute_fetchall('PRAGMA quick_check')]==[('ok',)]
            doc=json.loads((tmp_path/'doc').read_text());await p.apply(dst,doc,token)
            assert await dst.get_device(mac=MAC1) and len(await dst.list_users())==2
    asyncio.run(verify())
