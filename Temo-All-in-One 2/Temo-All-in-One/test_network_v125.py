"""Real DHCP config, SQLite and Gateway integration on two distinct LANs."""
import json
from pathlib import Path
from types import SimpleNamespace
import time
import pytest
from test_clients_v11 import lab, config, MAC, OTHER, IP, DYNAMIC, PLAN, Plan, _make_dns_manager
from test_shared_v123 import prepare, apply
from test_speed_v12 import URL, CFG

SECOND = "10.20.0.15"
SECOND_POOL = "10.20.0.131"
EXTRA = "10.10.0.24"
RES = "/api/network/static-leases"


def dual(tmp):
    cfg = config(tmp)
    plan = Plan({**PLAN, "additional_lans": [
        {"lan_ports":["enp3s0"], "lan_address":"10.20.0.1/24",
         "pool_start":"10.20.0.100", "pool_end":"10.20.0.220"}]})
    cfg.engine.temo_lans = plan.lans
    return cfg, plan


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_reserve_per_lan_with_extra_in_same_network(tmp_path, tagged, reverse):
    cfg, _ = dual(tmp_path)
    manager = _make_dns_manager(cfg)
    addresses = [(IP,""), (EXTRA,""), (SECOND,"")]
    if reverse:
        addresses.insert(0, addresses.pop())
    tag = "set:qmdev16," if tagged else ""
    assert manager.apply([SimpleNamespace(mac=MAC,id=16)], [],
                         [("device",16,"1.1.1.1")] if tagged else [], {}, {MAC:addresses})
    lines = (Path(manager.conf_dir)/manager.tags_file).read_text().splitlines()
    for addr in [IP, SECOND]:
        assert f"dhcp-host={MAC},{tag}{addr}" in lines
    assert f"dhcp-host=id:qmhold-{EXTRA},{EXTRA}" in lines
    assert not manager.apply([SimpleNamespace(mac=MAC,id=16)], [],
                              [("device",16,"1.1.1.1")] if tagged else [], {}, {MAC:addresses})


@pytest.mark.asyncio
async def test_dns_filter_off_still_applies_dhcp(tmp_path):
    cfg, _ = dual(tmp_path)
    cfg.dns_filter.enabled = False
    async with lab(tmp_path, cfg) as (gw, db, api):
        gw.dns_manager = _make_dns_manager(cfg)
        dev = await db.upsert_device(MAC)
        await db.update_user(dev.user_id, dns_server="8.8.4.4")
        for addr in (IP, SECOND):
            r=await api.post(RES, json={"mac":MAC,"ip":addr})
            assert r.status_code == 200
            assert r.json()["primary"] is True
        await gw._sync_dns_rules()
        tags = (Path(cfg.dns_filter.conf_dir)/cfg.dns_filter.tags_file).read_text()
        assert "dhcp-lease-max=" in tags and IP in tags and SECOND in tags
        assert "qmdev" not in tags and "8.8.4.4" not in tags


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("reserved", [False, True])
async def test_live_secondary_lease_wins_after_roam(tmp_path, reverse, reserved):
    cfg, _ = dual(tmp_path)
    async with lab(tmp_path, cfg) as (gw, db, api):
        await prepare(gw, api)
        if reserved:
            for addr in (IP, SECOND):
                await db.set_static_lease(MAC, addr)
        old, new = (IP, SECOND) if reserved else (DYNAMIC, SECOND_POOL)
        rows = [f"0 {MAC} {old} phone *", f"{int(time.time())+600} {MAC} {new} phone *"]
        leases = Path(cfg.dhcp.lease_file)
        leases.write_text("\n".join(rows[::-1] if reverse else rows))
        await gw._sync_dnsmasq_leases()
        device = await db.get_device(mac=MAC)
        for target, nic in [(new,"enp3s0"),(old,"enp2s0")]:
            gw._ip_run=lambda _: (0,json.dumps([dict(dst=target,lladdr=MAC,dev=nic,state=["REACHABLE"])]))
            await gw._collect_neigh_active()
            await gw._sync_dnsmasq_leases()
            state=await apply(gw)
            assert state[MAC]["ip"] == target and not state[MAC]["blocked"]
            assert (await db.get_device(mac=MAC)).user_id == device.user_id
        await api.post(URL,json=CFG)
        assert (await apply(gw))[MAC]["blocked"]


