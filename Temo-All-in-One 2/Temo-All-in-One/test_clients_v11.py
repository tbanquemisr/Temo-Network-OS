"""Temo v11. Real FastAPI routes, SQLite transactions and gateway maintenance."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import time

import httpx
import pytest
from api.app import create_app
from core.config import Config, WafConfig
from quota.engine import EngineSnapshot, RogueHost
from quota.service import QuotaService
from run import Gateway, _make_dns_manager
from temo.budget import budget_commands
from temo.routed import Plan
from test_repairs import PLAN

MAC = "c4:27:28:11:22:33"
OTHER = "30:42:40:11:22:33"
IP = "10.10.0.12"
DYNAMIC = "10.10.0.111"
PAIR = {"mac": MAC, "ip": IP}
ALLOW = {**PAIR, "unlimited": True}


def config(tmp):
    cfg = Config(db_path=str(tmp / "test.db"))
    cfg.engine.temo_strict_mac = True
    cfg.engine.client_subnet = "10.10.0.0/23"
    cfg.dhcp.interface = "enp2s0"
    cfg.dhcp.gateway_ip = "10.10.0.1"
    cfg.dhcp.subnet = "255.255.254.0"
    cfg.dhcp.pool_start = "10.10.0.100"
    cfg.dhcp.pool_end = "10.10.1.254"
    cfg.dhcp.lease_file = str(tmp / "dnsmasq.leases")
    cfg.dns_filter.conf_dir = str(tmp / "fragments")
    cfg.dns_filter.reload_dnsmasq = False
    Path(cfg.dhcp.lease_file).touch()
    return cfg


@asynccontextmanager
async def lab(tmp, cfg=None):
    gw = Gateway(cfg or config(tmp))
    db = gw.database
    await db.connect()
    try:
        await db.set_setting("session_token", "local-test")
        await gw.service.open_period()
        gw.holder.swap(EngineSnapshot(rogue=[RogueHost(**PAIR, vendor="zte")]))
        app = create_app(db, gw.service, gw.holder, infrastructure=gw.infrastructure,
                         waf_config=WafConfig(mode="strict"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://lab", cookies={"qmsession": "local-test"},
                                     headers={"x-qm-csrf": "1"}) as client:
            yield gw, db, client
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_allow_is_metered_by_its_own_revocable_account(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        prior = await db.create_user("Other", "auto")
        await gw.service.recompute_allowances()
        share = (await db.get_bundle()).allowances[prior.id]
        r = await c.post("/api/rogue/allow", json=ALLOW)
        assert r.status_code == 200, r.text
        device = await db.get_device(mac=MAC)
        assert device is not None
        owner = await db.get_user(device.user_id)
        assert owner.exempt_quota and not owner.protected and owner.quota_mode == "fixed"
        assert (await db.get_bundle()).allowances[prior.id] == share
        assert await db.get_mac_list("allow") == []
        assert (await c.get("/api/rogue")).json() == []
        await gw._sync_dnsmasq_leases()
        state = (await gw.service.snapshot_state())[MAC]
        assert state["ip"] == IP and not state["blocked"] and state["temo_budget_bytes"] is None
        commands = budget_commands({IP: MAC}, {MAC: state["blocked"]},
                                   {MAC: (state["temo_account_id"], state["temo_budget_bytes"])},
                                   "10.10.0.0/23", gateway="10.10.0.1")
        assert any(f"{IP} . {MAC}" in cmd for cmd in commands)
        await db.update_user(owner.id, block_state="admin_off")
        assert (await gw.service.snapshot_state())[MAC]["blocked"]
        assert (await c.post("/api/rogue/allow", json=ALLOW)).status_code == 409
        assert len(await db.list_users()) == 3


@pytest.mark.asyncio
async def test_allow_existing_owner_retains_quota_and_usage(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        u = await db.create_user("Home", "fixed", 5)
        other = await db.upsert_device(OTHER, user_id=u.id)
        await db.add_usage(other.id, gw.service._now().date().isoformat(), 512, 512)
        await gw.service.recompute_allowances()
        r = await c.post("/api/rogue/allow", json={**PAIR, "user_id": u.id})
        assert r.status_code == 200, r.text
        state = await gw.service.snapshot_state()
        assert MAC in state and state[MAC]["temo_account_id"] == u.id
        assert state[MAC]["temo_budget_bytes"] == 5 * 1024**3 - 1024
        assert not (await db.get_user(u.id)).exempt_quota
        assert len(await db.list_users()) == 2


@pytest.mark.asyncio
async def test_manage_stays_locked_until_assignment(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        r = await c.post("/api/rogue/adopt", json=PAIR)
        assert r.status_code == 201, r.text
        assert (await gw.service.snapshot_state())[MAC]["blocked"]
        assert not (await db.get_user(r.json()["user_id"])).exempt_quota
        assert (await c.get("/api/dashboard")).json()["rogue"] == []


@pytest.mark.asyncio
async def test_legacy_allow_and_toggle_cannot_claim_access_in_strict_mode(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        await db.set_setting("block_unmanaged", "0")
        await db.add_mac_list("allow", [MAC])
        d = (await c.get("/api/dashboard")).json()
        assert d["unmanaged_block"] and d["unmanaged_required"]
        assert d["rogue"][0]["blocked"] and not d["rogue"][0]["allowed"]
        assert (await c.post("/api/unmanaged-policy", json={"enabled": False})).status_code == 409
        assert (await c.post("/api/rogue/allow", json={"mac": MAC})).status_code == 409
        assert await db.get_device(mac=MAC) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["deny", "other_lease", "reserved", "stale", "gateway",
                                       "outside", "dynamic", "invalid_mac", "disabled_owner"])
async def test_refuse_conflicts_without_partial_adoption(tmp_path, condition):
    async with lab(tmp_path) as (gw, db, c):
        body = dict(ALLOW)
        if condition == "deny":
            await db.add_mac_list("deny", [MAC])
        if condition == "other_lease":
            await db.upsert_lease(OTHER, IP, 24)
        if condition == "reserved":
            await db.set_static_lease(OTHER, IP)
        if condition == "stale":
            gw.holder.swap(EngineSnapshot(rogue=[RogueHost(ip=IP, mac=OTHER)]))
        if condition == "disabled_owner":
            u = await db.create_user("disabled", "disabled")
            body = {**PAIR, "user_id": u.id}
        if condition in ("gateway", "outside", "dynamic", "invalid_mac"):
            body["ip"] = {"gateway": "10.10.0.1", "outside": "192.168.1.4",
                          "dynamic": DYNAMIC}.get(condition, IP)
            if condition == "invalid_mac":
                body["mac"] = "ff:ff:ff:ff:ff:ff"
            gw.holder.swap(EngineSnapshot(rogue=[RogueHost(ip=body["ip"], mac=body["mac"])]))
        users = await db.list_users()
        r = await c.post("/api/rogue/allow", json=body)
        assert r.status_code in (400, 409), r.text
        assert await db.list_users() == users and await db.get_mac_list("allow") == []
        assert await db.get_device(mac=MAC) is None and await gw.service.static_hosts() == {}


@pytest.mark.asyncio
async def test_event_write_error_rolls_back_allow_instead_of_500(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        await db.conn.executescript("""CREATE TRIGGER fail_event BEFORE INSERT ON events
            BEGIN SELECT RAISE(ABORT, 'lab failure'); END;""")
        r = await c.post("/api/rogue/allow", json=ALLOW)
        assert r.status_code == 503, r.text
        assert await db.get_mac_list("allow") == [] and await db.get_device(mac=MAC) is None
        assert len(await db.list_users()) == 1 and not await db.list_leases()
        assert not await gw.service.static_hosts()


@pytest.mark.asyncio
async def test_simultaneous_allow_creates_one_account(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        replies = await asyncio.gather(*(c.post("/api/rogue/allow", json=ALLOW) for _ in range(2)))
        assert sorted(r.status_code for r in replies) == [200, 409]
        assert len(await db.list_users()) == 2 and len(await db.list_leases()) == 1


@pytest.mark.asyncio
async def test_real_dhcp_binding_and_case_normalization(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        end = int(time.time()) + 7200
        p = Path(gw.cfg.dhcp.lease_file)
        p.write_text(f"{end} {MAC.upper()} {DYNAMIC} phone *\n")
        await gw._sync_dnsmasq_leases()
        assert await db.get_ip_for_mac(MAC) == DYNAMIC
        d = await db.get_device(mac=MAC)
        assert d and (await gw.service.snapshot_state())[MAC]["blocked"]
        initial = (await db.list_leases())[0]
        assert initial.lease_end == end
        await gw._sync_dnsmasq_leases()
        assert (await db.list_leases())[0] == initial
        p.write_text(f"{end+1} {MAC} 10.10.1.110 phone *\n")
        await gw._sync_dnsmasq_leases()
        assert await db.get_ip_for_mac(MAC) == "10.10.1.110"
        assert (await db.get_device(mac=MAC)).id == d.id
        assert (await c.get("/api/rogue")).json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [
    f"bad {MAC} {DYNAMIC}", f"0 {MAC} not-an-ip", f"0 {MAC} 10.10.1.255",
    f"0 {MAC} 10.10.0.1", f"0 {MAC} 192.168.0.44", f"1 {MAC} {DYNAMIC}",
    f"0 ff:ff:ff:ff:ff:ff {DYNAMIC}", f"0 00:00:00:00:00:00 {DYNAMIC}",
    f"0 {MAC} {DYNAMIC}\n0 {OTHER} {DYNAMIC}"])
async def test_bad_or_ambiguous_leases_are_not_authorized(tmp_path, line):
    async with lab(tmp_path) as (gw, db, c):
        Path(gw.cfg.dhcp.lease_file).write_text(line + "\n")
        await gw._sync_dnsmasq_leases()
        assert not await db.list_leases() and len(await db.list_devices()) == 1


@pytest.mark.asyncio
async def test_renewal_replaces_static_binding_and_stale_scan_cannot_shadow_dhcp(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        assert (await c.post("/api/rogue/adopt", json=PAIR)).status_code == 201
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {DYNAMIC} phone *\n")
        await gw._sync_dnsmasq_leases()
        await gw._sync_static_hosts()
        assert await db.get_ip_for_mac(MAC) == DYNAMIC and not await gw.service.static_hosts()
        gw._rogues = [RogueHost(ip=DYNAMIC, mac=OTHER)]
        state = await gw.service.snapshot_state()
        await gw._apply_unmanaged_block(state)
        assert OTHER not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["10.10.0.1", "10.10.1.255", "10.20.0.4", DYNAMIC])
async def test_static_reservation_rejects_invalid_or_busy_addresses(tmp_path, ip):
    async with lab(tmp_path) as (gw, db, c):
        await db.upsert_lease(OTHER, DYNAMIC, 24)
        r = await c.post("/api/network/static-leases", json={"mac": MAC, "ip": ip})
        assert r.status_code in (400, 409), r.text
        assert not await db.list_static_leases()
        assert await db.get_mac_for_ip(DYNAMIC) == OTHER


@pytest.mark.asyncio
async def test_reservation_outside_pool_can_be_used_and_renewed(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        r = await c.post("/api/network/static-leases", json=PAIR)
        assert r.status_code == 200, r.text
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {IP} phone *\n")
        await gw._sync_dnsmasq_leases()
        assert await db.get_ip_for_mac(MAC) == IP
        assert await db.get_device(mac=MAC)


@pytest.mark.asyncio
async def test_neighbor_recovery_ignores_unrelated_leases_and_rejects_reserved_ips(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        await db.upsert_device(MAC)
        await db.upsert_lease(OTHER, "10.10.0.151", 1)
        await db.upsert_lease("c4:27:28:11:22:34", "10.10.0.152", 1)
        gw._neigh_lladdr = {"10.10.0.1": MAC, IP: MAC}
        await gw._reconcile_device_leases()
        assert await db.get_ip_for_mac(MAC) == IP
        await db.delete_lease(MAC)
        gw._neigh_lladdr = {"10.10.0.1": MAC}
        await gw._reconcile_device_leases()
        assert await db.get_ip_for_mac(MAC) is None


def test_generated_dns_config_covers_entire_pool(tmp_path):
    cfg = config(tmp_path)
    manager = _make_dns_manager(cfg)
    manager.apply([], [], [], {})
    raw = Plan(PLAN).dnsmasq() + "".join(p.read_text() for p in Path(manager.conf_dir).glob("*.conf"))
    capacities = [int(s.split("=")[1]) for s in raw.splitlines() if s.startswith("dhcp-lease-max=")]
    assert len(capacities) == 1 and capacities[0] >= 411
    assert "option:router,10.10.0.1" in raw and "option:dns-server,10.10.0.1" in raw

@pytest.mark.asyncio
async def test_arp_recovery_respects_secondary_lan_and_ignores_failed_neighbors(tmp_path):
    cfg = config(tmp_path)
    plan = Plan({**PLAN, "additional_lans": [{"lan_ports":["enp3s0"], "lan_address":"10.20.0.1/24",
                                           "pool_start":"10.20.0.100","pool_end":"10.20.0.220"}]})
    cfg.engine.temo_lans = plan.lans
    async with lab(tmp_path, cfg) as (gw, db, c):
        await db.upsert_device(MAC)
        import json
        gw._ip_run = lambda args: (0, json.dumps([
            {"dst":"10.10.0.44", "lladdr":MAC, "state":["FAILED"],"dev":"enp2s0"},
            {"dst":"10.10.0.49", "lladdr":MAC, "state":["REACHABLE"],"dev":"enp1s0"},
            {"dst":"10.20.0.130", "lladdr":MAC, "state":["REACHABLE"],"dev":"enp3s0"}]))
        await gw._collect_neigh_active()
        await gw._reconcile_device_leases()
        assert await db.get_ip_for_mac(MAC) == "10.20.0.130"


def test_dns_restart_failure_restores_previous_fragment(tmp_path, monkeypatch):
    import subprocess
    cfg = config(tmp_path)
    manager = _make_dns_manager(cfg)
    manager.apply([], [], [], {})
    tags = Path(manager.conf_dir) / manager.tags_file
    original = tags.read_text()
    def command(argv, **kwargs):
        if argv[0] == "dnsmasq":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(subprocess, "run", command)
    manager.reload_dnsmasq = True
    assert not manager.apply([], [], [], {}, {MAC: IP})
    assert tags.read_text() == original


def test_failed_dhcp_refusal_is_not_reported_as_success(tmp_path, monkeypatch):
    import subprocess
    p = tmp_path / "ignore.conf"
    p.write_text("# original\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, "", "bad config"))
    assert not Gateway._refuse_fragment_sync(p, {MAC}, True, "lab.conf", "lab-dns")
    assert p.read_text() == "# original\n"


def test_disconnect_preserves_dnsmasq_owned_lease_file(tmp_path, monkeypatch):
    import shutil
    p = tmp_path / "dnsmasq.leases"
    before = f"0 {MAC} {DYNAMIC} phone *\n0 {OTHER} 10.10.0.122 printer *\n"
    p.write_text(before)
    monkeypatch.setattr(shutil, "which", lambda command: None)
    QuotaService._disconnect_client_hardware_sync(MAC, DYNAMIC, str(p), [], True)
    assert p.read_text() == before


@pytest.mark.asyncio
async def test_static_reservation_cannot_be_stolen_by_concurrent_requests(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        replies = await asyncio.gather(*(c.post("/api/network/static-leases", json={"mac": m, "ip": IP})
                                         for m in (MAC, OTHER)))
        assert sum(r.status_code == 200 for r in replies) == 1
        assert all(r.status_code in {200,400,409} for r in replies)
        assert len(await db.list_leases()) == 1
        assert (await db.get_static_lease_by_ip(IP))["mac"] == await db.get_mac_for_ip(IP)

@pytest.mark.asyncio
async def test_authorization_and_csrf_still_required(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        c.headers["origin"] = "http://lab"
        del c.headers["x-qm-csrf"]
        assert (await c.post("/api/rogue/allow", json=ALLOW)).status_code == 403
        c.cookies.clear()
        assert (await c.post("/api/rogue/allow", json=ALLOW)).status_code == 401
        assert not await db.get_device(mac=MAC)


@pytest.mark.asyncio
async def test_dhcp_contact_suppresses_stale_allow_request(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {DYNAMIC} phone *\n")
        response = await c.post("/api/rogue/allow", json=ALLOW)
        assert response.status_code == 409
        assert not await db.get_device(mac=MAC)
        await gw._sync_dnsmasq_leases()
        assert await db.get_ip_for_mac(MAC) == DYNAMIC
        assert (await gw.service.snapshot_state())[MAC]["blocked"]


@pytest.mark.asyncio
async def test_allow_does_not_accept_an_oversized_owner_id(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        reply = await c.post("/api/rogue/allow", json={**PAIR, "user_id":10**25})
        assert reply.status_code == 422
        assert not await db.get_device(mac=MAC)


@pytest.mark.asyncio
async def test_dhcp_multi_lan_capacity_covers_all_clients(tmp_path):
    cfg = config(tmp_path)
    cfg.engine.temo_lans = Plan({**PLAN,"additional_lans":[
        {"lan_ports":[f"lan{i}"], "lan_address":f"10.{i}.0.1/23", "pool_start":f"10.{i}.0.100",
         "pool_end":f"10.{i}.1.254"} for i in (20,30)]}).lans
    manager = _make_dns_manager(cfg)
    manager.apply([], [], [], {})
    assert any(line.startswith("dhcp-lease-max=") and int(line.split("=")[1]) >= 1233
               for line in (Path(manager.conf_dir) / manager.tags_file).read_text().splitlines())


@pytest.mark.asyncio
async def test_large_address_pool_does_not_restart_dns_for_unrelated_edits(tmp_path):
    manager = _make_dns_manager(config(tmp_path))
    manager.apply([], [], [], {})
    assert not manager.apply([], [], [], {})


@pytest.mark.asyncio
async def test_reserved_management_device_is_never_adopted(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        await gw.infrastructure.save({"name":"Lab AP","mac":MAC,"management_ip":IP})
        assert (await c.post("/api/rogue/allow", json=ALLOW)).status_code == 409
        assert await db.get_device(mac=MAC) is None


@pytest.mark.asyncio
async def test_static_device_does_not_claim_real_dhcp_lease_in_other_mac(tmp_path):
    async with lab(tmp_path) as (gw, db, c):
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {OTHER} {DYNAMIC} phone *\n")
        r = await c.post("/api/network/static-leases", json={"mac": MAC, "ip":DYNAMIC})
        assert r.status_code == 409
        assert await db.list_static_leases() == []

@pytest.mark.asyncio
async def test_registered_bridge_leaves_unmanaged_list_and_client_is_independent(tmp_path):
    async with lab(tmp_path) as (gw, db, client):
        ap = await client.post("/api/infrastructure", json={"name":"Bridge A","mac":MAC,"management_ip":IP})
        assert ap.status_code==201, ap.text
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {OTHER} {DYNAMIC} phone *\n")
        await gw._sync_dnsmasq_leases()
        assert await db.get_ip_for_mac(OTHER)==DYNAMIC
        assert await db.get_device(mac=MAC) is None
        assert (await client.get('/api/rogue')).json()==[]
        gw._rogues=gw.holder.get().rogue
        state=await gw.service.snapshot_state()
        await gw._apply_unmanaged_block(state)
        assert MAC not in state and OTHER in state

def test_dhcp_discovery_does_not_restart_dnsmasq_when_no_tag_needed(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from unittest.mock import Mock
    mgr = _make_dns_manager(config(tmp_path))
    reload = Mock(return_value=True)
    monkeypatch.setattr(mgr, "_reload", reload)
    mgr.reload_dnsmasq = True
    assert mgr.apply([], [], [], {})
    dev = NS(id=16, mac=MAC)
    assert not mgr.apply([dev], [], [], {7:[16]})
    assert reload.call_count == 1
    assert mgr.apply([dev], [], [("user",7,"1.1.1.1")], {7:[16]}, {MAC:IP})
    assert f"dhcp-host={MAC},set:qmdev16,{IP}" in (Path(mgr.conf_dir)/mgr.tags_file).read_text()
    assert "tag:qmdev16,option:dns-server,1.1.1.1" in (Path(mgr.conf_dir)/mgr.rules_file).read_text()
    assert mgr.apply([dev], [], [], {7:[16]}, {MAC:IP})
    assert f"dhcp-host={MAC},{IP}" in (Path(mgr.conf_dir)/mgr.tags_file).read_text()
    assert not mgr.apply([], [], [], {}, {MAC:IP})

def test_fragment_write_failure_restores_other_files_and_does_not_restart(tmp_path,monkeypatch):
    from unittest.mock import Mock
    m = _make_dns_manager(config(tmp_path))
    assert m.apply([], [], [], {})
    old = {p: p.read_bytes() for p in Path(m.conf_dir).iterdir()}
    write = m._write_if_changed
    def fail_rules(path, content):
        if path.name == m.rules_file:
            raise OSError("test disk error")
        return write(path, content)
    monkeypatch.setattr(m, "_write_if_changed", fail_rules)
    restart = Mock(return_value=True)
    monkeypatch.setattr(m,"_reload",restart)
    m.reload_dnsmasq=True
    assert not m.apply([], [], [("global",None,"1.1.1.1")], {}, {MAC:IP})
    assert old == {p: p.read_bytes() for p in Path(m.conf_dir).iterdir()}
    restart.assert_not_called()
