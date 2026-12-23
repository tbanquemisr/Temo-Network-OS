"""Time and ledger invariants on a second save through the actual HTTP API."""
import datetime as dt
import pytest
from test_clients_v11 import lab, MAC
from test_speed_v12 import TIME, CFG, URL, GB
from temo.speed_plan import status

pytestmark = pytest.mark.asyncio


async def test_unchanged_smart_save_keeps_hour(tmp_path, monkeypatch):
    async with lab(tmp_path) as (gw, db, api):
        now = TIME
        monkeypatch.setattr(gw.service, "_now", lambda: now)
        dev = await db.upsert_device(MAC)
        first = (await api.post(URL, json=CFG)).json()
        now += dt.timedelta(minutes=30)
        await db.add_usage(dev.id, now.date().isoformat(), GB, GB)
        again = (await api.post(URL, json=first["config"])).json()
        assert again["remaining_gb"] == 10
        assert again["target_mbps"] == first["target_mbps"]
        now += dt.timedelta(minutes=30)
        assert (await status(gw.service, apply=True))["target_mbps"] != first["target_mbps"]


@pytest.mark.parametrize("changes", [{}, {"fallback_mbps":1.25}, {"mode":"fixed"}, {"daily_gb":10},
                                     {"windows":[{"start":19,"end":21,"mode":"fixed","fixed_mbps":5}]}])
async def test_exhausted_day_after_correction_and_save(tmp_path, monkeypatch, changes):
    async with lab(tmp_path) as (gw, db, api):
        now = TIME
        monkeypatch.setattr(gw.service, "_now", lambda: now)
        dev = await db.upsert_device(MAC)
        assert (await api.post(URL, json=CFG)).status_code == 200
        await db.add_usage(dev.id, now.date().isoformat(), 2*GB, 10*GB)
        assert (await status(gw.service, apply=True))["state"] == "fallback"
        await db.clear_usage(now.date().isoformat())
        modified = dict(CFG, **changes)
        again = (await api.post(URL, json=modified)).json()
        assert again["state"] == "fallback" and again["remaining_gb"] == 0
        assert again["target_mbps"] == modified["fallback_mbps"]
        await db.close()
        await db.connect()
        assert (await api.get(URL)).json()["state"] == "fallback"
        now += dt.timedelta(hours=4)
        assert (await api.get(URL)).json()["state"] == modified["mode"]


async def test_admin_can_increase_daily_limit(tmp_path, monkeypatch):
    async with lab(tmp_path) as (gw, db, api):
        monkeypatch.setattr(gw.service, "_now", lambda: TIME)
        dev = await db.upsert_device(MAC)
        await api.post(URL, json=CFG)
        await db.add_usage(dev.id, TIME.date().isoformat(), 2*GB, 10*GB)
        assert (await status(gw.service, apply=True))["state"] == "fallback"
        again = (await api.post(URL, json=dict(CFG, daily_gb=16))).json()
        assert again["state"] == "smart" and again["remaining_gb"] == 4
