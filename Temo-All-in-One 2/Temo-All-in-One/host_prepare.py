#!/usr/bin/env python3
"""Local, bounded preparation for clean or interrupted installs. Never removes a live app."""
import contextlib, datetime, fcntl, json, os, pathlib, re, shutil, sqlite3, stat, subprocess, sys
P=pathlib.Path
APP=P('/opt/temo'); DATA=P('/var/lib/temo'); ETC=P('/etc/temo'); BASE=P('/var/backups/temo')
UNITS=('temo-desktop-recovery.timer','temo-network-watchdog.timer','temo-gateway.service','temo-dnsmasq.service','temo-network-watchdog.service','temo-network-recover.service','temo-network-restore-wan.service','temo-routed-guard.service','temo-desktop-recovery.service','temo-update-recovery.service')
PATHS=tuple(map(P,('/var/lib/temo','/var/log/temo','/run/temo','/run/temo-dnsmasq','/etc/temo','/var/lib/temo-desktop-setup','/var/lib/temo-updater','/usr/local/lib/temo-desktop-setup','/usr/local/lib/temo-updater')))
BOOTSTRAP=P('/etc/netplan/89-temo-desktop-bootstrap.yaml')
FOREIGN=tuple(map(P,('/etc/quota-gateway','/etc/quota-manager','/etc/netrex','/opt/quota-manager','/opt/quota-gateway','/opt/netrex','/var/lib/quota-manager','/var/lib/quota-gateway','/var/lib/netrex','/etc/netplan/89-temo-desktop-bootstrap.yaml','/etc/netplan/90-temo.yaml')))
TABLES={'temo_routed','temo_accounting','temo_accounting_hold','temo_update_guard','temo_infrastructure','temo_path','temo_vpn_path'}
class Error(RuntimeError): pass

def run(*a,check=True,data=None):
    p=subprocess.run(list(map(str,a)),input=data,text=True,capture_output=True,timeout=90)
    if check and p.returncode: raise Error(f'{a[0]} {a[1]}: {p.stderr.strip() or p.stdout.strip()}')
    return p

def exists(p): return p.exists() or p.is_symlink()
def secure(p, directory=False, symlink=False):
    s=p.lstat()
    if s.st_uid!=0 or (not stat.S_ISLNK(s.st_mode) and s.st_mode & 0o022) or not (stat.S_ISDIR(s.st_mode) if directory else (stat.S_ISREG(s.st_mode) or symlink and stat.S_ISLNK(s.st_mode))):
        raise Error('Unsafe ownership/type/permissions: '+str(p))

def unit_paths():
    base=P('/etc/systemd/system'); result=[]
    for d in (base,base/'multi-user.target.wants',base/'timers.target.wants'):
        for p in d.glob('temo-*'):
            if p.name not in UNITS and not (d==base and p.name.endswith('.d') and p.name[:-2] in UNITS): raise Error('Unknown Temo unit path: '+str(p))
            result.append(p)
    return result

def units_present():
    rows=run('systemctl','list-units','--all','--no-legend','--plain','--no-pager').stdout.splitlines()
    found={r.split()[0] for r in rows if r.split() and r.split()[0].startswith('temo-')}
    if found-set(UNITS): raise Error('Unknown Temo units: '+', '.join(sorted(found-set(UNITS))))
    return found

def active(u):
    s=run('systemctl','is-active',u,check=False).stdout.strip()
    if s not in ('active','activating','reloading','deactivating','inactive','failed','unknown'): raise Error('Cannot determine unit state: '+u+' ('+s+')')
    return s in ('active','activating','reloading','deactivating')

def classify(app, config, residual, foreign):
    if app and config: return 'installed'
    if foreign: return 'blocked'
    if app: return 'resume'
    if config: return 'blocked'
    return 'residual' if residual else 'clean'

