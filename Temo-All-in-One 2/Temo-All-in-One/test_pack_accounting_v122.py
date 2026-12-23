"""Period and daily balances must be stable across dashboard refreshes."""
import asyncio
import pytest
from test_clients_v11 import lab, MAC
from test_devices_v12 import break_events

P = '/api/bundle/recharges'
GB = 1024 ** 3
pytestmark = pytest.mark.asyncio


async def fixture(gw,db,api):
    assert (await api.post('/api/bundle',json={"total_gb":10})).status_code == 200
    u = await db.create_user("Home","fixed",10)
    d = await db.upsert_device(MAC,user_id=u.id)
    await gw.service.recompute_allowances()
    return u,d,gw.service._now().date().isoformat()


async def test_partial_draw_is_deducted_only_once_from_dashboard(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day = await fixture(gw,db,api)
        assert (await api.post(P,json=dict(gb=4))).status_code==201
        await db.add_usage(d.id,day,2*GB,9*GB)
        b=(await api.get('/api/dashboard')).json()['bundle']
        assert b['total_gb']==14 and b['remaining_gb']==3
        assert b['recharges'][0]['remaining_gb']==3
        assert (await api.get('/api/bundle')).json()['total_gb']==14


async def test_spent_pack_never_recharges_the_next_pack_for_the_same_bytes(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day = await fixture(gw,db,api)
        for amount in (1,4):
            assert (await api.post(P,json=dict(gb=amount))).status_code == 201
        await db.add_usage(d.id,day,0,12*GB)
        await gw.service.sync_recharges()
        await db.close()
        await db.connect()
        await asyncio.gather(*(gw.service.sync_recharges() for _ in range(3)))
        packs=await db.list_recharges(active_only=True)
        assert len(packs)==1 and packs[0].remaining_gb==3


async def test_recurring_renewal_counts_new_usage_only_without_open_dashboard(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        pack=await gw.service.add_recharge_pack(2,recurring=True,target_type='user',target_id=u.id)
        await db.add_usage(d.id,day,3*GB,10*GB)
        await gw.service.evaluate_blocks()
        assert (await db.get_bundle()).allowances[u.id]==14
        assert (await db.get_recharge(pack.id)).used_gb==1
        await asyncio.gather(*(gw.service.sync_recharges() for _ in range(3)))
        assert (await db.get_recharge(pack.id)).remaining_gb==1
        assert (await db.get_bundle()).allowances[u.id]==14
        assert len(await db.conn.execute_fetchall("SELECT 1 FROM events WHERE message LIKE '%auto-renewed%'")) == 1


async def test_recomputing_a_partial_user_pack_keeps_granted_capacity(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        await gw.service.add_recharge_pack(4,target_type='user',target_id=u.id)
        await db.add_usage(d.id,day,2*GB,9*GB)
        await gw.service.sync_recharges()
        await gw.service.recompute_allowances()
        assert (await db.get_bundle()).allowances[u.id] == 14


@pytest.mark.parametrize("action",["create","delete"])
async def test_pack_and_allowance_rollback_together_if_event_fails(tmp_path,action):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        if action=="delete":
            pack=await gw.service.add_recharge_pack(2)
        before=await db.list_recharges(),await db.get_bundle()
        await break_events(db)
        r=await api.post(P,json=dict(gb=2)) if action=="create" else await api.delete(f"{P}/{pack.id}")
        assert (await db.list_recharges(),await db.get_bundle()) == before
        assert r.status_code==503


@pytest.mark.parametrize("data",[dict(gb="Infinity"),dict(gb=1,expires_at="Infinity"),
                                dict(gb=1,target_type="user",target_id=2**63)])
async def test_invalid_pack_does_not_break_the_dashboard(tmp_path,data):
    async with lab(tmp_path) as (gw,db,api):
        assert (await api.post(P,json=data)).status_code in (400,422)
        assert not await db.list_recharges()
        assert (await api.get("/api/dashboard")).status_code == 200


async def test_expiry_releases_only_unused_quota_without_dashboard(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        p=await gw.service.add_recharge_pack(4,target_type="user",target_id=u.id)
        await db.add_usage(d.id,day,0,11*GB)
        await gw.service.sync_recharges()
        await db.update_recharge(p.id,expires_at=1)
        await gw.service.evaluate_blocks()
        assert not (await db.get_recharge(p.id)).active
        assert (await db.get_bundle()).allowances[u.id]==11


async def test_device_booster_starts_at_attachment(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        await db.add_usage(d.id,day,GB,2*GB)
        p=await gw.service.add_recharge_pack(2,target_type="device",target_id=d.id)
        assert (await db.get_recharge(p.id)).remaining_gb == 2
        await db.add_usage(d.id,day,GB,0)
        await gw.service.evaluate_blocks()
        assert (await db.get_recharge(p.id)).remaining_gb == 1


async def test_rollover_carries_remaining_once(tmp_path,monkeypatch):
    import datetime as dt
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        now=gw.service._now()
        end=(await db.get_bundle()).period_end
        assert end
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        p=await gw.service.add_recharge_pack(4,target_type="user",target_id=u.id,expires_at=now.timestamp()+50*86400)
        await db.add_usage(d.id,day,GB,10*GB)
        await gw.service.evaluate_blocks()
        now=dt.datetime.combine(dt.date.fromisoformat(end),dt.time.min,tzinfo=now.tzinfo)
        await gw.service.ensure_period()
        await gw.service.sync_recharges()
        assert (await db.get_recharge(p.id)).remaining_gb == 3
        assert (await db.get_bundle()).allowances[u.id]==13


async def test_legacy_nonfinite_balance_is_isolated_without_overwriting_source(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        old=await db.create_recharge(float('inf'))
        response=await api.get('/api/dashboard')
        assert response.status_code==200
        assert response.json()['bundle']['total_gb']==(await db.get_bundle()).total_gb
        raw=await db.conn.execute_fetchall("SELECT gb FROM bundle_recharges WHERE id=?", (old.id,))
        assert raw[0][0]==float("inf")


async def test_prior_period_renewal_is_not_repeated_on_refresh(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u,d,day=await fixture(gw,db,api)
        await db.delete_setting("temo_pack_meter_v1")
        p=await db.create_recharge(1,target_type="user",target_id=u.id)
        await db.update_recharge(p.id,used_gb=1,active=False)
        p2=await db.create_recharge(4,target_type="user",target_id=u.id)
        await db.update_recharge(p2.id,used_gb=1)
        await db.add_usage(d.id,day,0,12*GB)
        await gw.service.sync_recharges()
        assert (await db.get_recharge(p2.id)).remaining_gb == 3
        assert (await db.get_bundle()).allowances[u.id] == 15
