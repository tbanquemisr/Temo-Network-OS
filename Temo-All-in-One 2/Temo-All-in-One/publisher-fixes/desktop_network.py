#!/usr/bin/python3
# Added by Temo Desktop setup adaptation, Apache-2.0.
"""Dedicated Ubuntu Desktop networkd handoff. Does not modify the Temo app."""
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import yaml

STATE = Path('/var/lib/temo-desktop-setup')
JOURNAL = STATE / 'state.json'
BACKUP = STATE / 'netplan-backup'
NETPLAN = Path('/etc/netplan')
BOOTSTRAP = NETPLAN / '89-temo-desktop-bootstrap.yaml'
HELPER = Path('/usr/local/lib/temo-desktop-setup/helper.py')
UNIT = Path('/etc/systemd/system/temo-desktop-recovery.service')
TIMER = Path('/etc/systemd/system/temo-desktop-recovery.timer')
TX = Path('/opt/temo/venv/bin/python')
APP = Path('/opt/temo/app')
NM = 'NetworkManager.service'
ND = 'systemd-networkd.service'
NDS = 'systemd-networkd.socket'
TXJ = Path('/var/lib/temo/network-transaction/journal.json')


def run(*argv, check=True, timeout=90):
    return subprocess.run([str(x) for x in argv], check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout).stdout.strip()


def system(*args, **kw):
    return run('systemctl', *args, **kw)


def active(unit):
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0


def enabled(unit):
    return system('is-enabled', unit, check=False)


def syncdir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def save(data):
    tmp = STATE / '.state.tmp'
    with tmp.open('w') as f:
        json.dump(data, f, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, JOURNAL); syncdir(STATE)


def read():
    return json.loads(JOURNAL.read_text()) if JOURNAL.exists() else {}


def txphase():
    return json.loads(TXJ.read_text()).get('phase', 'idle') if TXJ.exists() else 'idle'


def local_user():
    # Requires a sudo user with an active local seat or a physical console.
    user = os.environ.get('SUDO_USER')
    if not user or user == 'root':
        raise ValueError('Run setup as your normal local Ubuntu user, not root.')
    for line in run('loginctl', 'list-sessions', '--no-legend', '--no-pager').splitlines():
        fields = line.split()
        if not fields: continue
        props = dict(x.split('=', 1) for x in run('loginctl', 'show-session', fields[0],
                    '-p', 'Name', '-p', 'Remote', '-p', 'Active', '-p', 'Seat', '-p', 'Type').splitlines() if '=' in x)
        if (props.get('Name') == user and props.get('Remote') == 'no' and props.get('Active') == 'yes'
                and (props.get('Seat') == 'seat0' or props.get('Type') == 'tty')):
            return
    raise ValueError('No active local session found. Use Terminal on the mini PC itself (not SSH).')


def validate(manifest):
    ports = manifest['lan_ports'] + [w['interface'] for w in manifest['wans']]
    if len(ports) not in (2,3) or len(set(ports)) != len(ports):
        raise ValueError('Select LAN, WAN1 and optional WAN2 on different wired ports.')
    for p in ports:
        if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', p): raise ValueError('Invalid NIC name')
        dev = Path('/sys/class/net') / p
        if not (dev / 'device').exists() or (dev / 'wireless').exists() or (dev / 'phy80211').exists():
            raise ValueError(f'{p} is not a physical wired NIC')
        if (dev / 'address').read_text().strip().lower() != manifest['interface_macs'][p]:
            raise ValueError(f'MAC changed on {p}')
    nets = [ipaddress.IPv4Interface(manifest['lan_address']).network]
    for w in manifest['wans']:
        g = ipaddress.IPv4Address(w['gateway'])
        if w['address'] == 'dhcp':
            net = ipaddress.IPv4Network(w['upstream_subnet'])
            if not net.is_private or net.prefixlen > 30 or not net.network_address < g < net.broadcast_address:
                raise ValueError('Invalid DHCP upstream network or gateway')
        else:
            a = ipaddress.IPv4Interface(w['address']); net = a.network
            if not net.network_address < g < net.broadcast_address or g == a.ip:
                raise ValueError('Invalid WAN gateway')
        if any(net.overlaps(n) for n in nets): raise ValueError('Overlapping networks')
        nets.append(net)
    return ports