def inspect():
    app=exists(APP); config=exists(ETC/'routed.json')
    if app and config:
        version=(APP/'release.version').read_text().strip() if (APP/'release.version').is_file() else 'unknown'
        result = {'state':'installed','release':version}
        try:
            import ipaddress
            profile=json.loads((ETC/'routed.json').read_text())
            if len(profile["lan_ports"])==1:
                nic=profile["lan_ports"][0]
                addr=ipaddress.IPv4Interface(profile["lan_address"])
                rows=json.loads(run("ip","-j","addr","show").stdout)
                result["lan_missing"]=not any(row["ifname"]==nic and "UP" in row.get("flags",[])
                    and any(a.get("local")==str(addr.ip) and a.get("prefixlen")==addr.network.prefixlen
                            for a in row.get("addr_info",[])) for row in rows)
                result.update(lan_port=nic,lan_address=str(addr))
        except (TypeError,KeyError,ValueError,OSError,Error,subprocess.SubprocessError):
            pass  # Normal update readiness checks still apply.
        journal = DATA/'network-transaction/journal.json'
        desktop = DATA.parent/'temo-desktop-setup/state.json'
        if desktop.is_file() and journal.is_file():
            record = json.loads(journal.read_text())
            result.update(dashboard_wan=bool(record.get('dashboard_id')),
                          desktop_confirmed=json.loads(desktop.read_text()).get('phase') == 'confirmed',
                          setup_snapshot=bool(record.get('original_setup')))
        return result
    foreign=[str(p) for p in FOREIGN if exists(p)]
    residual=[str(p) for p in PATHS if exists(p)]
    if app:
        desktop=DATA.parent/'temo-desktop-setup/state.json'
        journal=DATA/'network-transaction/journal.json'
        if not foreign or foreign==[str(BOOTSTRAP)]:
            network=json.loads(journal.read_text()) if journal.is_file() else {}
            state=json.loads(desktop.read_text()) if desktop.is_file() else {}
            if (not isinstance(network,dict) or not isinstance(state,dict)
                    or (journal.is_file() and not network.get('phase'))
                    or (desktop.is_file() and not state.get('phase'))):
                return {'state':'blocked','reason':'Invalid network recovery record. Check option 3.'}
            if (network.get('phase')=='reverted' and network.get('installed') is False
                    and state.get('phase') in ('restoring','confirmed')
                    and (desktop.parent/'netplan-backup').is_dir()):
                return {'state':'repair','release':(APP/'release.version').read_text().strip(),
                        'desktop':state['phase'],'routed':'reverted','database':(DATA/'quota.db').is_file()}
            if (state.get('phase','idle') not in ('idle','restored')
                    or network.get('phase','idle') not in ('idle','reverted')
                    or network.get('installed') is True):
                return {'state':'blocked','reason':'Network recovery is not complete. Review option 3.'}
        if foreign: return {'state':'blocked','reason':'Existing app and unresolved network paths: '+', '.join(foreign)}
        return {'state':'resume','release':(APP/'release.version').read_text().strip() if (APP/'release.version').is_file() else 'unknown'}
    try:
        residual += [str(p) for p in unit_paths()]+sorted(units_present())
        if not shutil.which('nft') and not residual and not config:
            return {'state':classify(app,config,residual,foreign),'residual':residual,'reason':'Foreign paths require inspection: '+', '.join(foreign) if foreign else ''}
        for t in json.loads(run('nft','-j','list','tables').stdout).get('nftables',[]):
            tab=t.get('table',{}); name=tab.get('name','')
            if name.startswith('temo_'):
                if name not in TABLES or tab.get('family')!='inet': foreign.append('unknown table '+name)
                else: residual.append('inet '+name)
    except (ValueError,Error) as e: return {'state':'blocked','reason':str(e)}
    state=classify(app,config,residual,foreign)
    return {'state':state,'residual':residual,'reason':('Existing network configuration or unrelated paths need inspection: '+', '.join(foreign)) if state=='blocked' else ''}

