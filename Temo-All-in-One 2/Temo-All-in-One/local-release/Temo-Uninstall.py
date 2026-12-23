#!/usr/bin/python3
"""Local removal only. Keep recovery archives and shared Ubuntu dependencies."""
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path as P
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile

APP = P('/opt/temo')
DATA = P('/var/lib/temo')
ETC = P('/etc/temo')
DESKTOP = P('/var/lib/temo-desktop-setup')
UPDATER = P('/var/lib/temo-updater')
UNITS = P('/etc/systemd/system')
BACKUPS = P('/var/backups/temo')
JOURNAL = DATA/'network-transaction/journal.json'
GUARD = P('/run/temo-installer.lock')
DESKTOP_HASH = '83242dc9acf52a47cadd229ae1938a8a970ef7c535e1e06ce5844d19acc09828'
NAMES = ('temo-desktop-recovery.timer','temo-network-watchdog.timer',
         'temo-desktop-recovery.service','temo-network-watchdog.service',
         'temo-gateway.service','temo-dnsmasq.service','temo-network-restore-wan.service',
         'temo-routed-guard.service','temo-network-recover.service','temo-update-recovery.service')
ROOTS = (ETC, DATA, DESKTOP, UPDATER, P('/usr/local/lib/temo-desktop-setup'),
         P('/usr/local/lib/temo-updater'), P('/var/log/temo'), P('/run/temo-dnsmasq'),
         P('/run/temo'), P('/opt/temo-vpn-cores'), APP)


class Unsafe(RuntimeError):
    pass


def run(*args, cwd=None, check=True):
    return subprocess.run(list(map(str,args)), cwd=cwd, check=check, text=True, timeout=360)


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def confirmed(answer):
    return answer == "FULL UNINSTALL"


NETPLAN=P('/etc/netplan')
BOOTSTRAP='89-temo-desktop-bootstrap.yaml'
GRACE='95-graceful-accounting.conf'
UPDATE='90-temo-update-recovery.conf'


def owned_dropin(unit,name,data):
    # R4 prepare_graceful_stop used 90s and 120s. No other directives allowed.
    if name==GRACE and unit=='temo-gateway.service':
        return data in (b'[Service]\nKillMode=mixed\nTimeoutStopSec=120s\n',
                        b'[Service]\nKillMode=mixed\nTimeoutStopSec=90s\n')
    if name==UPDATE and unit in ('temo-gateway.service','temo-dnsmasq.service','temo-network-recover.service'):
        return data==b'[Unit]\nRequires=temo-update-recovery.service\nAfter=temo-update-recovery.service\n'
    return False


def checked_dropins(unit,folder):
    check_file(folder,True)
    items=list(folder.iterdir())
    for item in items:
        check_file(item)
        if item.stat().st_size>512 or not owned_dropin(unit,item.name,item.read_bytes()):
            raise Unsafe(f"Custom systemd override requires inspection: {item}")
    return items


def remove_dropins(unit,folder):
    for item in checked_dropins(unit,folder):
        item.unlink()
    folder.rmdir()


