"""Regression coverage from the full package review. No host network changes."""
import json
from pathlib import Path
import pytest
import host_prepare as hp
from test_full_uninstall import u
from test_clients_v11 import lab, config, MAC, OTHER, IP, DYNAMIC
from quota.engine import EngineSnapshot, RogueHost
from quota.shaping import TcShaper
from quota.lan_interface import LanSelection

RES = "/api/network/static-leases"


@pytest.mark.asyncio
@pytest.mark.parametrize("one", [False, True])
async def test_manual_pool_client_keeps_reservation_until_it_uses_dhcp(tmp_path, one):
    async with lab(tmp_path) as (gw, db, api):
        pair = dict(mac=MAC, ip=DYNAMIC)
        gw.holder.swap(EngineSnapshot(rogue=[RogueHost(**pair)]))
        assert (await api.post(RES, json=pair)).status_code == 200
        assert (await api.post("/api/rogue/allow", json=dict(**pair, unlimited=True))).status_code == 200
        url = RES + "/" + MAC + (("?ip=" + DYNAMIC) if one else "")
        result = await api.delete(url)
        assert result.status_code == 409
        assert (await db.get_static_lease(MAC))['ip'] == DYNAMIC
        assert (await gw.service.static_hosts())[MAC] == DYNAMIC
        Path(gw.cfg.dhcp.lease_file).write_text(f"0 {MAC} {DYNAMIC} device *\n")
        await gw._sync_dnsmasq_leases()
        assert (await api.delete(url)).status_code == 200
        assert await db.get_ip_for_mac(MAC) == DYNAMIC


@pytest.mark.asyncio
async def test_allow_does_not_guess_between_two_live_owners(tmp_path):
    async with lab(tmp_path) as (gw, db, api):
        gw.holder.swap(EngineSnapshot(rogue=[RogueHost(mac=mac, ip=IP) for mac in (MAC, OTHER)]))
        response = await api.post("/api/rogue/allow", json=dict(mac=MAC,ip=IP,unlimited=True))
        assert response.status_code == 409
        assert not await db.get_device(mac=MAC)
        assert await db.get_mac_for_ip(IP) is None


@pytest.mark.asyncio
async def test_same_ipv6_in_two_spellings_conflicts_even_with_legacy_data(tmp_path):
    async with lab(tmp_path) as (gw, db, api):
        await db.set_static_lease(MAC, IP, ip6="fd00::1")
        await db.conn.execute("UPDATE static_leases SET ip6='fd00:0:0:0:0:0:0:1'")
        await db.conn.commit()
        r = await api.post(RES, json=dict(mac=OTHER,ip=DYNAMIC,ip6="fd00::1"))
        assert r.status_code in (400,409)
        assert not await db.get_static_lease(OTHER)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["::", "fd00::2%eth0", "fe80::a"])
async def test_nonassignable_ipv6_not_written_to_dnsmasq(tmp_path,value):
    async with lab(tmp_path) as (gw, db, api):
        r = await api.post(RES, json=dict(mac=MAC,ip=IP,ip6=value))
        assert r.status_code == 422
        assert not await db.get_static_lease(MAC)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["/api/history/live?device_id=unknown", "/api/history/nope/analytics",
                                 "/api/history/9223372036854775808", "/api/history/9223372036854775808/analytics"])
async def test_bad_history_id_is_a_client_error(tmp_path, url):
    async with lab(tmp_path) as (_, db, api):
        assert (await api.get(url)).status_code in (400,404,422)


def test_rebind_keeps_download_plan_and_upload_line(tmp_path,monkeypatch):
    cfg=config(tmp_path)
    cfg.shaping.interface="lan0"
    def run(args,*a,**kw):
        return 0, "[]"
    shaper=TcShaper(cfg,run)
    monkeypatch.setattr(shaper,"start",lambda:None)
    monkeypatch.setattr(shaper,"_apply",lambda:True)
    monkeypatch.setattr(shaper,"_teardown",lambda:None)
    shaper.available=True
    shaper.update_state([],True,80,5,download_cap=3)
    assert shaper.effective_download == 3
    assert shaper.rebind(LanSelection("lan1",3,"explicit"))
    assert shaper.effective_download == 3
    assert shaper._total_up==5


@pytest.mark.parametrize("desktop,network", [("restoring",None),("pending",None),(None,"applying"),
                                             (None,"reverting"),("confirmed","reverted")])
def test_missing_recovery_evidence_never_offers_resume(tmp_path,monkeypatch,desktop,network):
    for key,name in (("APP","opt/temo"),("DATA","var/lib/temo"),("ETC","etc/temo")):
        folder=tmp_path/name
        folder.mkdir(parents=True)
        monkeypatch.setattr(hp,key,folder)
    monkeypatch.setattr(hp,'FOREIGN',())
    monkeypatch.setattr(hp,'PATHS',())
    (hp.APP/'release.version').write_text('1.0.0-lab.vpn9-stability')
    if desktop:
        p=hp.DATA.parent/"temo-desktop-setup/state.json"
        p.parent.mkdir()
        p.write_text(json.dumps(dict(phase=desktop)))
    if network:
        p=hp.DATA/"network-transaction/journal.json"
        p.parent.mkdir()
        p.write_text(json.dumps(dict(phase=network,installed=False)))
    assert hp.inspect()['state']=='blocked'