def snapshot_db(src,dest):
    secure(src)
    for suffix in ('-wal','-shm'):
        p=P(str(src)+suffix)
        if exists(p): secure(p)
    with contextlib.closing(sqlite3.connect(src.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise Error('SQLite integrity check failed.')
        names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'settings','users','devices'}<=names: raise Error('Unrecognized Temo database.')
        if db.execute("SELECT 1 FROM settings WHERE key='temo_metering_active'").fetchone(): raise Error('Unclean metering marker: cannot activate this database automatically. Fresh mode archives it intact.')
        with contextlib.closing(sqlite3.connect(dest)) as target:
            db.backup(target); target.execute('PRAGMA journal_mode=DELETE')
            if target.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise Error('Recovered SQLite integrity check failed.')
        dest.chmod(0o600)
        with dest.open('rb') as f: os.fsync(f.fileno())
        return {n:db.execute('SELECT count(*) FROM '+n).fetchone()[0] for n in ('users','devices')}

def move_paths(paths,tag):
    # Save in the same filesystem, including systemd files; no destructive deletion.
    moved=[]
    try:
        for p in paths:
            if not exists(p): continue
            t=p.with_name(p.name+'.saved-'+tag)
            if exists(t): raise Error('Archive path already exists: '+str(t))
            os.rename(p,t); moved.append((p,t))
        return moved
    except BaseException:
        for p,t in reversed(moved): os.rename(t,p)
        raise

def save(folder,report):
    temp=folder/'report.tmp'; out=folder/'report.json'
    with temp.open('w') as f: json.dump(report,f,indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
    os.replace(temp,out)
    fd=os.open(folder,os.O_DIRECTORY|os.O_RDONLY); os.fsync(fd); os.close(fd)

def prepare(mode,expected):
    if mode not in ('fresh','keep') or expected not in ('clean','residual'): raise Error('Invalid preparation request.')
    with os.fdopen(os.open('/run/temo-installer.lock',os.O_CREAT|os.O_NOFOLLOW|os.O_RDWR,0o600),'r+') as lock:
        secure(P('/run/temo-installer.lock')); fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state=inspect()
        if state['state']!=expected: raise Error('Host state changed since selection. No cleanup performed.')
        if expected=='clean': return {'state':'clean','moved':[]}
        if not active('NetworkManager.service'): raise Error('Partial recovery needs original Desktop networking restored first. No cleanup performed.')
        for u in ('dnsmasq.service','nftables.service','kea-dhcp4-server.service','isc-dhcp-server.service','docker.service','libvirtd.service'):
            if active(u): raise Error('Unrelated service is active: '+u)
        for p in PATHS:
            if exists(p): secure(p,True)
        ups=unit_paths()
        for p in ups:
            secure(p,p.is_dir() and not p.is_symlink(),symlink=True)
            if p.is_symlink() and not str(p.resolve()).startswith('/etc/systemd/system/temo-'): raise Error('Unexpected unit symlink '+str(p))
            if p.is_dir() and not p.is_symlink(): raise Error('Custom unit drop-in requires inspection: '+str(p))
            if p.is_file() and not p.is_symlink() and 'temo' not in p.read_text(errors='replace').lower(): raise Error('Unexpected unit file '+str(p))
        # Never stop a pending updater/desktop/network transaction that can still recover itself.
        for p in (DATA/'network-transaction/journal.json',P('/var/lib/temo-desktop-setup/state.json'),P('/var/lib/temo-updater/pending.json')):
            if exists(p):
                secure(p); phase=json.loads(p.read_text()).get('phase')
                if phase not in ('idle','reverted','restored','confirmed'): raise Error('Unresolved transaction: '+str(p))
        BASE.mkdir(mode=0o700,parents=True,exist_ok=True); secure(BASE,True)
        if BASE.stat().st_mode & 0o077: raise Error('Backup directory is not private.')
        tag=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        folder=BASE/('easy-recovery-'+tag); folder.mkdir(0o700)
        report={'phase':'before-cleanup','mode':mode,'source':state,'moved':[]}; save(folder,report)
        # Exact orphaned service list only; do not stop unrelated system units.
        for u in UNITS:
            if active(u): run('systemctl','stop',u)
        if any(active(u) for u in UNITS): raise Error('An orphaned Temo unit did not stop. No files moved.')
        if mode=='keep': report['db_counts']=snapshot_db(DATA/'quota.db',folder/'quota.db')
        # Capture rules before touching only known Temo tables; leave unrelated firewall rules alone.
        (folder/'firewall-before.txt').write_text(run('nft','list','ruleset').stdout)
        forwarding=P('/proc/sys/net/ipv4/ip_forward'); before=forwarding.read_text().strip()
        report['forward_before']=before; save(folder,report)
        if before not in ('0','1'): raise Error('Unknown forwarding state.')
        rules=json.loads(run('nft','-j','list','tables').stdout)
        tables=[]
        for row in rules.get('nftables',[]):
            t=row.get('table',{}); name=t.get('name','')
            if name.startswith('temo_'):
                if t.get('family')!='inet' or name not in TABLES: raise Error('Unknown Temo table '+name)
                tables.append(name)
        if before=='1' and not tables: raise Error('Forwarding is enabled without known Temo rules; inspect host.')
        if before=='1': forwarding.write_text('0\n')
        if tables:
            commands=''.join('delete table inet '+n+'\n' for n in tables)
            run('nft','-c','-f','-',data=commands); run('nft','-f','-',data=commands)
        # Unit files must be moved OUT of systemd unit directories so scans on retry ignore them.
        unit_archive=folder/'units'; unit_archive.mkdir(0o700)
        moved=[]
        try:
            for i,p in enumerate(ups):
                if not exists(p): continue
                t=unit_archive/(str(i)+'-'+p.name)
                # copy first across filesystems, preserving link, then unlink only exact unit path
                if p.is_symlink(): os.symlink(os.readlink(p),t); p.unlink()
                elif p.is_dir():
                    # Drop-ins can contain custom files; refuse rather than delete a directory recursively.
                    raise Error('Custom unit drop-in requires inspection: '+str(p))
                else: shutil.copy2(p,t); p.unlink()
                moved.append((p,t))
            run('systemctl','daemon-reload')
            for u in UNITS: run('systemctl','reset-failed',u,check=False)
            moved.extend(move_paths(PATHS,tag))
        except BaseException:
            for p,t in reversed(moved):
                if not exists(p):
                    if t.is_symlink(): os.symlink(os.readlink(t),p)
                    elif t.is_dir(): os.rename(t,p)
                    else: shutil.copy2(t,p)
            run('systemctl','daemon-reload',check=False)
            raise
        report['moved']=[{'old':str(p),'saved':str(t)} for p,t in moved]; report['phase']='archived'; save(folder,report)
        if mode=='keep':
            DATA.mkdir(0o700); shutil.copy2(folder/'quota.db',DATA/'quota.db')
        report['phase']='prepared'; save(folder,report)
        return {'state':'prepared','report':str(folder/'report.json'),'moved':report['moved']}

def main():
    os.umask(0o077)
    if os.geteuid()!=0: raise Error('Use the local setup launcher.')
    if len(sys.argv)==2 and sys.argv[1]=='inspect': result=inspect()
    elif len(sys.argv)==4 and sys.argv[1]=='prepare': result=prepare(sys.argv[2],sys.argv[3])
    else: raise Error('Unsupported action.')
    print(json.dumps(result))
if __name__=='__main__':
    try: main()
    except (OSError,ValueError,sqlite3.Error,subprocess.SubprocessError,Error) as e: print('Preparation stopped:',e,file=sys.stderr); sys.exit(1)
