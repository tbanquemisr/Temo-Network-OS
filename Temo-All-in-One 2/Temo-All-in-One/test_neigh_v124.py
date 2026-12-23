"""Stale neighbour evidence on later maintenance cycles."""
from pathlib import Path
import pytest
from test_clients_v11 import lab, MAC, OTHER, IP, DYNAMIC

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("source", ["new", "original_live", "dhcp", "conflict", "ambiguous", "adopted", "other_lan", "reserved"])
async def test_second_snapshot(tmp_path, source):
    async with lab(tmp_path) as (gw, db, api):
        if source == "adopted":
            pair = {"mac": MAC, "ip": IP, "unlimited": True}
            assert (await api.post("/api/rogue/allow", json=pair)).status_code == 200
        else:
            await db.upsert_device(MAC)
        gw._neigh_lladdr = {IP: MAC}
        gw._reachable_ipv4 = {IP}
        await gw._reconcile_device_leases()
        assert await db.get_ip_for_mac(MAC) == IP
        if source == "dhcp":
            Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {IP} old *\n")
        if source == "reserved":
            assert (await api.post("/api/network/static-leases", json={"mac": OTHER, "ip": DYNAMIC})).status_code == 200
        new = "192.168.42.20" if source == "other_lan" else DYNAMIC
        gw._neigh_lladdr = {IP: MAC, new: MAC}
        gw._reachable_ipv4 = {new}
        if source == "conflict":
            gw._presence_conflicts = {new}
        if source == "ambiguous":
            gw._neigh_lladdr["10.10.0.115"] = MAC
            gw._reachable_ipv4.add("10.10.0.115")
        if source == "original_live":
            gw._reachable_ipv4.add(IP)
        for _ in range(2):
            await gw._sync_dnsmasq_leases()
            await gw._reconcile_device_leases()
            assert await db.get_ip_for_mac(MAC) == (new if source == "new" else IP)


@pytest.mark.parametrize("change", ["renewed", "adopted", "other_owner", "deleted", "new_reservation"])
async def test_skip_recovery_on_concurrent_write(tmp_path, change):
    async with lab(tmp_path) as (gw, db, api):
        dev = await db.upsert_device(MAC)
        old = await db.upsert_lease(MAC, IP, 24)
        if change == "renewed":
            await db.upsert_lease(MAC, IP, 24, expiry=0)
        if change == "adopted":
            await gw.service.adopt_static_host(MAC, IP)
        if change == "other_owner":
            await db.upsert_lease(OTHER, DYNAMIC, 24)
        if change == "deleted":
            await db.delete_device(dev.id)
        if change == "new_reservation":
            assert (await api.post("/api/network/static-leases", json={"mac": OTHER, "ip": DYNAMIC})).status_code == 200
        assert not await gw.service.restore_neighbour(dev.id, MAC, DYNAMIC, 24, old)
        assert await db.get_ip_for_mac(MAC) != DYNAMIC
        if change == "other_owner":
            assert await db.get_mac_for_ip(DYNAMIC) == OTHER
