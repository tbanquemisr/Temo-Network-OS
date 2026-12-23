"""Integration tests for metered Allow all devices in strict routed mode."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from quota.engine import RogueHost
from temo import speed_plan,plan_lifecycle
from test_clients_v11 import lab,MAC,OTHER,DYNAMIC,IP
from test_speed_v12 import CFG,GB,URL

pytestmark=pytest.mark.asyncio
ON=dict(CFG,allow_all_devices=True,mode='fixed')


async def prepare(gw,api,body=ON):
    r=await api.post(URL,json=body)
    assert r.status_code==200,r.text
    gw.shaper=SimpleNamespace(available=True,applied=True,update_state=Mock())
    return r.json()


async def apply(gw):
    state=await gw.service.snapshot_state()
    pairs={r["ip"]:m for m,r in state.items() if r.get("ip")}
    await gw._apply_allow_all(state,pairs)
    return state


async def test_requires_daily_plan_and_strict_boolean(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        assert not (await api.get(URL)).json()["config"]["allow_all_devices"]
        for obj in [dict(ON,enabled=False),dict(ON,allow_all_devices="true"),dict(ON,allow_all_devices=1)]:
            assert (await api.post(URL,json=obj)).status_code==422
        assert not await speed_plan.allow_all(gw.service)


async def test_existing_then_new_dhcp_and_accounting_after_switch_off(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        u=await db.create_user('A','fixed',1)
        dev=await db.upsert_device(MAC,user_id=u.id)
        await gw.service.recompute_allowances()
        day=gw.service._now().date().isoformat()
        await db.add_usage(dev.id,day,GB,GB)
        path=Path(gw.cfg.dhcp.lease_file)
        path.write_text(f'0 {MAC} {DYNAMIC} old *\n')
        await gw._sync_dnsmasq_leases()
        assert (await gw.service.snapshot_state())[MAC]['blocked']
        await prepare(gw,api)
        assert not (await apply(gw))[MAC]['blocked']
        path.write_text(path.read_text()+f'0 {OTHER} 10.10.0.121 new *\n')
        await gw._sync_dnsmasq_leases()
        state=await apply(gw)
        for mac in (MAC,OTHER):
            assert not state[mac]['blocked'] and state[mac]['temo_budget_bytes'] is None
            d=await db.get_device(mac=mac)
            assert state[mac]['temo_account_id']==d.user_id and state[mac]['temo_device_id']==d.id
            assert not (await db.get_user(d.user_id)).exempt_quota
        assert gw.shaper.update_state.call_args.kwargs['download_cap']==24
        await gw._write_usage([(dev.id,day,u.id,GB,9*GB)])
        assert sum((await db.get_period_usage_by_user())[u.id].values())==12*GB
        assert not (await apply(gw))[MAC]["blocked"]
        assert gw.shaper.update_state.call_args.kwargs['download_cap']==.75
        assert (await api.get(URL)).json()["state"]=="fallback"
        assert (await api.post(URL,json=dict(ON,allow_all_devices=False))).status_code==200
        assert (await api.get(URL)).json()["state"]=="fallback"
        restored=await apply(gw)
        assert restored[MAC]["blocked"] and restored[OTHER]["blocked"]
        assert not await db.get_mac_list("allow")
        assert (await db.get_user(u.id)).fixed_gb==1


@pytest.mark.parametrize('rule',['user','device','deny','kick','paused','expired','guest','new','inactive'])
async def test_personal_enforcement_priorities(tmp_path,rule):
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api)
        dev=await db.upsert_device(MAC,quota_mode="disabled",fixed_gb=0)
        await db.upsert_lease(MAC,IP,24)
        if rule=='user': await db.update_user(dev.user_id,block_state="admin_off")
        if rule=='device': await db.set_device_state(dev.id,"admin_off")
        if rule=='deny': await db.add_mac_list('deny',[MAC])
        if rule=='kick': await gw.service.start_kick(MAC,60)
        if rule=='paused': await plan_lifecycle.save(db,dev.user_id,paused=True)
        if rule=='expired': await plan_lifecycle.save(db,dev.user_id,expires_at=1)
        if rule=='guest': await db.update_user(dev.user_id,guest=True,block_state="guest_pending")
        if rule=='inactive': gw.shaper.applied=False
        state=await apply(gw)
        assert state[MAC]["blocked"] == (rule not in ("new","guest"))
        assert (await db.get_device(mac=MAC)).user_id==dev.user_id


@pytest.mark.parametrize("failure",["missing","broken","above","off_during_apply"])
async def test_failed_shaping_never_opens_access(tmp_path,failure):
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api)
        await db.upsert_device(MAC,quota_mode="disabled")
        await db.upsert_lease(MAC,IP,24)
        assert not (await apply(gw))[MAC]["blocked"]
        if failure=="missing": gw.shaper=None
        if failure=="broken": gw.shaper.update_state.side_effect=RuntimeError("test tc error")
        if failure=="above": gw.shaper.effective_download=25
        if failure=="off_during_apply":
            refresh=gw._sync_shaping
            async def change(pairs):
                await refresh(pairs)
                assert (await api.post(URL,json=CFG)).status_code==200
            gw._sync_shaping=change
        assert (await apply(gw))[MAC]["blocked"]


async def test_valid_static_joins_once_and_does_not_keep_an_exemption(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api)
        gw._rogues=[RogueHost(mac=MAC,ip=IP)]
        await gw._register_shared_hosts()
        await gw._register_shared_hosts()
        assert [d.mac for d in await db.list_devices() if d.mac!="00:00:00:00:00:00"]==[MAC]
        assert not (await apply(gw))[MAC]["blocked"]
        assert (await api.post(URL,json=CFG)).status_code==200
        assert (await apply(gw))[MAC]["blocked"]


@pytest.mark.parametrize("rule",["deny","duplicate","lease","gateway","off","pool"])
async def test_unsafe_or_unrequested_static_is_not_registered(tmp_path,rule):
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api,CFG if rule=='off' else ON)
        addr={'gateway':'10.10.0.1','pool':DYNAMIC}.get(rule,IP)
        gw._rogues=[RogueHost(mac=MAC,ip=addr)]
        if rule=='deny': await db.add_mac_list("deny",[MAC])
        if rule=='duplicate': gw._rogues.append(RogueHost(mac=OTHER,ip=addr))
        if rule=='lease': Path(gw.cfg.dhcp.lease_file).write_text(f'0 {OTHER} {addr} test *\n')
        await gw._register_shared_hosts()
        assert not [d for d in await db.list_devices() if d.mac!="00:00:00:00:00:00"]


async def test_switch_preserves_smart_hour_and_exhausted_day(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        obj=await prepare(gw,api,CFG)
        d=await db.upsert_device(MAC)
        day=gw.service._now().date().isoformat()
        await db.add_usage(d.id,day,GB,GB)
        r=await prepare(gw,api,dict(CFG,allow_all_devices=True))
        assert r["target_mbps"]==obj["target_mbps"]
        await db.add_usage(d.id,day,10*GB,0)
        assert (await speed_plan.status(gw.service,apply=True))["state"]=="fallback"
        await db.set_usage(d.id,day,0,0)
        assert (await prepare(gw,api,CFG))["state"]=="fallback"


async def test_restart_and_reinstatement_of_previously_refused_devices(tmp_path):
    from run import Gateway
    mac="02:55:55:55:55:51"
    async with lab(tmp_path) as (gw,db,api):
        await gw.service.set_stop_new_connections(True)
        await gw.service.set_decline_random_macs(True)
        await gw.service.add_refused_mac(mac)
        await gw.service.add_refused_random_mac(mac)
        await prepare(gw,api)
        config=gw.cfg
        config.dhcp.enable=True
        config.dhcp.ignore_file=str(tmp_path/"refusal")
        config.dhcp.reload_dnsmasq=False
        before=set(await gw.service.refused_macs())
        Path(config.dhcp.lease_file).write_text(f"0 {mac} {DYNAMIC} temp *\n")
    next_gw=Gateway(config)
    await next_gw.database.connect()
    try:
        assert await speed_plan.allow_all(next_gw.service)
        captured=[]
        next_gw._refuse_fragment_sync=lambda path,macs,*a: captured.append(macs) or True
        await next_gw._sync_refuse_fragment()
        assert captured==[set()]
        assert await next_gw.service.refused_macs()==before
        await next_gw._sync_dnsmasq_leases()
        assert (await apply(next_gw))[mac]["blocked"]
        next_gw.shaper=SimpleNamespace(available=True,applied=True,update_state=Mock())
        assert not (await apply(next_gw))[mac]["blocked"]
        await speed_plan.status(next_gw.service,replace=speed_plan.Plan(**CFG))
        await next_gw._sync_refuse_fragment()
        assert captured[-1]=={mac}
        assert (await apply(next_gw))[mac]["blocked"]
    finally:
        await next_gw.database.close()


async def test_shared_quota_can_be_switched_off_without_replacing_personal_daily_policy(tmp_path):
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api)
        user=await db.create_user("Account","fixed",20)
        await db.update_user(user.id,daily_mode="fixed",daily_gb=1)
        dev=await db.upsert_device(MAC,user_id=user.id)
        await db.upsert_lease(MAC,IP,24)
        await gw.service.recompute_allowances()
        await gw.service.set_daily_enabled(True)
        assert (await gw.service.daily_state())[user.id]["cap_gb"]==1
        await db.add_usage(dev.id,gw.service._now().date().isoformat(),0,2*GB)
        assert (await gw.service.snapshot_state())[MAC]["daily_blocked"]
        assert not (await apply(gw))[MAC]["blocked"]
        assert (await api.post(URL,json=CFG)).status_code==200
        assert (await apply(gw))[MAC]["daily_blocked"]
        assert (await db.get_user(user.id)).daily_gb==1


async def test_dashboard_indicates_only_active_permissions(tmp_path):
    import httpx
    from api.app import create_app
    async with lab(tmp_path) as (gw,db,api):
        await prepare(gw,api)
        dev=await db.upsert_device(MAC,quota_mode="disabled")
        await db.upsert_lease(MAC,IP,24)
        app=create_app(db,gw.service,gw.holder,infrastructure=gw.infrastructure,shaping_state_getter=gw._shaping_state)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://lab",
                                     cookies={"qmsession":"local-test"}) as client:
            async def blocked():
                r=await client.get('/api/dashboard')
                assert r.status_code==200
                return next(d['blocked'] for d in r.json()['devices'] if d['id']==dev.id)
            assert await blocked()
            gw._allow_all_active=True
            assert not await blocked()
            await db.update_user(dev.user_id,block_state="admin_off")
            assert await blocked()