def test_removal_stops_if_network_manager_did_not_return(tmp_path,monkeypatch):
    monkeypatch.setattr(u,'safe_paths',lambda:[])
    monkeypatch.setattr(u,'run',lambda *args:None)
    monkeypatch.setattr(u,'present',lambda p:False)
    monkeypatch.setattr(u,'active',lambda name:False)
    monkeypatch.setattr(u,'record',lambda path:dict(phase='reverted',installed=False) if path==u.JOURNAL else
                        dict(phase='restored',units={'NetworkManager.service':{'active':True}}))
    removed=[]
    with pytest.raises(u.Unsafe):
        u.execute(lambda:None,lambda:None,u.check_restored,lambda:removed.append(True))
    assert not removed


@pytest.mark.parametrize("kind", ["archive","option9"])
def test_reject_readable_sqlite_without_subscriber_tables(tmp_path, kind):
    import sqlite3, tarfile, importlib.util
    from contextlib import closing
    db=tmp_path/'quota.db'
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE settings(key TEXT, value TEXT)")
        conn.commit()
        assert conn.execute("PRAGMA quick_check").fetchall()==[("ok",)]
    if kind=="archive":
        path=tmp_path/'temo-uninstall-test.tar.gz'
        with tarfile.open(path, 'w:gz') as tf:
            tf.add(db,arcname='var/lib/temo/quota.db')
        Path(str(path)+'.sha256').write_text(f"{u.digest(path)}  {path.name}\n")
        with pytest.raises(u.Unsafe):
            u.verify_archive(path)
    else:
        spec=importlib.util.spec_from_file_location("maint122",Path(__file__).parent/'local-release/Temo-Maintenance.py')
        m=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with pytest.raises(m.Error):
            m.db_check(db)


def test_uninstall_rejects_lost_customer_database(tmp_path,monkeypatch):
    monkeypatch.setattr(u, 'BACKUPS', tmp_path/'private')
    monkeypatch.setattr(u, 'DATA', tmp_path/'state')
    monkeypatch.setattr(u, 'DESKTOP', tmp_path/'desktop')
    monkeypatch.setattr(u, 'ETC', tmp_path/'etc')
    monkeypatch.setattr(u, 'JOURNAL', u.DATA/'network-transaction/journal.json')
    u.JOURNAL.parent.mkdir(parents=True)
    u.JOURNAL.write_text('{"phase":"reverted","installed":false}')
    monkeypatch.setattr(u, 'check_file', lambda *a:None)
    monkeypatch.setattr(u, 'active', lambda name:False)
    monkeypatch.setattr(u, 'archive', lambda *a,**kw:tmp_path/'no-customer-data.tar.gz')
    with pytest.raises(u.Unsafe):
        u.backup(repair=True)


def test_offline_switch_is_visible_to_rollback(tmp_path,monkeypatch):
    """Exercise real history lookup on a disposable tree with no host network."""
    up=u.updater_module()
    app=tmp_path/'temo'
    app.mkdir()
    source=next(iter(up.PREVIOUS_MANIFESTS))
    (app/'release.sha256').write_text(source)
    (app/'SHA256SUMS').write_text("")
    for key,value in (('APP',app),('UPDATER',tmp_path/'history'),('DATA',tmp_path/'data'),
                      ('ETC',tmp_path/'etc'),('NETPLAN',tmp_path/'netplan')):
        monkeypatch.setattr(u,key,value)
    up.APP=app
    up.ROOT=u.UPDATER
    def exchange(live,candidate):
        tmp=tmp_path/'between'
        live.rename(tmp)
        candidate.rename(live)
        tmp.rename(candidate)
    def stage(package,candidate,prior):
        (candidate/'release.sha256').write_text(up.LOCAL_TARGET)
    monkeypatch.setattr(u,"require_offline",lambda *a:None)
    monkeypatch.setattr(u,"recovery_plan",lambda:[])
    monkeypatch.setattr(u,"run",lambda *a:None)
    up.exchange=exchange
    up.stage_package=stage
    up.same_runtime=lambda *a:None
    up.installed_identity=lambda path=app:(path/'release.sha256').read_text().strip()
    u.install_offline(up,source)
    assert up.installed_identity()==up.LOCAL_TARGET
    destination=tmp_path/'rollback'
    destination.mkdir()
    assert up.stage_rollback(destination,up.LOCAL_TARGET)==source
    assert up.installed_identity(destination)==source
