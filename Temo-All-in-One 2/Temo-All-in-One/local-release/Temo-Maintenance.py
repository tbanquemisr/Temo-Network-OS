#!/usr/bin/env python3
# Added by Temo project; Apache-2.0. Maintenance for rc-deploy.3 only.
import argparse, contextlib, datetime, fcntl, hashlib, json, os, pathlib, sqlite3, stat, subprocess, sys, tarfile, tempfile
P=pathlib.Path
EXPECTED='a26daffcae1348cdf9f25c1b0e64a41c671fa64d5d9c4d0df31c582dfd9437c0'
LOCAL_TARGET='9bf8a777792d1b31ab9ec20ace0e023d21c4b37a0aff70f8958bf7919ff9c878'
PREVIOUS_RELEASES=('31f4a7ae9244df78319e528b576fa21d56223564f77a5545631e3439694ad2a8', '0d60164ec67fde0daefad2619542e738cdb3663601da84ea22b5f898159e2d14', '6367137dac7b5a422c5d329a20a4a97f1e7ea38c0584a1d9fddfd608951fe46b', '3d027366dd9e6b61ea62c294728c6756758421bbb317d3c73f64aad6e5011d94', 'dfc3be30a69da045679137ef63464e61ad2739df0825fde073a60769da2bb0d3', 'c5256c8d09d6d20c1d08d2b683b08c6211822eea96a0ae9d35bb5307d7efa6ca', 'fdb26f73a5123dd23d6e87a75aa9f6c2e8bd71d246cba759de051fb2b1037d95', 'f6d1029225a9df50009ab4ea760663e67d60cbf952a8a94b9c06f52e457f6726', '6d6d326dec9f512d5e5b8d66fc692f7e3cb5abb8bab4b261c2a2835112d8439c', 'de18b9407b15647ea860d42f8e9313ef0d072d2f8aca6bd10efcdc3fbf29d8a2', '4d2a05a35fe8d107cab85027abb5bb8226ecbafae9ba4dea412c3c676e8b49c5', '835f0cdd6f93697b291eb916392890c4bd5c3ed2b152c73bc658dafc8492c1f2', '029d0804133b79807aeaa539a27c91ee5f95f1388dfe101f8a2628d42ec49bb1', 'cbe38c151fc9ff31286c9e24f80aee87c08dcce3c0ca539c7f6da8710b4c7981', 'bffa22efac1d99fbaf39dd04253a53d53156760bd73b5db3b7461d74056061ae', 'd245e5a78cb5491ebe4d1fa3e0016206f562b3c13bd9b8dfb388eb094a3a1189', '5c01475853f03d26d27c4216d37a3ad24a419e469939f3e2aeea99eb5a107b6c', 'c0e92509f08382fd7785e2040e46a725ffd4a68c8fbe206604c71b4d48520d1a', 'b403e51d7e447bd9bdce476fe0f0dc7f3cecb07a07895c25cb425a0d0401423d', 'e87ae63e8eb93703dd0ef060f27a73b454a4deaa7a44665b8c2fcb17482d74d8', 'c61640e8961c5540b1331d22245697c78660e3239473703a652aa63e579a4edc', 'd0577e50bb5a6b48b5cceff175dcdcdc08769dab4b1e625d7a2d21b27f2455c6', 'f2a4b565e1f7e175c25c17973a2e01281c7355ebc3e486153aed0d79058df3bf', '38703bd10ecf995fa0a0eab3138ca13194c65dae9f3bd49971e4827ad5d5c0b9', 'd41f279de901f74b36859e00f744028737798c4a39ddae7fe84f929ff533e31d', 'a7dc3ca8a2cb7d8eab783056e5a63bb40b19139bb9ac83ae212a25f1f9b0ffe8', 'a2b2ed059b6572bd0a510e2b4ed9b0fa748a32299abf5d35eb24202dab6d0c3f', '293f23448958731bb19ba4d8cc1cfc011ebe146fda5a703ed21072a8498670ec', '4412996878214a9947df1c90802613c3a17617d1ee905c61d0b374d51bd3ab20', '468cfd4730776b1fc03792e0bc3fe038798742b701af6de140898a8169f6a1d5', 'bd240e91548b4184c8618f89457b9ae06b7527b0ba46a4cd934f001b554ceaae')
REC='temo-network-recover.service'; TIMER='temo-network-watchdog.timer'; GW='temo-gateway.service'; DNS='temo-dnsmasq.service'
UNITS=(REC,TIMER,GW,DNS,'temo-network-restore-wan.service','temo-routed-guard.service','temo-network-watchdog.service','systemd-networkd.service')
STATE=P('/var/lib/temo/network-transaction/journal.json'); DESKTOP=P('/var/lib/temo-desktop-setup/state.json'); DB=P('/var/lib/temo/quota.db'); OUT=P('/var/backups/temo')
class Error(RuntimeError): pass

