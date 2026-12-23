"""Offline recovery regression for Temo9 after routing already reverted."""
from unittest.mock import Mock
import json
import pytest
import easy_setup
import host_prepare
from test_full_uninstall import u

GATEWAY="temo-gateway.service"
GRACE="95-graceful-accounting.conf"
RECOVERY="90-temo-update-recovery.conf"
GOOD=b"[Service]\nKillMode=mixed\nTimeoutStopSec=120s\n"
OLD=b"[Unit]\nRequires=temo-update-recovery.service\nAfter=temo-update-recovery.service\n"


def test_known_concurrent_overrides_only():
    for duration in (b"90s",b"120s"):
        assert u.owned_dropin(GATEWAY,GRACE,GOOD.replace(b"120s",duration))
    assert u.owned_dropin(GATEWAY,RECOVERY,OLD)
    assert not u.owned_dropin(GATEWAY,GRACE,GOOD+b"Environment=LOCAL=1\n")
    assert not u.owned_dropin(GATEWAY,RECOVERY,OLD+b"[Service]\nUser=me\n")
    assert not u.owned_dropin("temo-dnsmasq.service",GRACE,GOOD)
    assert not u.owned_dropin(GATEWAY,"99-custom.conf",GOOD)


def test_both_overrides_removed_without_directory_leftover(tmp_path,monkeypatch):
    d=tmp_path/(GATEWAY+".d")
    d.mkdir()
    (d/RECOVERY).write_bytes(OLD)
    (d/GRACE).write_bytes(GOOD)
    monkeypatch.setattr(u,"check_file",lambda *a:None)
    u.remove_dropins(GATEWAY,d)
    assert not d.exists()


def test_unknown_override_cancels_before_removing_known_one(tmp_path,monkeypatch):
    d=tmp_path/(GATEWAY+".d")
    d.mkdir()
    (d/GRACE).write_bytes(GOOD)
    (d/"00-local.conf").write_bytes(b"custom")
    monkeypatch.setattr(u,"check_file",lambda *a:None)
    with pytest.raises(u.Unsafe):
        u.remove_dropins(GATEWAY,d)
    assert (d/GRACE).exists() and (d/"00-local.conf").exists()


def test_after_routed_rollback_only_resume_desktop():
    assert u.route(dict(phase="reverted",installed=False),dict(phase="restoring"))==["desktop"]
    for network in ({},{"phase":"confirmed","installed":False},{"phase":"pending"},{"phase":"reverted","installed":True}):
        with pytest.raises(u.Unsafe):
            u.route(network,dict(phase="restoring"))


def test_empty_desktop_file_list_with_nm_profiles_is_valid(tmp_path,monkeypatch):
    monkeypatch.setattr(u,"DESKTOP",tmp_path)
    monkeypatch.setattr(u,"NETPLAN",tmp_path/"netplan")
    monkeypatch.setattr(u,"check_file",lambda *args:None)
    props={"enabled":"enabled","active":True}
    state=dict(files=[],phase="restoring",units={n:props for n in ("NetworkManager.service","systemd-networkd.service","systemd-networkd.socket")})
    (tmp_path/"netplan").mkdir()
    (tmp_path/"netplan"/"89-temo-desktop-bootstrap.yaml").touch()
    with pytest.raises(u.Unsafe):
        u.ensure_restorable(state)
    (tmp_path/"netplan-backup"/"nm-profiles").mkdir(parents=True)
    u.ensure_restorable(state)
    (tmp_path/"netplan"/"98-custom.yaml").touch()
    with pytest.raises(u.Unsafe):
        u.ensure_restorable(state)


def test_real_host_classification(tmp_path,monkeypatch):
    hp=host_prepare
    for key,name in (("APP","opt/temo"),("DATA","var/lib/temo"),("ETC","etc/temo")):
        x=tmp_path/name
        x.mkdir(parents=True)
        monkeypatch.setattr(hp,key,x)
    boot=tmp_path/"89-temo-desktop-bootstrap.yaml"
    boot.touch()
    monkeypatch.setattr(hp,'FOREIGN',(boot,tmp_path/"90-temo.yaml"))
    monkeypatch.setattr(hp,'BOOTSTRAP',boot,raising=False)
    (hp.APP/"release.version").write_text("1.0.0-lab.vpn9-stability")
    j=hp.DATA/"network-transaction/journal.json"
    j.parent.mkdir()
    j.write_text(json.dumps(dict(phase="reverted",installed=False)))
    d=hp.DATA.parent/"temo-desktop-setup/state.json"
    d.parent.mkdir()
    d.write_text(json.dumps(dict(phase="restoring",files=[])))
    (d.parent/"netplan-backup").mkdir()
    assert hp.inspect()["state"]=="repair"
    (tmp_path/"90-temo.yaml").touch()
    assert hp.inspect()["state"]=="blocked"
    (tmp_path/"90-temo.yaml").unlink()
    j.write_text('{"phase":"pending"}')
    assert hp.inspect()["state"]=="blocked"


def test_cancel_repair_does_not_start_install(tmp_path,monkeypatch):
    wizard=Mock()
    monkeypatch.setattr(easy_setup,'get_state',lambda q:dict(state='repair'))
    monkeypatch.setattr(easy_setup,'approve',lambda question:False)
    monkeypatch.setattr(easy_setup,'port_plan',lambda q:pytest.fail("cancelled repair must stop"))
    easy_setup.install_flow(wizard,tmp_path/'installer.sh',tmp_path,tmp_path)
    assert not wizard.mock_calls


def test_repair_option_does_not_invoke_uninstall(tmp_path,monkeypatch):
    wizard=Mock()
    states=iter([dict(state='repair'),dict(state='resume')])
    monkeypatch.setattr(easy_setup,'get_state',lambda q:next(states))
    monkeypatch.setattr(easy_setup,'approve',lambda question:True)
    monkeypatch.setattr(easy_setup,'port_plan',lambda q:None)
    easy_setup.install_flow(wizard,tmp_path/'installer.sh',tmp_path,tmp_path)
    assert wizard.privileged.call_count==1
    assert '--repair' in wizard.privileged.call_args.args
