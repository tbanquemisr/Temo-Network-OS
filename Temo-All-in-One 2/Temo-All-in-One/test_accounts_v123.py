"""A rejected change must not add/delete accounts or disconnect clients."""
from unittest.mock import AsyncMock
import pytest
from test_clients_v11 import lab,MAC,IP,ALLOW
from test_devices_v12 import break_events
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("kind",["devices","users"])
async def test_create_event_failure_then_retry_once(tmp_path,kind):
    async with lab(tmp_path) as (gw,db,api):
        before = await db.list_users()
        payload = {"name":"Client"}
        if kind == "devices":
            payload["mac"] = MAC
        await break_events(db)
        r = await api.post(f"/api/{kind}",json=payload)
        assert await db.list_users() == before
        assert await db.get_device(mac=MAC) is None
        assert r.status_code == 503
        await db.conn.execute("DROP TRIGGER fail_event")
        assert (await api.post(f"/api/{kind}",json=payload)).status_code == 201
        assert len(await db.list_users()) == len(before)+1


@pytest.mark.parametrize("kind",["devices","users"])
@pytest.mark.parametrize("blacklist",[False,True])
async def test_failed_delete_keeps_binding_account_and_network(tmp_path,kind,blacklist):
    async with lab(tmp_path) as (gw,db,api):
        assert (await api.post("/api/rogue/allow",json=ALLOW)).status_code == 200
        dev = await db.get_device(mac=MAC)
        user = await db.get_user(dev.user_id)
        target = dev.id if kind=="devices" else user.id
        url = f'/api/{kind}/{target}?blacklist={int(blacklist)}'
        gw.service.kick_network = AsyncMock()
        await break_events(db)
        r = await api.delete(url)
        assert await db.get_user(dev.user_id) == user
        assert await db.get_device(mac=MAC) == dev
        assert await db.get_ip_for_mac(MAC) == IP
        assert MAC not in await db.get_mac_list('deny')
        assert (await gw.service.static_hosts())[MAC] == IP
        gw.service.kick_network.assert_not_called()
        assert r.status_code == 503
        await db.conn.execute("DROP TRIGGER fail_event")
        reply = await api.delete(url)
        assert reply.status_code == 200 and reply.json()["blacklisted"] == blacklist
        assert await db.get_device(mac=MAC) is None
        assert (MAC in await db.get_mac_list('deny')) == blacklist
        assert (await db.get_ip_for_mac(MAC)) == (IP if blacklist else None)
        assert MAC not in await gw.service.static_hosts()
        gw.service.kick_network.assert_awaited_once()


@pytest.mark.parametrize("kind",["devices","users"])
async def test_invalid_identifier_is_a_client_error(tmp_path, kind):
    async with lab(tmp_path) as (gw,db,api):
        assert (await api.delete(f'/api/{kind}/{2**63}')).status_code in (400,422)
        assert (await api.post('/api/devices',json={'mac':MAC,'user_id':2**63})).status_code in (400,422)
        assert await db.get_device(mac=MAC) is None
