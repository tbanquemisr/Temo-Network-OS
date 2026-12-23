"""Run only in a fresh network namespace; veths stand in for TUN devices."""
import os,sys,json
from temo.routed import command,RoutedError
from temo.vpn_path import KernelVpn
from temo.vpn_multi import Path,routing_rules
assert os.stat('/proc/self/ns/net').st_ino != int(sys.argv[1])
def ip(*args): return command(['ip',*args])
k=KernelVpn(None)
paths=[Path(0),Path(1)]
# Provide a real default route that would be a leak if policy lookup fell through.
ip('link','add','direct0','type','veth','peer','name','directpeer')
ip('link','set','direct0','up');ip('link','set','directpeer','up');ip('addr','add','192.0.2.2/24','dev','direct0');ip('route','add','default','via','192.0.2.1','dev','direct0')
for p in paths:
    peer=f'vpnpeer{p.index}';ip('link','add',p.tun,'type','veth','peer','name',peer);ip('link','set',p.tun,'up');ip('link','set',peer,'up');ip('addr','add',p.prefix,'dev',p.tun)
    k.route_tunnel(tun=p.tun,table=p.table)
routing_rules(k,paths); routing_rules(k,paths)
for p in paths:
    assert json.loads(ip('-j','-4','route','get','1.1.1.1','mark',hex(p.mark)))[0]['dev']==p.tun
    assert json.loads(ip('-j','-4','route','get','1.1.1.1','from',p.ip))[0]['dev']==p.tun
ip('link','del',paths[0].tun)
try: ip('-4','route','get','1.1.1.1','mark',hex(paths[0].mark))
except RoutedError: pass
else: raise AssertionError('failed tunnel mark leaked')
assert json.loads(ip('-j','-4','route','get','1.1.1.1','mark',hex(paths[1].mark)))[0]['dev']==paths[1].tun
routing_rules(k,paths,remove=True)
rows=json.loads(ip('-j','-N','-4','rule','show')); assert not any(12410<=r.get('priority',0)<12418 for r in rows)
assert json.loads(ip('-j','-4','route','get','1.1.1.1'))[0]['dev']=='direct0'
print('VPN KERNEL ROUTES PASS: isolated marked/source routes, failed-path unreachable, surviving path and cleanup (veth, not actual Xray/TUN).')