def run(*args, check=True):
    p=subprocess.run(args,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120)
    if check and p.returncode: raise Error(f'{args[0]} {args[1]} failed: {p.stderr.strip()}')
    return p.stdout.strip()

def phase(path):
    return json.loads(path.read_text()).get('phase','unknown') if path.exists() else 'absent'

def active(unit): return run('systemctl','is-active',unit,check=False)=='active'
def enabled(unit): return run('systemctl','is-enabled',unit,check=False)

def require_services(extra=(), require_enabled=True):
    import importlib.util
    spec = importlib.util.spec_from_file_location('temo_update', P(__file__).resolve().with_name('Temo-Update.py'))
    updater = importlib.util.module_from_spec(spec); spec.loader.exec_module(updater)
    updater.require_services(extra, require_enabled)

def check_release():
    if P('/var/lib/temo-updater/pending.json').exists(): raise Error('Pending update; recover it before maintenance.')
    helper=P(__file__).resolve().with_name('Temo-Update.py')
    if helper.is_file():
        run('/usr/bin/python3','-I',str(helper),'verify-installed')
    elif P('/opt/temo/release.sha256').read_text().strip()!=EXPECTED:
        raise Error('Unsupported installed release; no changes made.')

def confirmed():
    check_release()
    network = json.loads(STATE.read_text()) if STATE.exists() else {}
    restored = network.get('phase') == 'reverted' and network.get('installed') is True
    if (network.get('phase') != 'confirmed' and not restored) or phase(DESKTOP) not in ('confirmed','absent'):
        raise Error('Network setup is not confirmed. Finish the original setup before maintenance.')

def secure_dir(p):
    p.mkdir(mode=0o700, exist_ok=True)
    s=p.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or stat.S_IMODE(s.st_mode)!=0o700:
        raise Error(f'Unsafe directory: {p}. Expected root:root mode 0700.')

def lockfile(stack,p):
    f=stack.enter_context(os.fdopen(os.open(p,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600),'r+b'))
    s=os.fstat(f.fileno())
    if not stat.S_ISREG(s.st_mode) or s.st_uid!=0: raise Error('Unsafe lock file')
    try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: raise Error('Another installation or network operation is running.')

@contextlib.contextmanager
def locked():
    with contextlib.ExitStack() as stack:
        lockfile(stack,'/run/temo-installer.lock')
        secure_dir(STATE.parent)
        lockfile(stack,STATE.parent/'lock')
        if DESKTOP.exists():
            secure_dir(DESKTOP.parent)
            lockfile(stack,DESKTOP.parent/'lock')
        confirmed()
        yield

def status():
    check_release()
    print('Network transaction:',phase(STATE),'| Desktop:',phase(DESKTOP))
    for u in UNITS: print(f'{u:39} {run("systemctl","is-active",u,check=False):12} {enabled(u)}')
    print(run('ip','-br','addr')); print(run('ip','-4','route'))
    print('Autostart:', 'READY' if enabled(REC)=='enabled' and enabled(TIMER)=='enabled' and enabled('systemd-networkd.service')=='enabled' else 'CHECK REQUIRED')

def boot_enable():
    with locked():
        require_services(('systemd-networkd.service',), require_enabled=False)
        # Only the units with [Install] directives. The recovery unit pulls in the gateway and WAN restore.
        run('systemctl','enable',REC,TIMER,'systemd-networkd.service')
        if any(enabled(u)!='enabled' for u in (REC,TIMER,'systemd-networkd.service')):
            raise Error('Autostart verification failed; inspect systemctl output.')
    print('Autostart enabled/verified. No service restart or network change. Reboot test still required.')

