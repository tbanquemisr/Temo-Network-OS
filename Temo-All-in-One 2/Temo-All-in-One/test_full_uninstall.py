"""The removal checks are pure or use disposable fixtures. No system changes."""
from pathlib import Path
import importlib.util
import pytest

BASE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('remove12',BASE/'local-release/Temo-Uninstall.py')
u=importlib.util.module_from_spec(spec)
spec.loader.exec_module(u)


def test_menu_exposes_local_option():
    text=(BASE/'easy_setup.py').read_text()
    assert '10. Full Uninstall' in text and "'10'" in text and "Temo-Uninstall.py.sig" in text


@pytest.mark.parametrize('answer',['','0','1','YES','UNINSTALL','full uninstall'])
def test_exact_confirmation_required(answer):
    assert not u.confirmed(answer)
    assert u.confirmed("FULL UNINSTALL")


@pytest.mark.parametrize('network,desktop,expected',[
 ({}, {}, []),
 (dict(phase='confirmed',installed=False),{},['revert']),
 (dict(phase='confirmed',installed=False),dict(phase='confirmed'),['revert','desktop']),
 (dict(phase='reverted',installed=False),dict(phase='confirmed'),['desktop']),
 (dict(phase='reverted',installed=True,dashboard_id='abc',original_setup={'phase':'confirmed','installed':False}),{},['restore-setup']),
 (dict(phase='confirmed',installed=True,dashboard_id='abc',original_setup={'phase':'confirmed','installed':False}),dict(phase='confirmed'),['restore-setup','desktop']),
])
def test_restore_route(network,desktop,expected):
    assert u.route(network,desktop)==expected


@pytest.mark.parametrize('network,desktop',[
 ({'phase':'pending'},{}),({'phase':'reverting'},{}),({},dict(phase='pending')),
 (dict(phase='confirmed',installed=True,dashboard_id='abc'),{}),
 (dict(phase='confirmed',installed=True),{}),
 (dict(phase='confirmed',installed=False,dashboard_id='abc'),{}),
])
def test_unsafe_restoration_refused(network,desktop):
    with pytest.raises(u.Unsafe):
        u.route(network,desktop)


def test_no_removal_after_failure():
    for fail in ('backup','restore','check'):
        steps=[]
        def step(name):
            def action():
                steps.append(name)
                if name==fail:
                    raise u.Unsafe(name)
            return action
        with pytest.raises(u.Unsafe):
            u.execute(*(step(k) for k in ['backup','restore','check','delete']))
        assert 'delete' not in steps


def test_volume_guard():
    assert u.contains_mount(Path('/var/lib/temo'),[Path('/var/lib/temo/share')])
    assert u.contains_mount(Path('/opt/temo'),[Path('/opt/temo')])
    assert not u.contains_mount(Path('/opt/temo'),[Path('/opt/temo-other'),Path('/opt')])


def test_recovery_archive(tmp_path):
    root=tmp_path/'data'
    root.mkdir()
    (root/'metadata').write_text("customer")
    dest=tmp_path/'private'
    dest.mkdir(mode=0o700)
    path=u.archive([root],dest)
    u.verify_archive(path)
    with path.open('ab') as f: f.write(b"invalid")
    with pytest.raises(u.Unsafe): u.verify_archive(path)


@pytest.mark.parametrize("phase,inode", [("committed","old_inode"),("rolledback","new_inode")])
def test_cleanup_only_verified_update_slots(tmp_path, monkeypatch, phase, inode):
    import json
    monkeypatch.setattr(u,"APP",tmp_path/"temo")
    monkeypatch.setattr(u,"UPDATER",tmp_path/"history")
    monkeypatch.setattr(u,"check_file",lambda p,directory=False:None)
    u.UPDATER.mkdir()
    tid="e"*32
    stage=tmp_path/(".temo-update-"+tid)
    stage.mkdir()
    release=stage/"release"
    release.mkdir()
    (release/"release.sha256").write_text("a"*64)
    unrelated=tmp_path/".temo-update-unrelated"
    unrelated.mkdir()
    assert not u.slots([])
    row={"id":tid,"phase":phase,"source":"a"*64,"target":"a"*64,inode:[0,0]}
    file=u.UPDATER/(tid+".json")
    file.write_text(json.dumps(row))
    with pytest.raises(u.Unsafe): u.slots([])
    row[inode]=[release.stat().st_dev,release.stat().st_ino]
    file.write_text(json.dumps(row))
    with pytest.raises(u.Unsafe): u.slots([release/"customer-volume"])
    assert u.slots([])==[stage]
