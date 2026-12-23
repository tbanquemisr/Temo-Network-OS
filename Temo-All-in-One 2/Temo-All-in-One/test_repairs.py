import ast, asyncio, hashlib, importlib.util, json, pathlib, tempfile, types, unittest, zipfile
from unittest.mock import patch
from pathlib import Path
HERE=Path(__file__).resolve().parent
import host_dns, vpn_provision as vpn
from temo import wan_dhcp
from temo.routed import Plan, RoutedError
from temo.wan_policy import WanController

def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path);mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
up=load('test_updater',HERE/'local-release/Temo-Update.py')
PLAN={'lan_ports':['enp2s0'],'lan_address':'10.10.0.1/23','pool_start':'10.10.0.100','pool_end':'10.10.1.254','wans':[{'name':'wan1','interface':'enp1s0','address':'192.168.11.10/24','gateway':'192.168.11.1'}],'initial_wan':'wan1','dns':['1.1.1.1','8.8.8.8']}
class DNS(unittest.TestCase):
    def runner(self,dev='enp1s0',existing='',gateway='192.168.11.1'):
        calls=[]
        def run(*a):
            calls.append(a)
            if a[:2]==('ip','-j'):return json.dumps([{'dev':dev,'gateway':gateway}])
            if a==('resolvectl','dns',dev):return f'Link 2 ({dev}): {existing}'
            return ''
        return run,calls
    def test_empty(self):
        r,c=self.runner();self.assertIn('Configured',host_dns.ensure_link_dns(PLAN,r));self.assertEqual(c[-1],('resolvectl','dns','enp1s0','1.1.1.1','8.8.8.8'))
    def test_existing(self):
        r,c=self.runner(existing='192.168.11.1');self.assertIn('retained',host_dns.ensure_link_dns(PLAN,r));self.assertEqual(len(c[-1]),3)
    def test_foreign(self):
        r,c=self.runner(dev='wlan0');self.assertRaises(ValueError,host_dns.ensure_link_dns,PLAN,r);self.assertEqual(len(c),1)
    def test_wrong_gateway(self):
        r,c=self.runner(gateway='192.168.11.2');self.assertRaises(ValueError,host_dns.ensure_link_dns,PLAN,r);self.assertEqual(len(c),1)
    def test_nameservers_static(self):self.assertEqual(Plan(PLAN).netplan()['network']['ethernets']['enp1s0']['nameservers']['addresses'],PLAN['dns'])
    def test_nameservers_dynamic(self):
        p=json.loads(json.dumps(PLAN));p['wans'][0].update(address='dhcp',upstream_subnet='192.168.11.0/24');w=Plan(p).netplan()['network']['ethernets']['enp1s0'];self.assertTrue(w['dhcp4']);self.assertFalse(w['dhcp4-overrides']['use-dns']);self.assertEqual(w['nameservers']['addresses'],PLAN['dns'])
class Assets(unittest.TestCase):
    def test_offline_and_hash(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);spec=vpn.SPECS['xray'];file=p/spec[2];file.write_bytes(b'exact test')
            with patch.dict(vpn.PINNED,{'xray':hashlib.sha256(b'exact test').hexdigest()}):
                self.assertEqual(vpn.checked_archive('xray',spec,lambda *a:self.fail('download'),p)[2],b'exact test')
                file.write_bytes(b'tampered');self.assertRaises(ValueError,vpn.checked_archive,'xray',spec,lambda *a:self.fail('download'),p)
    def test_online(self):
        with tempfile.TemporaryDirectory() as d,patch.dict(vpn.PINNED,{'xray':hashlib.sha256(b'test').hexdigest()}):
            self.assertEqual(vpn.checked_archive('xray',vpn.SPECS['xray'],lambda u,l:b'test',Path(d))[2],b'test')
    def test_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);(p/'data').write_bytes(b'x');(p/vpn.SPECS['xray'][2]).symlink_to(p/'data');self.assertRaises(OSError,vpn.checked_archive,'xray',vpn.SPECS['xray'],None,p)
    def test_https_only(self):self.assertFalse(vpn.allowed('http://github.com/x'));self.assertFalse(vpn.allowed('https://evil.example/x'));self.assertTrue(vpn.allowed('https://github.com/x'))
