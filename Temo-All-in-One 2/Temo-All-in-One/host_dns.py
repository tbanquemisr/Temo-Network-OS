"""Temo host DNS: bounded runtime recovery of an empty managed uplink resolver."""
import ipaddress, json, pathlib, re, subprocess

def command(*args):
    result=subprocess.run(args, text=True, capture_output=True, timeout=5)
    if result.returncode: raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr.strip()[:200]}")
    return result.stdout

def ensure_link_dns(plan, run=command):
    rows=json.loads(run('ip','-j','-4','route','get','1.1.1.1'))
    if len(rows)!=1: raise ValueError('No unambiguous IPv4 default route')
    route=rows[0]; iface=route.get('dev',''); gateway=route.get('gateway','')
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}',iface): raise ValueError('Invalid uplink interface')
    matches=[w for w in plan.get('wans',[]) if w.get('interface')==iface and w.get('gateway')==gateway]
    if len(matches)!=1: raise ValueError('Default route does not match a Temo WAN; no DNS changes')
    expected=plan.get('interface_macs',{}).get(iface)
    if expected:
        links=json.loads(run('ip','-j','link','show','dev',iface))
        if len(links)!=1 or str(links[0].get('permaddr') or links[0].get('address')).lower()!=expected.lower(): raise ValueError('WAN hardware identity changed')
    dns=[str(ipaddress.IPv4Address(x)) for x in plan.get('dns',['1.1.1.1','8.8.8.8'])]
    if not 1<=len(dns)<=4 or any(ipaddress.ip_address(x).is_unspecified or ipaddress.ip_address(x).is_multicast or ipaddress.ip_address(x).is_loopback for x in dns): raise ValueError('Invalid configured DNS')
    run('systemctl','is-active','--quiet','systemd-resolved.service')
    old=run('resolvectl','dns',iface).strip()
    if not re.fullmatch(r'Link \d+ \('+re.escape(iface)+r'\):',old):
        if re.match(r'Link \d+ \('+re.escape(iface)+r'\):\s+\S',old): return 'Existing WAN DNS retained'
        raise ValueError('Cannot verify existing WAN DNS; no DNS changes')
    run('resolvectl','dns',iface,*dns)
    return f'Configured runtime DNS on {iface}: '+', '.join(dns)

def repair_installed():
    path=pathlib.Path('/etc/temo/routed.json')
    if not path.is_file(): raise ValueError('No installed Temo WAN plan')
    return ensure_link_dns(json.loads(path.read_text()))