def bootstrap(manifest):
    # JSON is valid YAML; no shell interpolation or additional dependency.
    ports = validate(manifest)
    eth = {p: {'dhcp4': False, 'dhcp6': False, 'accept-ra': False, 'optional': True} for p in ports}
    wan = manifest['wans'][0]
    uplink=eth[wan['interface']]
    uplink.update(routes=[{'to':'default','via':wan['gateway']}],
                  nameservers={'addresses':[wan['gateway'], '1.1.1.1', '8.8.8.8']})
    if wan['address']=='dhcp':
        uplink.update(dhcp4=True, **{'dhcp4-overrides': {'use-routes':False,'use-dns':False,'use-domains':False}})
    else:
        uplink['addresses']=[wan['address']]
    return json.dumps({'network': {'version':2, 'renderer':'networkd', 'ethernets':eth}}, indent=2)+'\n'


def wait_bootstrap_lease(wan, timeout=45):
    # Netplan optional interfaces may not have acquired a lease when apply returns.
    expected=ipaddress.IPv4Network(wan['upstream_subnet']); deadline=time.monotonic()+timeout
    while True:
        rows=json.loads(run('ip','-j','-4','addr','show','dev',wan['interface']))
        addresses=[ipaddress.IPv4Interface(f"{a['local']}/{a['prefixlen']}") for row in rows for a in row.get('addr_info',[]) if a.get('scope')=='global' and a.get('family')=='inet']
        if addresses:
            if len(addresses)!=1 or addresses[0].network!=expected or str(addresses[0].ip)==wan['gateway']:
                raise ValueError('WAN DHCP lease does not match declared upstream network')
            routes=json.loads(run('ip','-j','-4','route','show','default'))
            if len(routes)==1 and routes[0].get('dev')==wan['interface'] and routes[0].get('gateway')==wan['gateway']:
                return str(addresses[0])
        if time.monotonic()>=deadline: raise ValueError('WAN DHCP lease/default route did not become ready')
        time.sleep(.5)


def carrier_dropin(port):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", port): raise ValueError("Invalid LAN port")
    return Path("/etc/systemd/network") / f"10-netplan-{port}.network.d" / "90-temo-local.conf"


def restore_enable(unit, original):
    if original == 'enabled': system('enable', unit)
    elif original == 'disabled': system('disable', unit)
    elif original not in ('static','indirect','alias','generated','not-found'):
        raise ValueError(f'Unsupported original unit state: {unit} {original}')


def arm():
    # Refuse to overwrite unrelated units or files. These are dedicated to this helper.
    HELPER.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if HELPER.parent.is_symlink() or HELPER.parent.stat().st_uid != 0 or HELPER.parent.stat().st_mode & 0o022:
        raise ValueError("Unsafe recovery helper directory")
    if any(p.is_symlink() for p in (HELPER, UNIT, TIMER)):
        raise ValueError("Unexpected symlink in recovery files")
    shutil.copyfile(Path(__file__).resolve(), HELPER); HELPER.chmod(0o755)
    UNIT.write_text('[Unit]\nDescription=Recover interrupted Temo Desktop setup\nAfter=local-fs.target temo-network-recover.service\n[Service]\nType=oneshot\nExecStart=/usr/bin/python3 -I '+str(HELPER)+' watchdog\nTimeoutStartSec=300\n')
    TIMER.write_text('[Unit]\nDescription=Watch Temo Desktop setup\n[Timer]\nOnBootSec=45s\nOnUnitActiveSec=30s\nAccuracySec=5s\nUnit=temo-desktop-recovery.service\n[Install]\nWantedBy=timers.target\n')
    UNIT.chmod(0o644); TIMER.chmod(0o644)
    system('daemon-reload'); system('enable','--now',TIMER.name)


def stop_timer():
    system('disable','--now',TIMER.name,check=False)