def ensure_restorable(state):
    names=state.get('files')
    backup_dir=DESKTOP/'netplan-backup'
    if not isinstance(names,list) or not present(backup_dir):
        raise Unsafe('Missing Desktop network inventory or backup directory.')
    check_file(backup_dir,True)
    check_file(NETPLAN,True)
    for name in names:
        if not isinstance(name,str) or P(name).name!=name or not name.endswith('.yaml') or name==BOOTSTRAP:
            raise Unsafe('Invalid Desktop backup inventory.')
        check_file(backup_dir/name)
    if {p.name for p in backup_dir.glob('*.yaml')}!=set(names):
        raise Unsafe('Desktop backup inventory changed. No network changes.')
    units=state.get('units') or {}
    for key in ('NetworkManager.service','systemd-networkd.service','systemd-networkd.socket'):
        unit=units.get(key) or {}
        if (unit.get('enabled') not in ('enabled','disabled','alias','static','indirect','generated','not-found')
                or type(unit.get('active')) is not bool):
            raise Unsafe(f'Missing Desktop recovery state for {key}.')
    if not units['NetworkManager.service']['active']:
        raise Unsafe('Desktop snapshot does not identify an active NetworkManager.')
    # A NetworkManager-only desktop may have had no files under /etc/netplan.
    # The signed Desktop helper preserves the original connections in place.
    if present(backup_dir/'nm-profiles'):
        check_file(backup_dir/'nm-profiles',True)
    if state.get('phase')=='restoring':
        for path in NETPLAN.glob('*.yaml'):
            check_file(path)
            if path.name==BOOTSTRAP:
                continue
            if path.name not in names or digest(path)!=digest(backup_dir/path.name):
                raise Unsafe(f'Unexpected or modified Netplan file {path}. No files overwritten.')
        if not names and not present(backup_dir/'nm-profiles'):
            raise Unsafe('No original YAML inventory or saved NetworkManager profiles.')
        # The network rollback already finished. A second revert would fail.
        if present(ETC/'routed.json'):
            raise Unsafe('Routed manifest remains after rollback. Inspect state before restoring.')


def recovery_plan():
    network=record(JOURNAL)
    desktop=record(DESKTOP/'state.json')
    actions=route(network,desktop)
    if present(ETC/'routed.json') and not any(a in actions for a in ('revert','restore-setup')):
        raise Unsafe('Missing original network journal. Application kept.')
    if 'desktop' in actions:
        ensure_restorable(desktop)
    elif present(NETPLAN/BOOTSTRAP):
        raise Unsafe('Missing Desktop state for temporary Netplan file. No changes.')
    return actions


def updater_module():
    import importlib.util
    spec=importlib.util.spec_from_file_location('signed_temo_update',P(__file__).with_name('Temo-Update.py'))
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def require_offline(actions,up):
    if (actions not in ([],['desktop']) or present(ETC/'routed.json')
            or present(NETPLAN/'90-temo.yaml') or present(UPDATER/'pending.json')
            or any(active(unit) for unit in ('temo-gateway.service','temo-dnsmasq.service'))
            or up.guard_present()):
        raise Unsafe('Recovery requires an inactive gateway after the routed network rollback.')
    if present(DATA/'quota.db'):
        check_file(DATA/'quota.db')
        up.check_db(True)


