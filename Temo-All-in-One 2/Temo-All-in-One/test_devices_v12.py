"""Regression cases from the review of Temo11, exercised against real SQLite and ASGI."""
import asyncio
import sqlite3
from pathlib import Path
import time

import pytest
from quota.engine import EngineSnapshot, RogueHost
from temo import plan_lifecycle
from test_clients_v11 import lab, config, Plan, PLAN, MAC, OTHER, IP, PAIR, DYNAMIC, ALLOW

pytestmark = pytest.mark.asyncio
RES = "/api/network/static-leases"


async def break_events(db):
    await db.conn.execute("CREATE TRIGGER fail_event BEFORE INSERT ON events "
                          "BEGIN SELECT RAISE(ABORT,'simulated event failure'); END")
    await db.conn.commit()


@pytest.mark.parametrize("deleting", [False, True])
async def test_reservation_and_event_rollback_as_one(tmp_path, deleting):
    async with lab(tmp_path) as (gw, db, api):
        if deleting:
            assert (await api.post(RES,json=PAIR)).status_code==200
        old = await db.list_static_leases(), await db.list_leases()
        await break_events(db)
        r = await api.delete(f"{RES}/{MAC}?ip={IP}") if deleting else await api.post(RES,json=PAIR)
        assert (await db.list_static_leases(), await db.list_leases()) == old
        assert r.status_code == 503


async def test_removed_offline_reservation_is_available_immediately(tmp_path):
    async with lab(tmp_path) as (gw, db, api):
        assert (await api.post(RES,json=PAIR)).status_code==200
        assert (await api.delete(f"{RES}/{MAC}?ip={IP}")).status_code==200
        r = await api.post(RES,json={"mac":OTHER,"ip":IP})
        assert r.status_code==200,r.text


async def test_live_assignment_is_kept_after_reservation_deletion(tmp_path):
    async with lab(tmp_path) as (gw, db, api):
        assert (await api.post(RES,json=PAIR)).status_code==200
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {IP} device *\n")
        await gw._sync_dnsmasq_leases()
        assert (await api.delete(f"{RES}/{MAC}?ip={IP}")).status_code==200
        assert await db.get_ip_for_mac(MAC)==IP
        assert (await api.post(RES,json={"mac":OTHER,"ip":IP})).status_code==409


async def test_reserving_a_manual_address_does_not_hide_the_allow_action(tmp_path):
    async with lab(tmp_path) as (gw, db, api):
        pair={"mac":MAC,"ip":DYNAMIC}
        gw.holder.swap(EngineSnapshot(rogue=[RogueHost(**pair)]))
        assert (await api.post(RES,json=pair)).status_code==200
        assert [r['ip'] for r in (await api.get("/api/rogue")).json()]==[DYNAMIC]
        assert (await api.post("/api/rogue/allow",json={**pair,"unlimited":True})).status_code==200


@pytest.mark.parametrize("op",["add","update","top_up"])
async def test_failed_audit_rolls_back_balance_and_source(tmp_path,op):
    async with lab(tmp_path) as (gw,db,api):
        u=await db.create_user("lab","fixed",8)
        await gw.service.recompute_allowances()
        old = await db.get_bundle(), await db.get_setting("bundle_source")
        await break_events(db)
        if op=="top_up":
            with pytest.raises(sqlite3.IntegrityError):
                await gw.service.top_up_user(u.id,1)
            assert (await db.get_user(u.id)).topup_gb==0
        else:
            r=await api.post("/api/bundle",json=({"add_gb":10} if op=="add" else {"total_gb":120}))
            assert r.status_code==503
        assert (await db.get_bundle(), await db.get_setting("bundle_source")) == old