def begin(manifest):
    local_user()
    if read().get('phase') in ('pending','restoring','confirmed'):
        raise ValueError('Desktop conversion already recorded; use Status or Restore first.')
    ports = validate(manifest)
    if not active(NM): raise ValueError('NetworkManager is not active; Desktop conversion is not needed.')
    if txphase() not in ('idle','reverted') or Path('/etc/temo/routed.json').exists():
        raise ValueError('Existing routed Temo setup detected; refusing Desktop conversion.')
    if Path('/proc/sys/net/ipv4/ip_forward').read_text().strip() != '0':
        raise ValueError('IPv4 forwarding must be off before the first setup.')
    for unit in ('dnsmasq.service','nftables.service','kea-dhcp4-server.service','isc-dhcp-server.service','docker.service','libvirtd.service'):
        if active(unit): raise ValueError(f'Conflicting service {unit}; nothing changed.')
    defaults = json.loads(run('ip','-j','-4','route','show','default'))
    if any(x.get('dev') != manifest['wans'][0]['interface'] for x in defaults) or len(defaults)>1:
        raise ValueError('Connect current Internet through selected WAN1 only; disconnect Wi-Fi/VPN/other uplinks and retry.')
    # Do not take over a host with other active IPv4 interfaces.
    for row in json.loads(run('ip','-j','-4','addr','show')):
        if row['ifname'] not in ports and row['ifname'] != 'lo' and any(a.get('scope')=='global' for a in row.get('addr_info',[])):
            raise ValueError(f'Disconnect unrelated active interface {row["ifname"]} first.')
    if not read() and any(p.exists() or p.is_symlink() for p in (HELPER, UNIT, TIMER)):
        raise ValueError("Conflicting existing recovery files; nothing changed.")
    if BOOTSTRAP.exists(): raise ValueError(f'Unexpected file {BOOTSTRAP}; refusing overwrite.')
    # Other Netplan directories may have platform-specific definitions. Refuse rather than erase them.
    for d in (Path('/lib/netplan'),Path('/run/netplan')):
        for p in d.glob('*.yaml'):
            # Standard Ubuntu Desktop global renderer is safe to override with our later renderer.
            content = yaml.safe_load(p.read_text())
            if content not in ({"network":{"version":2,"renderer":"NetworkManager"}}, {"network":{"renderer":"NetworkManager"}}):
                raise ValueError(f'Unsupported external Netplan file {p}; no changes made.')
    states = {u:{'enabled':enabled(u),'active':active(u)} for u in (NM,ND,NDS)}
    if any(v['enabled'] not in ('enabled','disabled','static','indirect','alias','generated') for v in states.values()):
        raise ValueError(f'Unsupported systemd unit state: {states}')
    dropin = carrier_dropin(manifest["lan_ports"][0])
    if dropin.exists() or dropin.is_symlink() or dropin.parent.is_symlink():
        raise ValueError("LAN carrier configuration already exists; refusing overwrite.")
    files = sorted(NETPLAN.glob('*.yaml'))
    for p in files:
        if p.is_symlink() or not p.is_file() or p.stat().st_uid != 0: raise ValueError(f'Unexpected Netplan file {p}')
    if BACKUP.exists(): shutil.rmtree(BACKUP)
    BACKUP.mkdir(mode=0o700)
    for p in files: shutil.copy2(p, BACKUP/p.name)
    # Preserve original NetworkManager persistent profiles as recovery evidence, not rewrite them.
    nm_dir=Path('/etc/NetworkManager/system-connections')
    if nm_dir.is_dir():
        shutil.copytree(nm_dir, BACKUP/'nm-profiles', symlinks=True)
    for p in BACKUP.glob('*.yaml'):
        with p.open('rb') as f: os.fsync(f.fileno())
    syncdir(BACKUP)
    data={'phase':'pending','boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
          'deadline':time.monotonic()+3600,'units':states,'files':[p.name for p in files], 'ports':ports,'lan_port':manifest['lan_ports'][0]}
    save(data)
    try:
        arm()
        # Disable and mask to prevent D-Bus from restarting NM while gateway is active.
        system('disable','--now',NM); system('mask',NM)
        for p in files: p.unlink()
        BOOTSTRAP.write_text(bootstrap(manifest)); BOOTSTRAP.chmod(0o600)
        dropin.parent.mkdir(parents=True, exist_ok=True)
        with dropin.open('x') as f:
            f.write('[Network]\nConfigureWithoutCarrier=yes\nIgnoreCarrierLoss=yes\n')
        system('enable','--now',ND)
        run('netplan','generate'); run('netplan','apply',timeout=90)
        if active(NM) or not active(ND): raise ValueError('Network backend handoff failed')
        wan=manifest['wans'][0]
        if wan['address']=='dhcp': wait_bootstrap_lease(wan)
        print('Desktop retained. Temporary networkd connection configured; recovery timer armed.')
    except BaseException:
        restore(); raise