def install_offline(up,source):
    """A verified inactive predecessor can retain its DB, systemd units and venv."""
    import uuid
    import zipfile
    local=P(__file__).resolve().parent
    if source==up.LOCAL_TARGET:
        run('bash',local/'installer.sh','--plan')
        return
    manifests=local/'manifests'/source
    if not manifests.is_dir():
        raise Unsafe('This installation has no signed transition to the selected release.')
    up.secure_dir(UPDATER)
    tid=uuid.uuid4().hex
    slot=APP.parent/('.temo-update-'+tid)
    slot.mkdir(mode=0o700)
    candidate=slot/'release'
    candidate.mkdir(mode=0o755)
    exchanged=False
    try:
        with tempfile.TemporaryDirectory(dir=slot) as work:
            package=P(work)/'signed.zip'
            with zipfile.ZipFile(package,'x',compression=zipfile.ZIP_STORED) as z:
                for item in ('manifest.json','manifest.sig'):
                    z.write(manifests/item,item)
                z.write(local/'payload.tar.gz','payload.tar.gz')
            up.stage_package(package,candidate,source)
            up.same_runtime(candidate)
            (candidate/'release.sha256').chmod(0o644)
            db=DATA/'quota.db'
            if present(db):
                schema=up.check_db(True)
                before=up.customer_fingerprint()
                snapshot=P(work)/'db-check'
                (snapshot/'data').mkdir(parents=True)
                with contextlib.closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as src:
                    with contextlib.closing(sqlite3.connect(snapshot/'data/quota.db')) as dest:
                        src.backup(dest)
                        dest.execute('PRAGMA journal_mode=DELETE')
                up.validate_candidate(candidate,snapshot,schema)
        if up.installed_identity(candidate)!=up.LOCAL_TARGET or up.installed_identity()!=source:
            raise Unsafe('Release changed during preparation.')
        up.flush_tree(candidate)
        require_offline(recovery_plan(),up)
        if present(ETC/'routed.json') or present(NETPLAN/BOOTSTRAP):
            raise Unsafe('Desktop restoration is incomplete.')
        row=dict(id=tid,phase='committed',old_inode=up.ident(APP),new_inode=up.ident(candidate),
                 source=source,target=up.LOCAL_TARGET)
        try:
            up.exchange(APP,candidate)
            exchanged=True
            if up.installed_identity()!=up.LOCAL_TARGET:
                raise Unsafe('The application exchange failed its integrity check.')
            run('bash',local/'installer.sh','--plan')
            if present(db) and (up.check_db(True)!=schema or up.customer_fingerprint()!=before):
                raise Unsafe('Customer state changed unexpectedly.')
            # Publish the same verified slot to the removal and rollback
            # tools only after both the live tree and customer data pass.
            encoded=json.dumps(row,sort_keys=True).encode()
            up.atomic(UPDATER/(tid+'.json'),encoded)
            up.atomic(up.last_record(),encoded)
        except BaseException:
            if up.ident(APP)==row['new_inode'] and up.ident(candidate)==row['old_inode']:
                exchanged=True
                up.exchange(APP,candidate)
                exchanged=False
            raise
    finally:
        # Never erase the previous release if rollback is interrupted.
        if not exchanged and 'row' not in locals():
            shutil.rmtree(slot)
        elif not exchanged and up.ident(candidate)==row['new_inode'] and up.ident(APP)==row['old_inode']:
            shutil.rmtree(slot)


def recover(actions,desktop):
    up=updater_module()
    source=up.installed_identity()
    try:
        require_offline(actions,up)
        backup(repair=True)
        if actions:
            print('Resuming the saved Desktop network restore. Customer database retained.',flush=True)
            restore(actions,desktop)
        check_restored()
        if actions and not active('NetworkManager.service'):
            raise Unsafe('Desktop recovery did not reactivate NetworkManager. Data retained.')
        require_offline(recovery_plan(),up)
        install_offline(up,source)
        print('Recovery complete. Accounts and usage retained. Continue with network setup.')
    except up.Error as exc:
        raise Unsafe(str(exc)) from exc


def route(network, desktop):
    phase = network.get("phase","idle")
    dphase = desktop.get("phase","idle")
    if dphase=="restoring":
        if phase=="reverted" and network.get("installed") is False:
            return ["desktop"]
        raise Unsafe("Desktop restore can resume only after the routed rollback is complete.")
    if phase not in ("idle","confirmed","reverted") or dphase not in ("idle","confirmed","restored"):
        raise Unsafe("Finish or recover pending network operations first.")
    actions = []
    if phase=="confirmed" or (phase=="reverted" and network.get("installed")):
        if network.get("installed") is True:
            setup = network.get("original_setup") or {}
            if not network.get("dashboard_id") or setup.get("phase")!="confirmed" or setup.get("installed") is not False:
                raise Unsafe("Missing original network setup. No automatic deletion.")
            actions.append("restore-setup")
        elif network.get("installed") is False and not network.get("dashboard_id"):
            actions.append("revert")
        else:
            raise Unsafe("Unrecognized setup history.")
    if dphase=="confirmed":
        actions.append("desktop")
    return actions


def record(path):
    if not present(path):
        return {}
    check_file(path)
    data=json.loads(path.read_text())
    if not isinstance(data,dict) or not data.get("phase"):
        raise Unsafe(f"Invalid state in {path}")
    return data


