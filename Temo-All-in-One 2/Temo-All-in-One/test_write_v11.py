import asyncio, sqlite3, copy
from contextlib import closing
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from quota.db import Database
from temo.durable_credit import CreditBook
from run import Gateway

MAC='44:46:87:cc:8c:5b'
DAY='2026-12-15'

def test_pinned_wal_reader_does_not_poison_lease_and_allow(tmp_path):
    async def go():
        path=tmp_path/'db';d=Database(path);await d.connect()
        try:
            for i in range(6): await d.set_setting(f'k{i}',str(i))
            cur=await d.conn.execute('SELECT * FROM settings ORDER BY key')
            await cur.fetchone() # old snapshot stays pinned during another writer's commit
            with closing(sqlite3.connect(path)) as other, other:
                other.execute("UPDATE settings SET value='changed' WHERE key='k0'")
            try:
                await d.upsert_lease(MAC,'10.10.0.254',24)
                await d.add_mac_list('allow', [MAC])
                await d.set_setting('new','value')
            finally: await cur.close()
            assert await d.get_ip_for_mac(MAC)=='10.10.0.254'
            assert MAC in await d.get_mac_list('allow')
            assert await d.get_setting('new')=='value'
        finally: await d.close()
    asyncio.run(go())

def test_concurrent_credit_leases_accounting(tmp_path):
    async def go():
        path=tmp_path/'db';d=Database(path);await d.connect()
        try:
            u=await d.create_user('existing','fixed',100);dev=await d.upsert_device(MAC,user_id=u.id)
            await d.add_usage(dev.id,DAY,7,11)
            book=CreditBook(path);await asyncio.to_thread(book.claim,'test',{})
            async def credit():
                for _ in range(60):
                    await asyncio.to_thread(book._save,copy.deepcopy(book.state),[(dev.id,u.id,DAY,3,5)])
            async def client(i):
                mac=f'02:00:00:00:00:{i:02x}'
                ip=f'10.10.1.{i+100}'
                await d.upsert_lease(mac,ip,24);await d.upsert_lease(mac,ip,24)
                await d.add_lan_usage_batch([(dev.id,DAY,2,4)])
                await d.set_setting(f'test-{i}',str(i))
            await asyncio.gather(credit(),*(client(i) for i in range(128)))
            assert len(await d.list_leases())==128
            assert (await d.get_usage(dev.id))['total_bytes']==18+60*8
            with closing(sqlite3.connect(path)) as con:
                assert con.execute('SELECT up_bytes,down_bytes FROM lan_usage_daily WHERE device_id=?',(dev.id,)).fetchone()==(256,512)
                assert con.execute('PRAGMA integrity_check').fetchone()==('ok',)
            assert (await d.get_device(mac=MAC)).user_id==u.id
        finally: await d.close()
    asyncio.run(go())

def test_lease_refresh_is_idempotent_and_changes_address(tmp_path):
    async def go():
        d=Database(tmp_path/'db');await d.connect()
        try:
            a=await d.upsert_lease(MAC,'10.10.0.100',24)
            b=await d.upsert_lease(MAC,'10.10.0.100',24)
            assert a==b
            c=await d.upsert_lease(MAC,'10.10.1.100',24)
            assert c.ip!=a.ip
        finally: await d.close()
    asyncio.run(go())

def test_lan_failed_batch_retried_once():
    async def go():
        write=AsyncMock(side_effect=[sqlite3.OperationalError('database is locked'),None])
        obj=NS(_unsaved_lan_usage={},database=NS(add_lan_usage_batch=write))
        await Gateway._write_lan_usage(obj,[(1,DAY,3,4)])
        assert obj._unsaved_lan_usage=={(1,DAY):(3,4)}
        await Gateway._write_lan_usage(obj,[(1,DAY,1,2)])
        assert obj._unsaved_lan_usage=={}
        assert write.call_args.args[0]==[(1,DAY,4,6)]
        await Gateway._write_lan_usage(obj,[]);assert write.call_count==2
    asyncio.run(go())


from test_clients_v11 import lab, ALLOW, OTHER, DYNAMIC, PAIR
from pathlib import Path