@pytest.mark.asyncio
async def test_secondary_lan_new_neighbor_joins_allow_all(tmp_path):
    cfg, _ = dual(tmp_path)
    async with lab(tmp_path,cfg) as (gw, db, api):
        await prepare(gw,api)
        gw._ip_run = lambda _: (0,json.dumps([dict(dst=SECOND,lladdr=MAC,dev="enp3s0",state=["REACHABLE"])]))
        await gw._collect_neigh_active()
        await gw._register_shared_hosts()
        assert await db.get_ip_for_mac(MAC) == SECOND
        assert not (await apply(gw))[MAC]["blocked"]
        await db.add_mac_list("deny",[MAC])
        assert (await apply(gw))[MAC]["blocked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["stale","wrong_port","pool","blacklist","multiple","off","other_owner"])
async def test_neighbor_does_not_displace_policy(tmp_path, case):
    cfg, _ = dual(tmp_path)
    async with lab(tmp_path,cfg) as (gw, db, api):
        if case!="off": await prepare(gw,api)
        if case=="blacklist": await db.add_mac_list("deny",[MAC])
        if case=="other_owner": await db.set_static_lease(OTHER,SECOND)
        rows=[dict(dst=SECOND_POOL if case=="pool" else SECOND, lladdr=MAC,
                   dev="enp2s0" if case=="wrong_port" else "enp3s0",
                   state=["STALE" if case=="stale" else "REACHABLE"])]
        if case=="multiple": rows.append(dict(dst=IP, lladdr=MAC,dev="enp2s0",state=["REACHABLE"]))
        gw._ip_run=lambda _: (0,json.dumps(rows))
        await gw._collect_neigh_active()
        await gw._register_shared_hosts()
        assert await db.get_device(mac=MAC) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_enabled",[False,True])
async def test_upgrade_keeps_dhcp_fragments_unchanged_until_commit(tmp_path,monkeypatch,filter_enabled):
    from test_repairs import up
    cfg,_=dual(tmp_path)
    cfg.dns_filter.enabled=filter_enabled
    cfg.dhcp.enable=True
    cfg.dhcp.reload_dnsmasq=False
    etc=tmp_path/'etc'
    cfg.dns_filter.conf_dir=str(etc/'dnsmasq.d')
    cfg.dhcp.ignore_file=str(etc/'dnsmasq.d'/'quota-ignore.conf')
    tags=Path(cfg.dns_filter.conf_dir)/'quota-tags.conf'
    tags.parent.mkdir(parents=True)
    tags.write_text(f'dhcp-host={MAC},{IP}\n')
    Path(cfg.dhcp.ignore_file).write_text(f'dhcp-host={OTHER},ignore\n')
    monkeypatch.setattr(up,'ETC',etc)
    monkeypatch.setattr(up,'NETPLAN',tmp_path/'netplan')
    monkeypatch.setattr(up,'DATA',tmp_path/'data')
    monkeypatch.setattr(up,'ROOT',tmp_path)
    monkeypatch.setenv("TEMO_UPDATER_ROOT",str(tmp_path))
    async with lab(tmp_path,cfg) as (gw,db,api):
        gw.dns_manager=_make_dns_manager(cfg)
        for addr in (IP,SECOND):
            await db.set_static_lease(MAC,addr)
        up.journal().write_text('{"phase":"prepared"}')
        before=up.network_fingerprint()
        await gw._sync_dns_rules()
        await gw._sync_refuse_fragment()
        assert up.network_fingerprint()==before
        up.journal().unlink()
        await gw._sync_dns_rules()
        assert await gw._sync_refuse_fragment()
        assert SECOND in tags.read_text() and IP in tags.read_text()
        assert Path(cfg.dhcp.ignore_file).read_text()==''