def present(path):
    return path.exists() or path.is_symlink()


def check_file(path, directory=False):
    st=path.lstat()
    valid=stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)
    if not valid or st.st_uid!=0 or st.st_mode & 0o022 or path.resolve()!=path:
        raise Unsafe(f"Unexpected owner, link or permissions at {path}")


def contains_mount(root, mounts):
    return any(path==root or root in path.parents for path in mounts)


def slots(mounts):
    """Only release slots whose inode and identity match a completed journal."""
    paths=[]
    for item in UPDATER.glob('*.json'):
        if not re.fullmatch(r"[0-9a-f]{32}", item.stem):
            continue
        stage=APP.parent/(".temo-update-"+item.stem)
        if not present(stage):
            continue
        check_file(item)
        row=json.loads(item.read_text())
        if row.get('id')!=item.stem or row.get('phase') not in ('committed','rolledback'):
            raise Unsafe(f"Unresolved update slot {stage}")
        release=stage/'release'
        check_file(stage,True)
        check_file(release,True)
        check_file(release/'release.sha256')
        if contains_mount(stage,mounts):
            raise Unsafe(f"Mounted update directory {stage}")
        inode,key=('old_inode','source') if row['phase']=='committed' else ('new_inode','target')
        st=release.stat()
        if ([st.st_dev,st.st_ino]!=row.get(inode) or not re.fullmatch('[0-9a-f]{64}',row.get(key,''))
                or (release/'release.sha256').read_text().strip()!=row[key]):
            raise Unsafe(f"Unverified update slot {stage}")
        for extra in stage.iterdir():
            if extra!=release:
                if extra.name not in ('incoming.zip','payload.tar.gz'):
                    raise Unsafe(f"Unknown update artifact {extra}")
                check_file(extra)
        paths.append(stage)
    return paths


def safe_paths():
    mounts=[P(re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),line.split()[4]))
            for line in P('/proc/self/mountinfo').read_text().splitlines()]
    for root in ROOTS:
        if present(root):
            check_file(root,True)
            if contains_mount(root,mounts):
                raise Unsafe(f"Unmount the volume under {root} first.")
    if present(UPDATER/'pending.json'):
        raise Unsafe("A pending update requires recovery first.")
    for name in NAMES:
        path=UNITS/name
        if present(path):
            check_file(path)
            signed=APP/'systemd'/name
            if signed.is_file():
                if digest(path)!=digest(signed):
                    raise Unsafe(f"Modified unit {name}. Inspect before removal.")
            elif not any(str(d) in path.read_text() for d in
                         (P('/usr/local/lib/temo-desktop-setup'),P('/usr/local/lib/temo-updater'))) and name!='temo-desktop-recovery.timer':
                raise Unsafe(f"Unknown unit file {name}.")
            elif name=='temo-desktop-recovery.timer' and 'Unit=temo-desktop-recovery.service' not in path.read_text():
                raise Unsafe(f"Unexpected recovery timer {name}.")
        drop=UNITS/(name+'.d')
        if present(drop):
            checked_dropins(name,drop)
    for path in UNITS.glob("temo-*"):
        if path.name not in NAMES and path.name.removesuffix(".d") not in NAMES:
            raise Unsafe(f"Unrecognized Temo unit {path}")
    for folder in UNITS.glob("*.wants"):
        for name in NAMES:
            link=folder/name
            if present(link) and (not link.is_symlink() or link.resolve()!=UNITS/name):
                raise Unsafe(f"Foreign service link {link}")
    return slots(mounts)


