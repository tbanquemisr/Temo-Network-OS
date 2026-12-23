"""Shared download, hourly decisions and metering in the same SQLite ledger."""
import datetime as dt
import pytest
from temo import speed_plan, plan_lifecycle
from test_clients_v11 import lab, MAC, IP
from test_shared_v123 import ON, prepare, apply
from test_speed_v12 import CFG, TIME, GB, URL

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('edit', [
    dict(fallback_mbps=2), dict(fixed_mbps=9),
    dict(windows=[dict(start=21,end=23,mode="fixed",fixed_mbps=5)]),
    dict(mode="fixed",windows=[dict(start=20,end=21,mode="smart")]),
    dict(allow_all_devices=True,windows=[dict(start=22,end=3,mode="smart")])])
async def test_only_effective_settings_change_smart_hour(tmp_path,monkeypatch,edit):
    async with lab(tmp_path) as (gw,db,api):
        now=TIME
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        d=await db.upsert_device(MAC)
        before=await prepare(gw,api,CFG)
        now+=dt.timedelta(minutes=32)
        await db.add_usage(d.id,now.date().isoformat(),GB,GB)
        v=(await api.post(URL,json=dict(CFG,**edit))).json()
        assert v["state"]=="smart" and v["remaining_gb"]==10
        assert v["target_mbps"]==before["target_mbps"]
        now=TIME+dt.timedelta(hours=1)
        after=await speed_plan.status(gw.service,apply=True)
        expected=5 if edit.get("windows") and edit["windows"][0]["start"]==21 else 24 if edit.get("mode")=="fixed" else round(10*GB*8/10800/1e6,3)
        assert after["target_mbps"]==expected


@pytest.mark.parametrize("edit", [dict(daily_gb=20),dict(mode="fixed",fixed_mbps=15),
    dict(windows=[dict(start=19,end=21,mode="fixed",fixed_mbps=7)])])
async def test_active_cap_or_hour_edit_takes_effect_now(tmp_path,monkeypatch,edit):
    async with lab(tmp_path) as (gw,db,api):
        now=TIME
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        await prepare(gw,api,CFG)
        now+=dt.timedelta(minutes=30)
        v=(await api.post(URL,json=dict(CFG,**edit))).json()
        expected=round(20*GB*8/12600/1e6,3) if edit.get("daily_gb") else (15 if edit.get("mode") else 7)
        assert v["target_mbps"]==expected


@pytest.mark.parametrize("restart", [False,True])
async def test_off_on_cannot_reopen_exhausted_corrected_day(tmp_path,monkeypatch,restart):
    async with lab(tmp_path) as (gw,db,api):
        now=TIME
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        await prepare(gw,api,ON)
        dev=await db.upsert_device(MAC)
        await db.upsert_lease(MAC,IP,24)
        day=now.date().isoformat()
        await gw._write_usage([(dev.id,day,dev.user_id,6*GB,6*GB)])
        await apply(gw)
        assert gw.shaper.update_state.call_args.kwargs['download_cap']==.75
        await db.clear_usage(day)
        off=(await api.post(URL,json=dict(CFG,enabled=False))).json()
        assert off["state"]=="off" and off["target_mbps"] is None
        if restart:
            await db.close()
            await db.connect()
        v=(await api.post(URL,json=dict(ON,fallback_mbps=1.25))).json()
        assert v["state"]=="fallback" and v["target_mbps"]==1.25
        await apply(gw)
        assert gw.shaper.update_state.call_args.kwargs['download_cap']==1.25
        now+=dt.timedelta(hours=4)
        await apply(gw)
        assert gw.shaper.update_state.call_args.kwargs['download_cap']==24


@pytest.mark.parametrize("personal",["exhausted","disabled","pause","deny","admin"])
async def test_shared_skips_personal_exhaustion_throttle_but_keeps_explicit_caps(tmp_path,personal):
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api,ON)
        d=await db.upsert_device(MAC,quota_mode="disabled" if personal=="disabled" else "fixed",
                                 fixed_gb=1,limit_down_mbps=3,limit_up_mbps=2)
        await db.update_user(d.user_id,limit_down_mbps=4,limit_up_mbps=3)
        await db.upsert_lease(MAC,IP,24)
        await gw.service.recompute_allowances()
        await plan_lifecycle.save(db,d.user_id,throttle_kbps=256,paused=personal=="pause")
        await db.add_usage(d.id,gw.service._now().date().isoformat(),0,2*GB)
        if personal=="deny": await db.add_mac_list('deny',[MAC])
        if personal=="admin": await db.set_device_state(d.id,'admin_off')
        state=await gw.service.snapshot_state()
        gw._last_throttle={m:v['throttle_kbps'] for m,v in state.items() if v.get('throttle_kbps')}
        assert await gw._apply_allow_all(state,{IP:MAC})
        if personal in ('pause','deny','admin'):
            assert state[MAC]["blocked"]
            return
        row=gw.shaper.update_state.call_args.args[0][0]
        assert (row["down"],row["up"],row["user_down"],row["user_up"])==(3,2,4,3)
        assert not state[MAC].get('throttled') and not state[MAC]["blocked"]
        assert (await api.post(URL,json=CFG)).status_code==200
        state=await gw.service.snapshot_state()
        assert state[MAC].get('throttle_kbps')==256 or state[MAC]["blocked"]
        assert (await plan_lifecycle.load(db,d.user_id))["throttle_kbps"]==256
