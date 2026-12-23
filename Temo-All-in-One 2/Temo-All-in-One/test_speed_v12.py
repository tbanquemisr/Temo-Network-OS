"""Global download policy regression suite. Local clocks, real SQLite and ASGI."""
import datetime as dt
from zoneinfo import ZoneInfo
from unittest.mock import Mock
from types import SimpleNamespace
import pytest
from test_clients_v11 import lab, MAC
from test_qos_scope import shaper

URL = "/api/bundle/download-plan"
GB = 1024**3
CFG = dict(enabled=True, daily_gb=12, fallback_mbps=0.75, mode="smart", fixed_mbps=24, windows=[])
TIME = dt.datetime(2026,12,18,20,0,tzinfo=ZoneInfo("Africa/Cairo"))


def test_shared_download_guarantees():
    tree=shaper([dict(ip=f"10.10.0.{i}", user_id=i, device_id=i, down=6) for i in (111,112)])
    cmds=tree._tree_cmds("lan0",6,"dst")
    classes={a[a.index("classid")+1]:a for a in cmds if "classid" in a}
    assert classes["1:2"][classes["1:2"].index("parent")+1]=="1:100"
    children=[a for a in classes.values() if a[a.index("parent")+1]=="1:100"]
    assert len(children)==3
    assert sum(float(a[a.index("rate")+1].removesuffix("mbit")) for a in children)<=6.00001
    assert all(a[a.index("ceil")+1]=="6mbit" for a in children)


@pytest.mark.asyncio
async def test_smart_meters_both_directions_persists_and_resets(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,api):
        now=TIME
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        assert (await api.get(URL)).json()["config"]["enabled"] is False
        dev=await db.upsert_device(MAC)
        day=now.date().isoformat()
        await db.add_usage(dev.id,day,GB,2*GB)
        await db.add_lan_usage_batch([(dev.id,day,GB,GB)])
        await db.conn.execute("INSERT INTO free_usage VALUES (?,?,?,?)",(dev.id,day,GB,0))
        await db.conn.commit()
        r=await api.post(URL,json=CFG)
        assert r.status_code==200,r.text
        initial=r.json()
        assert initial["remaining_gb"]==10 and initial["used_gb"]==2
        assert initial["target_mbps"]==pytest.approx(10*GB*8/14400/1e6,abs=.001)
        await db.add_usage(dev.id,day,GB,GB)
        now+=dt.timedelta(minutes=30)
        await db.close()
        await db.connect()
        view=(await api.get("/api/dashboard")).json()["download_plan"]
        assert view["target_mbps"]==initial["target_mbps"] and view["remaining_gb"]==8
        now+=dt.timedelta(minutes=30)
        view=(await api.get(URL)).json()
        assert view["target_mbps"]==pytest.approx(8*GB*8/10800/1e6,abs=.001)
        await db.add_usage(dev.id,day,GB,7*GB)
        view=(await api.get(URL)).json()
        assert view["state"]=="fallback" and view["target_mbps"]==.75
        now+=dt.timedelta(hours=3)
        view=(await api.get(URL)).json()
        assert view["remaining_gb"]==12 and view["state"]=="smart"


@pytest.mark.asyncio
async def test_schedule_fixed_smart_and_overnight(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,api):
        now=TIME
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        p=dict(CFG,mode="fixed",windows=[dict(start=22,end=2,mode="fixed",fixed_mbps=5),dict(start=18,end=21,mode="smart")])
        assert (await api.post(URL,json=p)).json()["state"]=="smart"
        for hour,expected in [(21,24),(22,5),(23,5),(0,5),(1,5),(2,24)]:
            now=now.replace(hour=hour)
            assert (await api.get(URL)).json()["target_mbps"]==expected
        d=await db.upsert_device(MAC)
        await db.add_usage(d.id,now.date().isoformat(),0,12*GB)
        assert (await api.get(URL)).json()["state"]=="fallback"
        assert (await api.post(URL,json=dict(CFG,enabled=False))).json()["target_mbps"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad",[{"daily_gb":0},{"mode":"other"},{"fixed_mbps":-2},{"fallback_mbps":0},
 {"windows":[dict(start=24,end=2,mode="smart")]},{"windows":[dict(start=0,end=0,mode="fixed")]},
 {"windows":[dict(start=23,end=3,mode="smart"),dict(start=2,end=5,mode="smart")]},
 {"windows":[dict(start=9,end=10,mode="fixed")]},{"extra":True}])
async def test_invalid_profiles_rejected(tmp_path,bad):
    async with lab(tmp_path) as (_,db,api):
        assert (await api.post(URL,json=dict(CFG,**bad))).status_code in (400,422)
        assert not (await api.get(URL)).json()["config"]["enabled"]


@pytest.mark.asyncio
async def test_policy_does_not_change_upload_or_line_setting(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,api):
        sh=gw.shaper=SimpleNamespace(available=True,applied=True,update_state=Mock())
        original=dict(enabled=True,total_down_mbps=15,total_up_mbps=4,lan_rate_mbps=1000)
        async def config(): return dict(original)
        monkeypatch.setattr(gw.service,"get_shaping_config",config)
        for on,limit,expected in [(True,8,8),(True,35,15),(False,2,15)]:
            assert (await api.post(URL,json=dict(CFG,enabled=on,mode="fixed",fixed_mbps=limit))).status_code==200
            await gw._sync_shaping({})
            assert sh.update_state.call_args.args[1:]==(True,expected,4)
        original["enabled"]=False
        await api.post(URL,json=dict(CFG,mode="fixed",fixed_mbps=11))
        await gw._sync_shaping({})
        assert sh.update_state.call_args.args[1:]==(True,11,0)
        await api.post(URL,json=dict(CFG,enabled=False))
        await gw._sync_shaping({})
        assert sh.update_state.call_args.args[1] is False