def verify_archive(path):
    if P(str(path)+'.sha256').read_text().strip()!=f"{digest(path)}  {path.name}":
        raise Unsafe("Recovery archive checksum failed.")
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(path,'r:gz') as tar:
        for item in tar:
            if not item.isfile():
                continue
            with tar.extractfile(item) as src:
                if item.name in ('var/lib/temo/quota.db','var/lib/temo/quota.db-wal','var/lib/temo/quota.db-shm'):
                    with (P(tmp)/P(item.name).name).open('xb') as dest:
                        shutil.copyfileobj(src,dest)
                else:
                    while src.read(1024*1024):
                        pass
        db=P(tmp)/'quota.db'
        if db.exists():
            with contextlib.closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as conn:
                if conn.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
                    raise Unsafe("Recovery database failed validation.")
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'users','devices','settings','usage_daily','bundle_config'} <= tables:
                    raise Unsafe("Database lacks required Temo account or usage tables. Keep the original files.")
                if conn.execute("SELECT 1 FROM settings WHERE key='temo_metering_active'").fetchone():
                    raise Unsafe("Metering did not close cleanly.")


def archive(paths, destination, repair=False):
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    label='recovery' if repair else 'uninstall'
    final=destination/f'temo-{label}-{stamp}.tar.gz'
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        name=P(tmp)/final.name
        with tarfile.open(name,'x:gz',compresslevel=3,dereference=False) as tar:
            for p in paths:
                if p.exists():
                    tar.add(p,arcname=str(p).lstrip('/'))
        name.chmod(0o600)
        checksum=P(str(name)+'.sha256')
        checksum.write_text(f"{digest(name)}  {name.name}\n")
        verify_archive(name)
        for path in (name,checksum):
            with path.open('rb') as handle:
                os.fsync(handle.fileno())
            os.link(path,destination/path.name)
        fd=os.open(destination,os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)
    verify_archive(final)
    return final


def active(name):
    p=subprocess.run(['systemctl','is-active',name],capture_output=True,text=True,timeout=20)
    if p.stdout.strip() not in ('active','activating','reloading','deactivating','inactive','failed','unknown'):
        raise Unsafe(f"Cannot check {name}")
    return p.stdout.strip() not in ('inactive','failed','unknown')


def run_lan_helper(task):
    """Load the repair code from the same verified release payload as the installer."""
    import io
    up=updater_module()
    blob=P(__file__).with_name('payload.tar.gz').read_bytes()
    if hashlib.sha256(blob).hexdigest()!=up.LOCAL_TARGET:
        raise Unsafe('Recovery payload hash mismatch.')
    with tarfile.open(fileobj=io.BytesIO(blob),mode='r:gz') as tf:
        src=tf.extractfile('app/temo/lan_recovery.py').read().decode()
    src+='\nimport sys\nsys.path.insert(0,"/opt/temo/app")\n'
    if task=='lan':
        src+='nic,cidr,carrier=restore()\nprint("Confirmed LAN address ready:",nic,cidr,"carrier",carrier)\nif not carrier: print("No link. Connect the LAN cable and switch before testing client access or DHCP.")\n'
    elif task=='meter':
        src+='finish_empty_meter(Path("/var/lib/temo/quota.db"))\n'
    else:
        raise Unsafe('Unknown recovery action.')
    result=subprocess.run([APP/'venv/bin/python','-IB','-'],input=src,text=True,timeout=60)
    if result.returncode:
        raise Unsafe('Recovery preconditions failed. Check the diagnostic above. Customer data retained.')


def database_evidence():
    """A private, consistent SQLite snapshot including committed WAL pages."""
    import time
    path=DATA/'quota.db'
    check_file(path)
    BACKUPS.mkdir(mode=0o700,exist_ok=True)
    check_file(BACKUPS,True)
    if BACKUPS.stat().st_mode & 0o077:
        raise Unsafe("Recovery directory must be private (0700).")
    fd,name=tempfile.mkstemp(prefix='temo-before-recovery-',suffix='.db',dir=BACKUPS)
    os.close(fd)
    dest=P(name)
    deadline=time.monotonic()+90
    def progress(*args):
        if time.monotonic()>deadline:
            raise Unsafe("Database snapshot timeout.")
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=10)) as src, \
            contextlib.closing(sqlite3.connect(dest)) as dst:
        src.backup(dst,pages=512,progress=progress)
        dst.execute('PRAGMA journal_mode=DELETE').fetchone()
        if dst.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
            raise Unsafe('Pre-recovery database integrity failure.')
        dst.execute('SELECT key,value FROM settings LIMIT 1')
    with dest.open('rb') as f:
        os.fsync(f.fileno())
    with P(name+'.sha256').open('x') as f:
        f.write(digest(dest)+'  '+dest.name+'\n')
        f.flush()
        os.fsync(f.fileno())
    print('Private database snapshot (may include active metering, for diagnosis only):',dest,flush=True)


