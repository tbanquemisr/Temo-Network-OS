"""Access, client onboarding and transaction regression tests."""
from pathlib import Path
import pytest
from test_clients_v11 import lab,MAC,DYNAMIC
from test_shared_v123 import prepare,apply
from test_speed_v12 import URL,CFG
from test_devices_v12 import break_events

pytestmark=pytest.mark.asyncio

@pytest.mark.parametrize('kind',['users','devices'])
async def test_shared_unblock_not_permanent_quota(tmp_path,kind):
    async with lab(tmp_path) as (gw,db,c):
        await prepare(gw,c)
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {DYNAMIC} test *\n")
        await gw._sync_dnsmasq_leases()
        dev=await db.get_device(mac=MAC)
        path=f"/api/{kind}/{dev.user_id if kind=='users' else dev.id}"
        for off in [True,False]:
            assert (await c.patch(path,json={'block':off})).status_code==200
            assert (await apply(gw))[MAC]['blocked']==off
        assert (await db.get_user(dev.user_id)).quota_mode=='disabled'
        assert (await c.post(URL,json=CFG)).status_code==200
        assert (await apply(gw))[MAC]['blocked']
        assert (await c.patch(path,json={'block':False,'quota_mode':'fixed','fixed_gb':2})).status_code==200
        assert (await db.get_user(dev.user_id)).quota_mode=='fixed'
        assert not (await apply(gw))[MAC]['blocked']


@pytest.mark.parametrize('kind',['users','devices','block','unblock'])
async def test_block_and_edits_rollback_if_event_store_fails(tmp_path,kind):
    async with lab(tmp_path) as (gw,db,c):
        user=await db.create_user("First","fixed",4)
        dev=await db.upsert_device(MAC,user_id=user.id)
        if kind=="unblock":await db.set_device_state(dev.id,"admin_off")
        dev=await db.get_device(dev.id)
        await gw.service.recompute_allowances()
        before=await db.get_bundle()
        await break_events(db)
        if kind in ('users','devices'):
            r=await c.patch(f"/api/{kind}/{user.id if kind=='users' else dev.id}",
                            json={"fixed_gb":21,"block":True,"name":"changed"})
        else:
            r=await c.post(f'/api/devices/{dev.id}/{kind}')
        assert await db.get_user(user.id)==user
        assert await db.get_device(dev.id)==dev
        assert await db.get_bundle()==before
        assert r.status_code==503


@pytest.mark.parametrize('kind',['users','devices'])
async def test_allowance_refresh_failure_keeps_old_limit(tmp_path,kind):
    async with lab(tmp_path) as (gw,db,c):
        dev=await db.upsert_device(MAC,quota_mode="fixed",fixed_gb=3)
        await gw.service.recompute_allowances()
        before=await db.get_user(dev.user_id)
        await db.conn.execute("CREATE TRIGGER reject_limit BEFORE UPDATE ON bundle_config "
                              "BEGIN SELECT RAISE(ABORT,'simulated failure'); END")
        await db.conn.commit()
        r=await c.patch(f"/api/{kind}/{dev.user_id if kind=='users' else dev.id}",json={'fixed_gb':7})
        assert await db.get_user(dev.user_id)==before
        assert await db.get_device(dev.id)==dev
        assert r.status_code==503
