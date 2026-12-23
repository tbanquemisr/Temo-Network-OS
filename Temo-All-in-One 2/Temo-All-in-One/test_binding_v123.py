"""Exercise real adoption, DHCP conflict resolution and ARP recovery."""
import json
from pathlib import Path
import pytest
from quota.engine import EngineSnapshot, RogueHost
from test_clients_v11 import lab, MAC, OTHER, IP, DYNAMIC

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('addr', [IP, DYNAMIC])
async def test_static_conflict_suspends_only_the_binding(tmp_path, addr):
    async with lab(tmp_path) as (gw, db, api):
        pair = {"mac": MAC, "ip": addr}
        gw.holder.swap(EngineSnapshot(rogue=[RogueHost(**pair)]))
        if addr == DYNAMIC:
            assert (await api.post('/api/network/static-leases',json=pair)).status_code == 200
        assert (await api.post('/api/rogue/allow',json={**pair, "unlimited":True})).status_code == 200
        dev = await db.get_device(mac=MAC)
        assert await db.get_ip_for_mac(MAC) == addr
        path = Path(gw.cfg.dhcp.lease_file)
        path.write_text(f'0 {OTHER} {addr} other *\n')
        for _ in range(2):
            await gw._sync_dnsmasq_leases()
            gw._neigh_lladdr = {addr: MAC}
            await gw._reconcile_device_leases()
            await gw._sync_static_hosts()
            assert addr in gw._ambiguous_ips
            assert await db.get_mac_for_ip(addr) is None
            assert (await gw.service.static_hosts())[MAC] == addr
            assert (await db.get_device(mac=MAC)).user_id == dev.user_id
        path.write_text('')
        await gw._sync_dnsmasq_leases()
        await gw._sync_static_hosts()
        assert await db.get_ip_for_mac(MAC) == addr
        assert await db.get_ip_for_mac(OTHER) is None


@pytest.mark.parametrize("reverse", [True,False])
async def test_recent_neighbor_takes_priority_over_stale_cache(tmp_path, reverse):
    async with lab(tmp_path) as (gw, db, api):
        await db.upsert_device(MAC)
        rows = [{"dst":IP,"lladdr":MAC,"dev":"enp2s0","state":["STALE"]},
                {"dst":DYNAMIC,"lladdr":MAC,"dev":"enp2s0","state":["REACHABLE"]}]
        gw._ip_run = lambda args: (0,json.dumps(rows[::-1] if reverse else rows))
        await gw._collect_neigh_active()
        await gw._reconcile_device_leases()
        assert await db.get_ip_for_mac(MAC) == DYNAMIC


@pytest.mark.parametrize('reverse',[True,False])
async def test_conflicting_neighbours_do_not_recreate_a_binding(tmp_path, reverse):
    async with lab(tmp_path) as (gw, db, api):
        for mac in [MAC, OTHER]:
            await db.upsert_device(mac)
        rows = [{"dst":IP,"lladdr":m,"dev":"enp2s0","state":["REACHABLE"]} for m in (MAC,OTHER)]
        gw._ip_run = lambda args: (0,json.dumps(rows[::-1] if reverse else rows))
        await gw._collect_neigh_active()
        await gw._reconcile_device_leases()
        assert await db.get_mac_for_ip(IP) is None
        rows.pop()
        await gw._collect_neigh_active()
        await gw._reconcile_device_leases()
        assert await db.get_mac_for_ip(IP) == MAC