def restore_lan():
    import ipaddress
    import socket
    import time
    up=updater_module()
    if present(UPDATER/'pending.json') or up.guard_present():
        raise Unsafe('Finish the pending update before LAN recovery.')
    if not up.active('systemd-networkd.service') or active('NetworkManager.service'):
        raise Unsafe('This repair requires an active networkd-managed LAN.')
    for path in (JOURNAL,NETPLAN/'90-temo.yaml',ETC/'routed.json'):
        check_file(path)
    if present(DESKTOP/'state.json'):
        check_file(DESKTOP/'state.json')
        if json.loads((DESKTOP/'state.json').read_text()).get("phase") not in ("confirmed","restored","idle"):
            raise Unsafe('Complete the pending Desktop recovery first.')
    host=str(ipaddress.IPv4Interface(json.loads((ETC/'routed.json').read_text())['lan_address']).ip)
    port=up.web_profile()[0]
    database_evidence()
    run_lan_helper('lan')
    run('systemctl','reset-failed',up.GW,check=False)
    run('systemctl','start',up.GW)
    deadline=time.monotonic()+45
    checks=0
    while time.monotonic()<deadline:
        if up.active(up.GW):
            try:
                with socket.create_connection((host,port),timeout=1):
                    checks+=1
                if checks>=3:
                    print('Gateway service active and management port responding.',flush=True)
                    return
            except OSError:
                checks=0
        else:
            checks=0
        time.sleep(1)
    raise Unsafe('Could not confirm a stable dashboard. Check the gateway journal and LAN. Upgrade stopped.')


def backup(repair=False):
    if not present(DATA/'quota.db') and (present(DATA/'quota.db-wal') or present(DATA/'quota.db-shm')
            or present(ETC/'routed.json') or (repair and (present(JOURNAL) or present(DESKTOP/'state.json')))):
        raise Unsafe("Expected account database missing. Inspect backups before continuing.")
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    check_file(BACKUPS,True)
    if BACKUPS.stat().st_mode & 0o077:
        raise Unsafe("Recovery directory must be private (0700).")
    stopped=[]
    try:
        for unit in ('temo-gateway.service','temo-dnsmasq.service'):
            if active(unit):
                run('systemctl','stop',unit)
                stopped.append(unit)
                if active(unit): raise Unsafe(f"Cannot stop {unit}")
        if present(DATA/'quota.db'):
            path=DATA/'quota.db'
            check_file(path)
            with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
                marker=db.execute("SELECT value FROM settings WHERE key='temo_metering_active'").fetchone()
            if marker:
                state=subprocess.check_output(['systemctl','show','temo-gateway.service','-p','ActiveState','--value'],text=True,timeout=10).strip()
                if state not in ('inactive','failed'):
                    raise Unsafe('Gateway must be fully stopped before checking the accounting owner.')
                database_evidence()
                run_lan_helper('meter')
        paths=[ETC,DATA,DESKTOP,P('/etc/netplan'),P('/etc/systemd/network'),
               APP/'release.sha256',APP/'release.version',APP/'SHA256SUMS',
               APP/'update-manifest.json',APP/'update-manifest.sig']
        paths.extend(UNITS/name for name in NAMES)
        paths.extend(UNITS/(name+'.d') for name in NAMES)
        path=archive(paths,BACKUPS,repair=repair)
        print("Verified private recovery archive (contains credentials):",path,flush=True)
    except BaseException:
        for unit in reversed(stopped):
            run('systemctl','start',unit,check=False)
        raise