@pytest.mark.asyncio
async def test_save_failure_does_not_publish_partial_profile(tmp_path):
    from test_devices_v12 import break_events
    async with lab(tmp_path) as (_,db,api):
        before=(await api.post(URL,json=CFG)).json()
        await break_events(db)
        assert (await api.post(URL,json=dict(CFG,mode="fixed"))).status_code==503
        after=(await api.get(URL)).json()
        assert after["config"]==before["config"]
        assert after["target_mbps"]==before["target_mbps"]


@pytest.mark.asyncio
async def test_hourly_maintenance_freezes_the_new_rate_until_next_hour(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,api):
        now=TIME.replace(minute=30)
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        sh=gw.shaper=SimpleNamespace(available=True,applied=True,update_state=Mock())
        initial=(await api.post(URL,json=CFG)).json()
        assert initial["target_mbps"]==pytest.approx(12*GB*8/12600/1e6,abs=.001)
        d=await db.upsert_device(MAC)
        now=now.replace(minute=0,hour=21)
        await gw._sync_shaping({})
        first=sh.update_state.call_args.args[2]
        assert first==pytest.approx(12*GB*8/10800/1e6,abs=.001)
        await db.add_usage(d.id,now.date().isoformat(),GB,GB*2)
        now+=dt.timedelta(minutes=40)
        await gw._sync_shaping({})
        assert sh.update_state.call_args.args[2]==first
        await db.add_usage(d.id,now.date().isoformat(),0,GB*9)
        await gw._sync_shaping({})
        assert sh.update_state.call_args.args[2]==.75
        assert gw._shaping_state()["download_ceiling"]==.75


def test_smart_clock_handles_repeated_hour():
    from temo.speed_plan import Plan,decide
    now=dt.datetime(2026,11,1,1,tzinfo=ZoneInfo("America/New_York"))
    first=decide(Plan(**CFG),now,0)
    second=decide(Plan(**CFG),now.replace(fold=1),0,first)
    assert first["hour"]!=second["hour"]
    assert first["target_mbps"]==pytest.approx(12*GB*8/(24*3600)/1e6,abs=.001)
    assert second["target_mbps"]==pytest.approx(12*GB*8/(23*3600)/1e6,abs=.001)


@pytest.mark.asyncio
async def test_invalid_saved_schedule_does_not_disable_dashboard(tmp_path):
    from temo.speed_plan import KEY
    async with lab(tmp_path) as (_,db,api):
        await db.set_setting(KEY,'{"mode":"unknown"}')
        response=await api.get("/api/dashboard")
        assert response.status_code==200
        assert response.json()["download_plan"]["state"]=="invalid"
        assert (await api.post(URL,json=CFG)).status_code==200
        assert (await api.get(URL)).json()["state"]=="smart"


@pytest.mark.asyncio
async def test_exhaustion_survives_balance_correction_and_restart(tmp_path,monkeypatch):
    from temo.speed_plan import status
    async with lab(tmp_path) as (gw,db,api):
        now=TIME
        monkeypatch.setattr(gw.service,"_now",lambda:now)
        d=await db.upsert_device(MAC)
        await api.post(URL,json=CFG)
        await db.add_usage(d.id,now.date().isoformat(),12*GB,0)
        assert (await status(gw.service,apply=True))["state"]=="fallback"
        await db.clear_usage(now.date().isoformat())
        await db.close()
        await db.connect()
        now+=dt.timedelta(hours=1)
        v=(await api.get(URL)).json()
        assert v["state"]=="fallback" and v["remaining_gb"]==0
        now+=dt.timedelta(hours=3)
        assert (await status(gw.service,apply=True))["state"]=="smart"


def test_shared_download_ifb_never_uses_vpn_upload_default():
    state=shaper([])
    state._vpn_active=True
    state._rates_measured=True
    state._line_margin_pct=100
    state.shared_down_ifb="temoifbd0"
    state.routed_lans=(("lan0","10.10.0.0/23"),("lan1","10.10.2.0/24"))
    cmds=state._tree_cmds(state.shared_down_ifb,4,"dst")
    assert cmds[0][-1]=="2"
    assert not any("1:3" in a for a in cmds)


@pytest.mark.parametrize("target,expected",[(10,"10mbit"),(90,"79.05mbit"),(.75,"0.75mbit")])
def test_vpn_margin_precedes_download_policy(target,expected):
    sh=shaper([])
    sh._vpn_active=True
    sh._rates_measured=False
    sh._line_margin_pct=93
    sh._vpn_margin_pct=85
    sh._total_down=100
    sh._download_cap=target
    for field,want in (("dst",expected),("src","79.05mbit")):
        cmds=sh._tree_cmds("lan0",100,field)
        parent=next(a for a in cmds if "1:100" in a and "classid" in a and a[a.index("classid")+1]=="1:100")
        assert parent[parent.index("ceil")+1]==want
    assert sh.effective_download==pytest.approx(float(expected.removesuffix("mbit")))
