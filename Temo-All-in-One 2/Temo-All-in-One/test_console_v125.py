"""Recovery of a confirmed but unnumbered LAN without touching the WAN."""
import base64
import json
import sqlite3
from pathlib import Path
import pytest
import yaml
from test_clients_v11 import PLAN, MAC, OTHER, lab
from test_full_uninstall import u

LAN = 'enp2s0'
CIDR = '10.10.0.1/23'


def case(root):
    manifest = dict(PLAN,interface_macs={LAN:MAC,'enp1s0':OTHER})
    network = {"network":{"version":2,"ethernets":{LAN:{"renderer":"networkd","addresses":[CIDR],
                 "match":{"macaddress":MAC},"set-name":LAN,"dhcp4":False}}}}
    journal={"version":1,"phase":"confirmed","installed":False,"candidate":{}}
    for name,raw in [('etc/temo/routed.json',json.dumps(manifest)),('etc/netplan/90-temo.yaml',yaml.safe_dump(network))]:
        p=root/name
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(raw)
        journal['candidate'][name]={"data":base64.b64encode(raw.encode()).decode()}
    j=root/'var/lib/temo/network-transaction/journal.json'
    j.parent.mkdir(parents=True)
    j.write_text(json.dumps(journal))
    return journal, j


def devices():
    return [dict(ifname=LAN,address=MAC,flags=["BROADCAST"],addr_info=[]),
            dict(ifname="enp1s0",address=OTHER,flags=["UP"],addr_info=[dict(family="inet",local="192.168.11.10",prefixlen=24)])]


def test_missing_address_safely_restored(tmp_path):
    from temo import lan_recovery as lr
    case(tmp_path)
    items=devices()
    assert lr.actions(tmp_path,items)==[["ip","link","set","dev",LAN,"up"],
        ["ip","-4","addr","add",CIDR,"dev",LAN]]
    items[0]["flags"].append("UP")
    assert len(lr.actions(tmp_path,items))==1
    items[0]["addr_info"]=[dict(family="inet",local="10.10.0.1",prefixlen=23)]
    assert lr.actions(tmp_path,items)==[]


@pytest.mark.parametrize("reason",["wrong_mac","missing","master","wan_has_ip","new_profile","modified",
                                   "pending","wrong_prefix","foreign_ip","wrong_port","unknown_journal","unknown_version"])
def test_refuse_unverified_lan(tmp_path,reason):
    from temo import lan_recovery as lr
    journal,j=case(tmp_path)
    items=devices()
    if reason=="wrong_mac":items[0]["address"]=OTHER
    if reason=="missing":items.pop(0)
    if reason=="master":items[0]["master"]="foreign"
    if reason=="wan_has_ip":items[1]["addr_info"].append(dict(family="inet",local="10.10.0.1",prefixlen=23))
    if reason=="new_profile":(tmp_path/"etc/temo/routed.json").write_text(json.dumps(PLAN))
    if reason=="modified":(tmp_path/"etc/netplan/90-temo.yaml").write_text("network: {}")
    if reason=="unknown_version":journal["version"]=2
    if reason=="pending":journal["phase"]="pending"
    if reason=="wrong_prefix":items[0]["addr_info"].append(dict(family="inet",local="10.10.0.1",prefixlen=24))
    if reason=="foreign_ip":items[0]["addr_info"].append(dict(family="inet",local="10.55.0.1",prefixlen=24))
    if reason=="wrong_port":items[0]["ifname"]="enp1s1"
    if reason=="unknown_journal":journal["candidate"]={}
    j.write_text(json.dumps(journal))
    with pytest.raises(ValueError): lr.actions(tmp_path,items)


@pytest.mark.parametrize("kind",["clean","empty","pending","mismatch","absent","bad","active_writer"])
@pytest.mark.asyncio
async def test_offline_meter_checks(tmp_path,kind):
    from temo import lan_recovery as lr
    import fcntl
    async with lab(tmp_path) as (gw,db,api):
        path=Path(db.path)
        token="b"*32
        credit=dict(token=token,next=2,holds={"2026-11-01":{"2":1024}},windows={})
        if kind=="pending":credit["windows"]={"1":{"account":2,"paid":0,"size":4096}}
        if kind=="mismatch":credit["token"]="c"*32
        if kind!="clean":await db.set_setting("temo_metering_active",token)
        if kind not in ("clean","absent"):
            await db.set_setting("temo_credit_v1","invalid" if kind=="bad" else json.dumps(credit))
        hold=path.with_suffix(".temo-meter.lock").open("a")
        try:
            if kind=="active_writer":fcntl.flock(hold,fcntl.LOCK_EX)
            if kind in ("clean","empty"):
                lr.finish_empty_meter(path)
                assert not await db.get_setting("temo_metering_active","")
                if kind=="empty":
                    new=json.loads(await db.get_setting("temo_credit_v1"))
                    assert new==dict(credit,token=None)
            else:
                with pytest.raises((ValueError,OSError,sqlite3.Error)): lr.finish_empty_meter(path)
                assert (await db.get_setting("temo_metering_active"))==token
        finally: hold.close()


def test_local_menu_recovers_before_attempting_update():
    text=(Path(__file__).parent/'easy_setup.py').read_text()
    assert '--restore-lan' in text and 'lan_missing' in text
    assert callable(u.restore_lan)