def restore():
    data=read()
    if data.get('phase') not in ('pending','confirmed','restoring'):
        if txphase() in ("applying", "pending", "reverting", "confirmed"):
            subprocess.run([str(TX), "-m", "temo.network_transaction", "revert"], cwd=APP, check=True, timeout=300)
        else: print('No network conversion needs restoration.')
        return
    data['phase']='restoring'; save(data)
    # First invoke the original transactional rollback, preserving the app and DB.
    if txphase() in ('applying','pending','reverting','confirmed'):
        subprocess.run([str(TX),'-m','temo.network_transaction','revert'],cwd=APP,check=True,text=True,timeout=300)
    # Do not delete unexpected configuration added by another tool during migration.
    unexpected = {p.name for p in NETPLAN.glob('*.yaml')} - set(data['files']) - {BOOTSTRAP.name}
    if unexpected: raise ValueError(f'Unexpected Netplan files: {unexpected}. Restore requires inspection; original backup is retained.')
    BOOTSTRAP.unlink(missing_ok=True)
    if data.get("lan_port"):
        dropin=carrier_dropin(data["lan_port"])
        dropin.unlink(missing_ok=True)
        try: dropin.parent.rmdir()
        except OSError: pass
    for name in data['files']:
        shutil.copy2(BACKUP/name, NETPLAN/name)
    system('unmask',NM)
    restore_enable(NM,data['units'][NM]['enabled'])
    if data['units'][NM]['active']: system('start',NM)
    run('netplan','generate'); run('netplan','apply',timeout=90)
    for unit in (ND,NDS):
        restore_enable(unit,data['units'][unit]['enabled'])
        if not data['units'][unit]['active']: system('stop',unit)
    data['phase']='restored'; save(data); stop_timer()
    print('Original Desktop networking restored. Temo application and database retained.')


def confirm():
    local_user()
    # Use original transaction's full health checks; only the TTY gate changes.
    subprocess.run([str(TX),'-c','from temo.network_transaction import Transaction; print(Transaction().confirm())'],
                   cwd=APP,check=True,timeout=180)
    data=read()
    if data.get('phase')=='pending':
        data['phase']='confirmed'; save(data); stop_timer()
    print('Temo setup confirmed.')


def watchdog():
    data=read(); phase=data.get('phase')
    if phase not in ('pending','restoring'): return
    if phase=='pending' and txphase()=='confirmed':
        data['phase']='confirmed'; save(data); stop_timer(); return
    if (phase=='restoring' or data['boot_id']!=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            or time.monotonic()>data['deadline']): restore()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['begin','restore','confirm','status','watchdog'])
    a=parser.parse_args().action
    if os.geteuid()!=0: parser.error('Requires sudo.')
    os.umask(0o077); STATE.mkdir(mode=0o700,exist_ok=True)
    s=STATE.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or s.st_mode & 0o077: parser.error('Unsafe state directory')
    with (STATE/'lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        try:
            if a=='begin': begin(json.load(sys.stdin))
            elif a=='restore': local_user(); restore()
            elif a=='confirm': confirm()
            elif a=='status': print(json.dumps({'desktop':read().get('phase','idle'),'temo':txphase()},indent=2))
            else: watchdog()
        except (ValueError,OSError,KeyError,subprocess.SubprocessError,yaml.YAMLError) as e:
            print(f'Desktop setup: {e}',file=sys.stderr)
            if isinstance(e,subprocess.CalledProcessError) and e.stdout: print(e.stdout,file=sys.stderr)
            return 1
    return 0

if __name__=='__main__': sys.exit(main())