class Health(unittest.TestCase):
    def response(self,**kw):
        p={'LoadState':'loaded','UnitFileState':'enabled','Type':'oneshot','ActiveState':'inactive','SubState':'dead','Result':'success','ExecMainStatus':'0','ExecMainCode':'1','ExecMainExitTimestampMonotonic':'1200000'};p.update(kw);return types.SimpleNamespace(returncode=0,stdout='\n'.join(k+'='+v for k,v in p.items()))
    def test_oneshot_completed(self):
        with patch.object(up,'system',return_value=self.response()):self.assertTrue(up.recovery_ready())
    def test_never_ran(self):
        with patch.object(up,'system',return_value=self.response(ExecMainExitTimestampMonotonic='0')):self.assertFalse(up.recovery_ready())
    def test_failed(self):
        with patch.object(up,'system',return_value=self.response(Result='exit-code',ExecMainStatus='1')):self.assertFalse(up.recovery_ready())
    def test_disabled(self):
        with patch.object(up,'system',return_value=self.response(UnitFileState='disabled')):self.assertFalse(up.recovery_ready());self.assertTrue(up.recovery_ready(False))
    def test_active_required(self):
        with patch.object(up,'active',side_effect=lambda u:u!=up.DNS),patch.object(up,'recovery_ready',return_value=True):
            with self.assertRaisesRegex(up.Error,'temo-dnsmasq.service'):up.require_services()
class DHCP(unittest.TestCase):
    def test_static_no_commands(self):self.assertEqual(wan_dhcp.sync(Plan(PLAN),lambda a:self.fail('static WAN should not query DHCP')),[])
    def test_adapter(self):
        c=object.__new__(WanController);c.run=lambda argv:'[]';self.assertEqual(c._status_command(['ip']), (0,'[]'))
    def test_dhcp_sync(self):
        p=json.loads(json.dumps(PLAN));p['wans'][0].update(address='dhcp',upstream_subnet='192.168.11.0/24');profile=Plan(p);calls=[]
        def runner(argv):
            calls.append(argv)
            if 'addr' in argv:return 0,json.dumps([{'addr_info':[{'family':'inet','scope':'global','local':'192.168.11.100','prefixlen':24}]}])
            if 'show' in argv:return 0,'[]'
            return 0,''
        self.assertEqual(wan_dhcp.sync(profile,runner)[0]['status'],'ok');self.assertEqual(wan_dhcp.learned_ip('enp1s0'),'192.168.11.100');self.assertTrue(any('add' in c for c in calls))
        def rejected(a):
            if 'add' in a:return 1,'rejected'
            return runner(a)
        self.assertRaises(RuntimeError,wan_dhcp.sync,profile,rejected);self.assertEqual(wan_dhcp.learned_ip('enp1s0'),'')
class Scheduler(unittest.IsolatedAsyncioTestCase):
    async def test_nonoverlap(self):
        # Run the exact source method without importing unrelated native dependencies.
        import time,logging
        src=Path(__import__('temo').__file__).parent.parent/'run.py';tree=ast.parse(src.read_text());gateway=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Gateway');method=next(n for n in gateway.body if isinstance(n,ast.FunctionDef) and n.name=='_schedule_latency_tick');ns={'asyncio':asyncio,'time':time,'log':logging.getLogger('test')};exec(compile(ast.Module(body=[method],type_ignores=[]),str(src),'exec'),ns)
        calls=[];started=asyncio.Event();release=asyncio.Event()
        async def probe():calls.append(1);started.set();await release.wait()
        obj=types.SimpleNamespace(_latency_task=None,_stop_event=asyncio.Event(),latency_probe=object(),_last_latency_sweep=0,_latency_interval=1,_maybe_latency_tick=probe)
        ns['_schedule_latency_tick'](obj);await started.wait();ns['_schedule_latency_tick'](obj);self.assertEqual(calls,[1]);release.set();await obj._latency_task
if __name__=='__main__':unittest.main(verbosity=2)
