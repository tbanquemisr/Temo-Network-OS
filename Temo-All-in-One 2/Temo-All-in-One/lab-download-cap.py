"""Run only via unshare -n in the test VM. Measure with untracked and metered traffic."""
import subprocess as sp, time, socket, json
from test_qos_scope import shaper
def run(*a):
 return sp.run(a,check=True,capture_output=True,text=True).stdout
assert [i['ifname'] for i in json.loads(run('ip','-j','link'))]==['lo']
run("ip","link","add","wanlab","type","veth","peer","name","peerlab")
for link in ('wanlab','peerlab'):run('ip','link','set',link,'up')
run('ip','addr','add','10.10.0.1/23','dev','wanlab')
for i in (111,112,113):
 run("ip","neigh","replace",f"10.10.0.{i}","lladdr","02:00:00:00:01:01","nud","permanent","dev","wanlab")
state=shaper([dict(ip=f'10.10.0.{i}', user_id=i,device_id=i,down=6,up=0,user_down=0,user_up=0) for i in (111,112)])
for cmd in state._tree_cmds("wanlab",6,"dst"):run(*cmd)
tx=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
def stats():
 import re
 return [{"handle":k,"bytes":int(b)} for k,b in re.findall(r"class htb (\S+).*?Sent (\d+) bytes",run("tc","-s","class","show","dev","wanlab"),re.S)]
for hosts in [(111,113),(111,112,113)]:
 start=time.monotonic()
 prev=stats()
 while time.monotonic()-start<3.0:
  for i in hosts:tx.sendto(b'1'*1200,(f"10.10.0.{i}",11111))
  time.sleep(0.00035)
 duration=time.monotonic()-start
 latest=stats()
 def b(rows):
  return sum(v["bytes"] for v in rows if v["handle"]=='1:1')
 print(hosts,round((b(latest)-b(prev))*8e-6/duration,3),"Mbps of 6 Mbps configured",flush=True)
 assert 5.45 <= (b(latest)-b(prev))*8e-6/duration <= 6.55, latest
 assert all(next(x["bytes"] for x in latest if x["handle"]==k) > next(x["bytes"] for x in prev if x["handle"]==k) for k in ("1:2","1:806f"))
print("PASS measured the shared download cap with two and three simultaneous destinations.")
