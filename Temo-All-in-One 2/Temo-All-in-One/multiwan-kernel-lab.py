"""Only run inside a newly created isolated user+network namespace."""
import os, json, subprocess, sys
from pathlib import Path
from temo.routed import Plan, command, LinuxSwitch, RoutedError
from temo.wan_policy import WanController, mark
assert os.stat('/proc/self/ns/net').st_ino != int(sys.argv[1]), 'must isolate network'

def ip(*a):return command(['ip',*a])
plan=Plan({'lan_ports':['lan0'],'lan_address':'10.10.0.1/24','pool_start':'10.10.0.10','pool_end':'10.10.0.20','wans':[{'name':'wan1','interface':'wan0','address':'192.168.11.10/24','gateway':'192.168.11.1'},{'name':'wan2','interface':'wan1','address':'192.168.22.10/24','gateway':'192.168.22.1'}],'initial_wan':'wan1'})
for i,w in enumerate(plan.wans):
    peer=f'peer{i}';ip('link','add',w.interface,'type','veth','peer','name',peer);ip('link','set',peer,'up');ip('link','set',w.interface,'up');ip('addr','add',w.address,'dev',w.interface)
    ip('-4','route','add',str(w.net),'dev',w.interface,'scope','link','table',str(w.table));ip('-4','route','add','default','via',w.gateway,'dev',w.interface,'table',str(w.table));ip('-4','rule','add','from',w.ip+'/32','table',str(w.table),'pref',str(12000+i))
switch=LinuxSwitch(plan,Path('/nonexistent'),run=command);switch.activate(plan.wans[0]);assert switch.current().name=='wan1'
c=object.__new__(WanController);c.profile=plan;c.run=command;c.legacy=Path('/nonexistent')
c._rules(c._rule_rows());c._rules(c._rule_rows())
for i,w in enumerate(plan.wans):
    assert json.loads(ip('-j','-4','route','get','1.1.1.1','mark',hex(mark(i))))[0]['dev']==w.interface
    assert json.loads(ip('-j','-4','route','get','1.1.1.1','from',w.ip))[0]['dev']==w.interface
c._set_default('wan2');assert switch.current().name=='wan2';c._set_default('wan1');assert switch.current().name=='wan1'
ip('link','del','wan1')
try:ip('-4','route','get','1.1.1.1','mark',hex(mark(1)))
except RoutedError:pass
else:raise AssertionError('missing marked WAN must not leak via other WAN')
assert json.loads(ip('-j','-4','route','get','1.1.1.1','mark',hex(mark(0))))[0]['dev']=='wan0'
print('KERNEL ROUTES PASS: source-bound routing, mark routing, default switch both ways, unplugged marked WAN fail-closed; no nft or live internet')
