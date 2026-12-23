#!/usr/bin/python3
"""Read-only Temo Internet path check for Ubuntu. Run with sudo python3 -I.
No service restarts, configuration changes, packet capture or raw logs.
Requests example.com and 1.1.1.1 from the gateway, without sending client data.
"""
from contextlib import closing
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import time

DATA = Path('/var/lib/temo')
CLEAN_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'}


def read(path):
    try:
        return Path(path).read_text(errors='replace').strip()
    except OSError:
        return ''


def run(*cmd, timeout=4):
    try:
        p = subprocess.run(cmd, shell=False, env=CLEAN_ENV, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors='replace', timeout=timeout)
        return p.stdout.strip() if not p.returncode or cmd[0]=='systemctl' else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


def parsed(raw, fallback):
    try:
        obj = json.loads(raw)
        if isinstance(obj,type(fallback)):
            return obj
    except (TypeError, ValueError):
        pass
    return fallback


def rows(*args):
    return parsed(run('ip','-j','-4',*args),[])


def probe(url):
    return run("curl","--disable","--noproxy","*","-4","-s","-o","/dev/null",
               "--max-time","5","-w","%{http_code}",url,timeout=7) or "no-response"


def dns_query(address):
    """Ordinary A query to the management address. No client impersonation."""
    qid = os.urandom(2)
    name = b'\x07example\x03com\x00'
    msg = qid + struct.pack('!5H',256,1,0,0,0) + name + struct.pack('!2H',1,1)
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
            s.settimeout(3)
            s.connect((address,53))
            s.send(msg)
            answer = s.recv(4096)
            if len(answer)<12 or answer[:2]!=qid or not answer[2]&128:
                return 'invalid'
            rcode = answer[3]&15
            if rcode:
                return 'rcode-'+str(rcode)
            return 'ok' if int.from_bytes(answer[6:8],'big') else 'no-answer'
    except OSError:
        return 'no-response'


def plan_snapshot():
    try:
        with closing(sqlite3.connect('file:/var/lib/temo/quota.db?mode=ro',uri=True,timeout=1)) as db:
            d = dict(db.execute("SELECT key,value FROM settings WHERE key IN "
                 "('temo_metering_active','temo_download_plan_v1','temo_download_hour_v1')"))
            plan = parsed(d.get('temo_download_plan_v1'),{})
            hour = parsed(d.get('temo_download_hour_v1'),{})
            mode = plan.get('mode','smart')
            if mode not in ('smart','fixed'):
                mode = '?'
            print('Meter',bool(d.get('temo_metering_active')),'daily-plan',plan.get('enabled') is True,
                  'allow-all',plan.get('allow_all_devices') is True,'mode',mode,
                  'saved-fallback',hour.get('state')=='fallback')
    except sqlite3.Error:
        print('Meter/plan unavailable')


def sample():
    txt = run('nft','list','set','inet','temo_routed','approved_pairs')
    pairs = dict(re.findall(r'(\d+\.\d+\.\d+\.\d+)\s+\.\s+([\da-fA-F:]{17})',txt))
    return pairs if txt else None