@pytest.mark.asyncio
async def test_lease_failure_defers_cleanup_but_not_other_clients(tmp_path, monkeypatch):
    async with lab(tmp_path) as (gw,d,c):
        path = Path(gw.cfg.dhcp.lease_file)
        path.write_text(f"0 {MAC} 10.10.0.110 one *\n0 {OTHER} {DYNAMIC} two *\n")
        await d.upsert_lease("02:03:04:05:06:07","10.10.0.88",24)
        real = d.upsert_lease
        async def fail_first(mac,*args,**kw):
            if mac == MAC:
                raise sqlite3.OperationalError('database is locked')
            return await real(mac,*args,**kw)
        monkeypatch.setattr(d,'upsert_lease',fail_first)
        with pytest.raises(RuntimeError, match="sync failed"):
            await gw._sync_dnsmasq_leases()
        assert await d.get_ip_for_mac(OTHER) == DYNAMIC
        assert await d.get_ip_for_mac("02:03:04:05:06:07") == "10.10.0.88"
        monkeypatch.setattr(d,'upsert_lease',real)
        await gw._sync_dnsmasq_leases()
        assert await d.get_ip_for_mac(MAC) == "10.10.0.110"
        assert await d.get_ip_for_mac("02:03:04:05:06:07") is None

@pytest.mark.asyncio
async def test_lan_batch_rolls_back_even_if_another_write_commits(tmp_path):
    async with lab(tmp_path) as (gw,d,c):
        a,b=[(await d.upsert_device(mac)).id for mac in (MAC,OTHER)]
        await d.conn.execute(f"CREATE TRIGGER fault BEFORE INSERT ON lan_usage_daily WHEN NEW.device_id={b} BEGIN SELECT RAISE(ABORT,'test'); END")
        await gw._write_lan_usage([(a,DAY,5,7),(b,DAY,3,3)])
        await d.set_setting('probe','ok')
        assert not await d.get_lan_usage_daily_totals(DAY)
        await d.conn.execute("DROP TRIGGER fault")
        await gw._write_lan_usage([(a,DAY,2,1)])
        await gw._write_lan_usage([])
        assert await d.get_lan_usage_daily_totals(DAY) == [{"date":DAY,"up_bytes":10,"down_bytes":11}]

@pytest.mark.asyncio
async def test_lease_and_allow_while_dashboard_pins_old_wal_snapshot(tmp_path):
    async with lab(tmp_path) as (gw,d,c):
        for i in range(6): await d.set_setting(f'k{i}',str(i))
        async with d.conn.execute('SELECT * FROM settings ORDER BY key') as cur:
            await cur.fetchone()
            with closing(sqlite3.connect(d.path)) as other,other:
                other.execute("UPDATE settings SET value='changed' WHERE key='k0'")
            r=await c.post('/api/rogue/allow',json=ALLOW)
            assert r.status_code==200, r.text
            await d.upsert_lease(OTHER,DYNAMIC,24)
        assert await d.get_ip_for_mac(OTHER)==DYNAMIC
        assert await d.get_ip_for_mac(PAIR['mac'])==PAIR['ip']

@pytest.mark.asyncio
async def test_registered_online_neighbor_binding_not_rewritten_every_tick(tmp_path):
    async with lab(tmp_path) as (gw,d,c):
        await d.upsert_device(MAC)
        gw._neigh_lladdr = {DYNAMIC:MAC}
        await gw._reconcile_device_leases()
        first = await d.list_leases()
        assert len(first)==1
        for _ in range(2):
            await gw._sync_dnsmasq_leases()
            await gw._reconcile_device_leases()
        assert await d.list_leases() == first
        gw._neigh_lladdr = {}
        await gw._sync_dnsmasq_leases()
        assert not await d.list_leases()

@pytest.mark.asyncio
async def test_dhcp_burst_refreshes_allowances_once(tmp_path):
    async with lab(tmp_path) as (gw,d,c):
        n = 100
        p = Path(gw.cfg.dhcp.lease_file)
        p.write_text(''.join(f"0 02:01:01:01:01:{i:02x} 10.10.1.{i+1} phone *\n" for i in range(n)))
        gw.service.recompute_allowances = AsyncMock(wraps=gw.service.recompute_allowances)
        await gw._sync_dnsmasq_leases()
        assert len(await d.list_leases())==n
        assert gw.service.recompute_allowances.await_count==1
        await gw._sync_dnsmasq_leases()
        assert gw.service.recompute_allowances.await_count==1
        assert len(await d.list_devices())==n+1