def db_check(path):
    if not path.is_file(): raise Error('Database missing')
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise Error('SQLite quick_check failed')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'users','devices','settings','usage_daily','bundle_config'} <= tables:
            raise Error("Database lacks required Temo account or usage tables. Keep the original files.")
        if db.execute("SELECT 1 FROM settings WHERE key='temo_metering_active'").fetchone():
            raise Error('Accounting shutdown was not clean. Do not use this snapshot for an upgrade.')

def hashfile(p):
    # hashlib.file_digest needs Python 3.11; the lab console runs 3.10.
    h=hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda: f.read(1<<20), b''): h.update(block)
    return h.hexdigest()

def fsync(p):
    fd=os.open(p,os.O_RDONLY); os.fsync(fd); os.close(fd)

def backup():
    secure_dir(OUT)
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    with tempfile.TemporaryDirectory(prefix='.snapshot-',dir=OUT) as temp:
        temp=P(temp); raw=temp/'snapshot.tar'
        with locked():
            require_services()
            print('Stopping gateway and DHCP briefly for a consistent snapshot...',flush=True)
            try:
                run('systemctl','stop',GW)
                if active(GW): raise Error('Gateway did not stop')
                db_check(DB)
                run('systemctl','stop',DNS)
                if active(DNS): raise Error('DHCP did not stop')
                paths=['etc/temo','var/lib/temo','etc/netplan','etc/systemd/network','var/lib/temo-desktop-setup','usr/local/lib/temo-desktop-setup','opt/temo/release.sha256','opt/temo/SHA256SUMS','opt/temo/release.version','opt/temo/update-manifest.json','opt/temo/update-manifest.sig']
                paths += [str(p.relative_to('/')) for p in P('/etc/systemd/system').glob('temo-*') if (p.is_file() or p.is_dir() and p.name.endswith('.d')) and not p.is_symlink()]
                paths=[p for p in paths if P('/'+p).exists()]
                # Do not include the installed venv/app; keep the original signed installer separately.
                run('tar','--numeric-owner','-cf',str(raw),'-C','/',*paths)
            finally:
                # Always restart the original services, even when integrity checking or tar fails.
                run('systemctl','start',DNS,GW)
                if not active(GW) or not active(DNS): raise Error('Service restart failed. Inspect systemctl before proceeding.')
        print('Services restarted. Compressing and verifying snapshot...',flush=True)
        import gzip, shutil
        zipped=temp/'backup.tar.gz'
        with raw.open('rb') as src,gzip.open(zipped,'wb',compresslevel=3) as dst: shutil.copyfileobj(src,dst)
        with tarfile.open(zipped,'r:gz') as t:
            names=t.getnames()
            if 'var/lib/temo/quota.db' not in names or 'etc/temo/routed.json' not in names: raise Error('Snapshot missing required files')
            for member in t:
                if member.isfile():
                    with t.extractfile(member) as f:
                        while f.read(1024*1024): pass
        fsync(zipped)
        # Validate the actual archived database and metadata before publication.
        P(str(zipped)+'.sha256').write_text(f"{hashfile(zipped)}  {zipped.name}\n")
        verify_backup(zipped)
        final=OUT/f'temo-{stamp}.tar.gz'
        digest=hashfile(zipped)
        # Publish without overwriting an existing snapshot.
        os.link(zipped,final)
        checksum=OUT/(final.name+'.sha256')
        with checksum.open('x') as f: f.write(f'{digest}  {final.name}\n'); f.flush(); os.fsync(f.fileno())
        fsync(OUT)
        print('Backup:',final,'\nSHA256:',digest,'\nPrivate backup includes credentials. Keep encrypted off-device copy. No automatic restore was performed.')