def restore(actions, desktop):
    for action in actions:
        if action=="desktop":
            run('/usr/bin/python3','-I',desktop,'restore')
        else:
            run(APP/'venv/bin/python','-B','-m','temo.network_transaction',action,cwd=APP/'app')


def check_restored():
    safe_paths()
    desktop=record(DESKTOP/'state.json')
    if route(record(JOURNAL),desktop):
        raise Unsafe("Network restore incomplete. Application kept.")
    if (desktop.get('phase')=='restored' and
            desktop.get('units',{}).get('NetworkManager.service',{}).get('active') is True
            and not active('NetworkManager.service')):
        raise Unsafe("NetworkManager did not return after Desktop restore. Application and data retained.")
    for path in (ETC/'routed.json',P('/etc/netplan/90-temo.yaml'),P('/etc/netplan/89-temo-desktop-bootstrap.yaml')):
        if present(path):
            raise Unsafe(f"Network file still active: {path}. Application kept.")
    run('netplan','generate')


def remove():
    for name in NAMES:
        if active(name):
            run('systemctl','stop',name)
    if any(active(name) for name in NAMES):
        raise Unsafe("Service still running. Application kept.")
    stages=safe_paths()
    for name in NAMES:
        for folder in UNITS.glob('*.wants'):
            link=folder/name
            if link.is_symlink() and link.resolve()==UNITS/name:
                link.unlink()
        drop=UNITS/(name+'.d')
        if drop.exists():
            remove_dropins(name,drop)
        (UNITS/name).unlink(missing_ok=True)
    run('systemctl','daemon-reload')
    for path in (*stages,*ROOTS):
        if path.exists():
            shutil.rmtree(path)
    print("Full uninstall completed. Recovery archives remain in",BACKUPS)


def execute(save, restore_network, check, delete):
    save()
    restore_network()
    check()
    delete()


def main():
    repair=sys.argv[2:]==['--repair']
    lan=sys.argv[2:]==['--restore-lan']
    if os.geteuid()!=0 or (len(sys.argv)!=2 and not (repair or lan)) or not sys.stdin.isatty() or os.environ.get('SSH_CONNECTION'):
        raise Unsafe("Use the local setup console for recovery or removal.")
    os.umask(0o077)
    desktop=P(sys.argv[1])
    if digest(desktop)!=DESKTOP_HASH:
        raise Unsafe("Unexpected Desktop recovery helper.")
    with os.fdopen(os.open(GUARD,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600),'r+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if not present(APP):
            raise Unsafe("No verified Temo installation found.")
        safe_paths()
        run('/usr/bin/python3','-I',P(__file__).with_name('Temo-Update.py'),'verify-installed')
        if lan:
            restore_lan()
            return
        actions=recovery_plan()
        if repair:
            recover(actions,desktop)
            return
        print("Full Uninstall stops internet and DHCP, restores the saved Ubuntu network,")
        print("and removes Temo services, app, VPN core, settings, accounts, usage and logs.")
        print("A verified private recovery archive stays in /var/backups/temo.")
        print("Shared Ubuntu packages and external backups are kept. Use the local console.")
        if not confirmed(input("Type FULL UNINSTALL to remove Temo, or press Enter to cancel: ")):
            print("Cancelled. Nothing was removed.")
            return
        execute(backup,lambda:restore(actions,desktop),check_restored,remove)


if __name__=='__main__':
    try: main()
    except (OSError,ValueError,KeyError,Unsafe,sqlite3.Error,tarfile.TarError,subprocess.SubprocessError,EOFError) as exc:
        sys.exit(f"Setup stopped safely: {exc} Check service status and keep existing recovery archives.")