async def test_simultaneous_bundle_credits_preserve_each_increment(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        original = await db.get_bundle()
        await asyncio.gather(*(gw.service.recharge(x) for x in [1.25,2,3,4.5]))
        assert (await db.get_bundle()).total_gb == original.total_gb+10.75


async def test_invalid_period_keeps_prior_bundle_ownership(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        initial=await db.get_setting("bundle_source")
        response=await api.post("/api/bundle",json={"period_type":"unsupported"})
        assert response.status_code in (400,422)
        assert await db.get_setting("bundle_source")==initial


@pytest.mark.parametrize("state",["paused","expired","kick","carry","unassigned"])
async def test_dashboard_matches_enforcement(tmp_path,state):
    async with lab(tmp_path) as (gw,db,api):
        owner=await db.create_user("Home","fixed",5)
        dev=await db.upsert_device(OTHER,user_id=owner.id)
        await db.upsert_lease(OTHER,DYNAMIC,24)
        await gw.service.recompute_allowances()
        if state=="kick":
            await gw.service.start_kick(OTHER,60)
        elif state=="paused":
            await plan_lifecycle.save(db,owner.id,paused=True)
        elif state=="expired":
            await plan_lifecycle.save(db,owner.id,expires_at=time.time()-60)
        elif state=="unassigned":
            await db.update_user(owner.id,quota_mode="disabled",exempt_quota=True)
            await gw.service.recompute_allowances()
        elif state=="carry":
            await plan_lifecycle.save_carry(db,owner.id,2)
            await db.add_usage(dev.id,gw.service._now().date().isoformat(),6*1024**3,0)
        actual=(await gw.service.snapshot_state())[OTHER]
        view=(await api.get("/api/dashboard")).json()
        user=next(u for u in view["users"] if u["id"]==owner.id)
        assert user["devices"][0]["blocked"]==actual["blocked"]
        if state!="kick":
            assert user["blocked"]==actual["blocked"]
        if state=="carry":
            assert user["allowance_gb"]==7
        if state in ("paused","expired"):
            response=await api.post("/api/rogue/allow",json={**PAIR,"user_id":owner.id})
            assert response.status_code==409
            assert await db.get_device(mac=MAC) is None


async def test_secondary_dhcp_release_targets_correct_lan(tmp_path,monkeypatch):
    cfg=config(tmp_path)
    cfg.engine.temo_lans=Plan({**PLAN,"additional_lans":[{"lan_ports":["enp3s0"],"lan_address":"10.20.0.1/24",
        "pool_start":"10.20.0.100","pool_end":"10.20.0.220"}]}).lans
    async with lab(tmp_path,cfg) as (gw,db,api):
        calls=[]
        monkeypatch.setattr(gw.service,"_disconnect_client_hardware_sync",lambda *args:calls.append(args))
        await gw.service.kick_network(MAC,"10.20.0.105",release_dhcp=True)
        assert calls[0][3]==["enp3s0"]


async def test_arp_does_not_restore_secondary_dhcp_address_to_wrong_account(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        await db.upsert_device(OTHER)
        end=int(time.time())+1200
        Path(gw.cfg.dhcp.lease_file).write_text(f"{end} {MAC} {DYNAMIC} phone *\n{end+10} {MAC} 10.10.0.115 phone *\n")
        await gw._sync_dnsmasq_leases()
        gw._neigh_lladdr={DYNAMIC:OTHER}
        await gw._reconcile_device_leases()
        assert await db.get_ip_for_mac(MAC)=="10.10.0.115"
        assert await db.get_ip_for_mac(OTHER) is None

async def test_presence_ignores_arp_answer_by_another_device(tmp_path):
    import json
    async with lab(tmp_path) as (gw,db,api):
        await db.upsert_device(MAC)
        await db.upsert_lease(MAC,DYNAMIC,24)
        gw._ip_run = lambda args: (0,json.dumps([
            {"dst":DYNAMIC,"lladdr":OTHER,"state":["REACHABLE"],"dev":"enp2s0"}]))
        await gw._collect_neigh_active()
        assert DYNAMIC not in gw._latency_active_ips()
        gw._latency_sweep_ran = True
        gw._last_latency_sweep = time.monotonic()
        gw.latency_probe = object()
        gw._latency_responders = {DYNAMIC}
        assert DYNAMIC not in gw._latency_active_ips()


async def test_audit_failure_on_api_top_up_then_success_once(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u=await db.create_user("Home","fixed",5)
        dev=await db.upsert_device(MAC,user_id=u.id)
        await gw.service.recompute_allowances()
        await break_events(db)
        r=await api.post(f"/api/users/{u.id}/topup",json={"extra_gb":3})
        assert r.status_code==503 and (await db.get_user(u.id)).topup_gb==0
        await db.conn.execute("DROP TRIGGER fail_event")
        r=await api.post(f"/api/devices/{dev.id}/topup",json={"extra_gb":3})
        assert r.status_code==200 and r.json()["allowance_gb"]==8
        assert (await db.get_user(u.id)).topup_gb==3


async def test_second_user_untouched_by_concurrent_topups(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u=await db.create_user("One","fixed",1)
        v=await db.create_user("Two","fixed",8)
        before=await db.get_user(v.id)
        replies = await asyncio.gather(*(api.post(f"/api/users/{u.id}/topup",json={"extra_gb":1}) for _ in range(10)))
        assert [r.status_code for r in replies]==[200]*10
        assert (await db.get_bundle()).allowances[u.id]==11
        assert (await db.get_user(v.id))==before


async def test_kick_status_clears_on_manual_restore(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        result=await api.post("/api/rogue/allow",json=ALLOW)
        assert result.status_code==200
        await gw.service.start_kick(MAC,30)
        async def device_view():
            return next(row for row in (await api.get("/api/dashboard")).json()["devices"] if row["mac"]==MAC)
        assert (await device_view())["temporarily_kicked"]
        await gw.service.end_kick(MAC)
        restored=await device_view()
        assert not restored["temporarily_kicked"] and not restored["blocked"]