def verify_backup(path, destination=None):
    # Extract only known records to a private scratch directory. A recovery
    # writes a new file and leaves reconciliation and activation to the operator.
    path=P(path)
    if not path.is_file() or path.is_symlink(): raise Error('Expected a regular backup file')
    expected=P(str(path)+'.sha256').read_text().split()
    if len(expected)!=2 or expected[1]!=path.name or expected[0]!=hashfile(path): raise Error('Backup checksum mismatch')
    import shutil
    with tempfile.TemporaryDirectory(prefix='temo-verify-') as d, tarfile.open(path,'r:gz') as t:
        dest=P(d); required={'var/lib/temo/quota.db','etc/temo/routed.json','etc/temo/config.yaml','opt/temo/release.sha256'}
        # A Temo9 Desktop rollback can legitimately leave no routed configuration.
        partial = path.name.startswith(('temo-recovery-', 'temo-uninstall-')) and 'etc/temo/routed.json' not in t.getnames()
        if partial:
            required={'var/lib/temo/quota.db','opt/temo/release.sha256','opt/temo/SHA256SUMS'}
        seen=set()
        for member in t:
            if member.name in required or member.name in ('var/lib/temo/quota.db-wal','var/lib/temo/quota.db-shm','opt/temo/update-manifest.json','opt/temo/update-manifest.sig'):
                if not member.isfile() or member.name in seen: raise Error('Invalid/duplicate snapshot member')
                seen.add(member.name)
                with t.extractfile(member) as src,(dest/P(member.name).name).open('xb') as out: shutil.copyfileobj(src,out)
        if not required.issubset(seen): raise Error('Snapshot missing required files')
        if (dest/'release.sha256').read_text().strip() not in (EXPECTED,LOCAL_TARGET,*PREVIOUS_RELEASES):
            import importlib.util
            spec=importlib.util.spec_from_file_location('temo_update',P(__file__).resolve().with_name('Temo-Update.py')); updater=importlib.util.module_from_spec(spec); spec.loader.exec_module(updater)
            raw=(dest/'update-manifest.json').read_bytes(); updater.signature(raw,(dest/'update-manifest.sig').read_bytes())
            if updater.parse_manifest(raw)['target_sha256']!=(dest/'release.sha256').read_text().strip(): raise Error('Unexpected source release')
        db_check(dest/'quota.db')
        if not partial: json.loads((dest/'routed.json').read_text())
        if destination is not None:
            restore_database(dest/'quota.db', destination)
    print('Backup and SQLite integrity verified.')
    if destination is not None:
        print(f'Recovered database: {destination}. Compare this copy against current usage before activating it.')


def restore_database(source, destination):
    target = P(destination).resolve()
    if any(target.is_relative_to(base) for base in (P('/opt/temo'), P('/etc/temo'), DB.parent, P('/var/lib/temo-updater'))):
        raise Error('Choose a new file outside the active installation and update state')
    if target.exists() or target.is_symlink():
        raise Error('Recovery destination already exists')
    fd, name = tempfile.mkstemp(prefix='.temo-recovered-', dir=target.parent)
    os.close(fd)
    staged = P(name)
    try:
        uri = source.as_uri() + '?mode=ro'
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as original:
            with contextlib.closing(sqlite3.connect(staged)) as recovered:
                original.backup(recovered)
                recovered.execute('PRAGMA journal_mode=DELETE')
                if recovered.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise Error('Recovered SQLite database failed integrity check')
        db_check(staged)
        fsync(staged)
        os.link(staged, target)
        fsync(target.parent)
    finally:
        staged.unlink(missing_ok=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__ or 'Temo maintenance (rc-deploy.3)')
    parser.add_argument('action',choices=['status','boot-enable','backup','verify','recover-db'])
    parser.add_argument('file',nargs='?')
    parser.add_argument('destination',nargs='?')
    args=parser.parse_args()
    if (args.action in ('verify','recover-db')) != bool(args.file) or (args.action=='recover-db') != bool(args.destination):
        parser.error('Use verify BACKUP or recover-db BACKUP NEW_DATABASE')
    if os.geteuid()!=0: parser.error('Run with sudo python3 Temo-Maintenance.py ACTION')
    os.umask(0o077)
    try:
        if args.action in ('verify','recover-db'): verify_backup(args.file, args.destination)
        else: {'status':status,'boot-enable':boot_enable,'backup':backup}[args.action]()
    except (Error,OSError,ValueError,sqlite3.Error,subprocess.SubprocessError,tarfile.TarError) as exc:
        print('ERROR:',exc,file=sys.stderr); return 1
    return 0
if __name__=='__main__': sys.exit(main())