def main():
    if os.geteuid()!=0 or not sys.platform.startswith('linux'):
        sys.exit('Use sudo /usr/bin/python3 -I Temo-Check-Internet.py on the Ubuntu gateway.')
    profile = parsed(read('/etc/temo/routed.json'),{})
    if not profile.get('lan_ports') or not profile.get('wans'):
        sys.exit('No active Temo routed configuration was found.')
    print('Temo connection check v1 | read-only | try opening a site on Wi-Fi now',flush=True)
    release=read('/opt/temo/release.version')
    print('Version',release if re.fullmatch('[a-zA-Z0-9.+-]{1,64}',release) else '?')
    for name in ('gateway','dnsmasq','routed-guard','network-restore-wan'):
        state=run('systemctl','show','temo-'+name+'.service','-p','ActiveState','-p','Result','--value')
        print(name,'/'.join(state.splitlines()) or '?')
    plan_snapshot()
    forwarding=read('/proc/sys/net/ipv4/ip_forward')
    print('ip_forward',forwarding or '?')
    wan_links = profile['wans']
    lan = profile['lan_ports'][0] if len(profile['lan_ports'])==1 else profile.get('bridge','temolan')
    gateway = IPv4Interface(profile['lan_address'])
    addrs={e['ifname']:e for e in parsed(run('ip','-j','addr','show'),[])}
    expected=profile.get('interface_macs') or {}
    def linkinfo(nic):
        row=addrs.get(nic,{})
        addr=[IPv4Interface(f"{a['local']}/{a['prefixlen']}") for a in row.get('addr_info',[]) if a.get('family')=='inet']
        flags=row.get('flags',[])
        identity='unknown' if nic not in expected else str(expected[nic].lower() in
                      [str(row.get(k,'')).lower() for k in ('address','permaddr')])
        print('Link',nic,'up','UP' in flags,'cable','LOWER_UP' in flags,'identity',identity,'IPv4',len(addr))
        return addr
    lan_ready=gateway in linkinfo(lan)
    print('LAN',gateway,'ready',lan_ready)
    route=rows('route','get','1.1.1.1')
    print('Outbound interface',route[0].get('dev','?') if route else 'no route')
    rules=rows('rule','show')
    for i,wan in enumerate(wan_links):
        nic=wan['interface']
        addresses=linkinfo(nic)
        active=next((a for a in addresses if IPv4Address(wan['gateway']) in a.network),None)
        src=str(active.ip) if active else None
        t=str(3000+i)
        table=rows('route','show','table',t,'default')
        lookup=any(str(r.get('table'))==t and (r.get('src') or '').split('/')[0]==src for r in rules)
        table_ok=any(r.get('dev')==nic and r.get('gateway')==wan['gateway'] for r in table)
        source_path=rows('route','get','1.1.1.1','from',src) if src else []
        print('WAN',nic,'on-subnet',bool(src),'table',t,table_ok,'rule',lookup,
              'source-route',any(r.get('dev')==nic and r.get('gateway')==wan['gateway'] for r in source_path))
    tables=run('nft','list','tables').splitlines()
    print('Guards',','.join(t for t in ('temo_routed','temo_accounting','temo_update_guard',
          'temo_accounting_hold','temo_path','temo_vpn_path') if 'table inet '+t in tables) or 'unknown')
    print('Masquerade','masquerade' in run('nft','list','chain','inet','temo_routed','nat'),
          'forward-drop chains including Temo',sum('hook forward' in x and 'policy drop' in x for x in
                                     run('nft','list','ruleset').splitlines()))
    raw=read(DATA/'dnsmasq.leases')
    leases={}
    for line in raw.splitlines():
        fields=line.split()
        if len(fields)>=3 and fields[0].isdigit() and (int(fields[0])==0 or int(fields[0])>time.time()):
            try:
                if IPv4Address(fields[2]) in gateway.network:
                    leases[fields[2]]=fields[1].lower()
            except ValueError:
                pass
    before=sample()
    print('Gateway HTTPS by IP',probe('https://1.1.1.1/'),'by name',probe('https://example.com/'),
          'DNS via LAN address',dns_query(str(gateway.ip)) if lan_ready else 'skipped',flush=True)
    time.sleep(2)
    after=sample()
    if after is None:
        print('Admission set unavailable')
    else:
        peers={e['dst']:e['lladdr'].lower() for e in rows('neigh','show','dev',lan)
               if e.get('lladdr') and 'REACHABLE' in e.get('state',[])}
        approved={a for a,m in after.items() if leases.get(a)==m.lower()}
        print('Primary LAN live leases',len(leases),'matching approved pairs',len(approved),
              'mismatched reachable neighbours',sum(a in peers and peers[a]!=m for a,m in leases.items()))
        print('All LAN approved pairs',len(before) if before is not None else '?','->',len(after))
        if str(gateway)=='10.10.0.1/23':
            print('Approved suffixes 10.10.x.x',', '.join(sorted(a[6:] for a in after if IPv4Address(a) in gateway.network)[:24]) or '-')
    recent=run('journalctl','--quiet','--no-pager','--since','10 minutes ago','-n','500',
               '-u','temo-gateway.service','-u','temo-network-restore-wan.service','-o','cat').lower()
    flags=[k for k in ('forwarding is disabled','wan route','lease sync failed','mac mismatch',
           'temo durable accounting','maintenance tick failed','failed with result','unreachable',
           'temo strict mac gate sync failed','bind on any address') if k in recent]
    print('Recent warning markers',', '.join(flags) or 'none found')
    if forwarding=='0':
        print('IPv4 forwarding is OFF. Check restore-wan before changing anything.')
    print('End of check. No settings changed.')


if __name__=='__main__':
    try:
        main()
    except (OSError,ValueError,KeyError,TypeError,IndexError,AttributeError):
        sys.exit('Cannot interpret the current network state. No settings changed.')
