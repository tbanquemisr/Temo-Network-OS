"""Run against patched app: PYTHONPATH=/path/to/app pytest -q this_file."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import patch
import pytest
from temo.routed_vpn import RoutedVpn
from temo.vpn_path import import_node, node_address, engine_config
from temo.routed import RoutedError

LINK='vless://00000000-0000-4000-8000-000000000001@vpn.example.test:443?security=reality&sni=example.test&fp=chrome&pbk=example&sid=abcd&type=tcp#Demo'
class DB:
    def __init__(self): self.nodes=[]
    async def list_vpn_nodes(self): return self.nodes
    async def get_vpn_node(self,i): return next((n for n in self.nodes if n.id==i),None)
    async def create_vpn_node(self,**kw):
        row=NS(id=len(self.nodes)+1,**kw); self.nodes.append(row); return row

def manager(tmp_path):
    return RoutedVpn(DB(),NS(profile=NS(wans=[NS(name='wan1')],dns=['1.1.1.1'])),tmp_path/'policy.json',kernel=NS(),process=NS())

def test_link_host(): assert node_address('xray',LINK)=='vpn.example.test'
def test_xray_host(): assert node_address('xray',{'protocol':'vless','settings':{'vnext':[{'address':'example.test'}]}})=='example.test'
@pytest.mark.parametrize('backend,raw',[('bogus',LINK),([],LINK),('sing-box','{}'),('sing-box',None)])
def test_bad(backend,raw):
    with pytest.raises(ValueError): node_address(backend,raw)

def test_auto_dns_and_pin(tmp_path):
    m=manager(tmp_path)
    with patch('temo.routed_vpn.socket.getaddrinfo',return_value=[(2,1,6,'',('203.0.113.10',0))]) as dns:
        row=asyncio.run(m.save_node({'backend':'xray','name':'demo','outbound':LINK}))
    assert dns.call_count==1
    n=asyncio.run(m._node(row['id']))
    assert n['endpoint']=='203.0.113.10'
    cfg=engine_config(n,NS(interface='enp1s0',ip='192.168.11.10'),0)
    assert cfg['outbounds'][0]['settings']['vnext'][0]['address']=='203.0.113.10'
    assert cfg['outbounds'][0]['streamSettings']['realitySettings']['serverName']=='example.test'

def test_manual_pin(tmp_path):
    m=manager(tmp_path)
    with patch('temo.routed_vpn.socket.getaddrinfo',side_effect=AssertionError('must not resolve')):
        asyncio.run(m.save_node({'backend':'xray','name':'demo','outbound':LINK,'endpoint_ipv4':'203.0.113.11'}))
    assert json.loads(m.database.nodes[0].config_json)['endpoint']=='203.0.113.11'

def test_dns_failure(tmp_path):
    m=manager(tmp_path)
    with patch('temo.routed_vpn.socket.getaddrinfo',side_effect=OSError('private detail')):
        with pytest.raises(ValueError,match='Domain resolution failed'):
            asyncio.run(m.save_node({'backend':'xray','name':'demo','outbound':LINK}))
    assert not m.database.nodes

def test_status_redacted(tmp_path):
    m=manager(tmp_path)
    asyncio.run(m.save_node({'backend':'xray','name':'demo','outbound':LINK,'endpoint_ipv4':'203.0.113.11'}))
    with patch('temo.routed_vpn.executable',side_effect=RoutedError('missing')):
        status=asyncio.run(m.status())
    assert status['engines']=={'xray':False}
    assert status['phase']=='off'
    assert '00000000-0000-4000-8000-000000000001' not in json.dumps(status)

def test_tls_validation():
    with pytest.raises(ValueError,match='verify its peer'):
        import_node('xray',{'protocol':'vless','settings':{'vnext':[{'address':'203.0.113.10','port':443}]},'streamSettings':{'tlsSettings':{'allowInsecure':True}}})


def test_legacy_preserved_and_rejected(tmp_path):
    m=manager(tmp_path)
    stored={'backend':'sing-box','outbound':{'type':'vless','server':'203.0.113.10'},'endpoint':'203.0.113.10'}
    row=NS(id=1,name='old',config_json=json.dumps(stored))
    m.database.nodes.append(row)
    with pytest.raises(ValueError): asyncio.run(m._node(1))
    with pytest.raises(ValueError): asyncio.run(m.save_node({'backend':'sing-box','name':'old','outbound':LINK,'endpoint_ipv4':'203.0.113.10'}))
    with patch('temo.routed_vpn.executable',side_effect=RoutedError('missing')):
        status=asyncio.run(m.status())
    assert status['nodes']==[] and status['retired_nodes']==[{'id':1,'name':'old'}]
    assert json.loads(row.config_json)==stored

def test_only_xray_process():
    from temo.vpn_path import TunnelProcess, ENGINES
    assert list(ENGINES)==['xray']
    process=TunnelProcess(None,locate=lambda engine: pytest.fail('must not locate'))
    with pytest.raises(RoutedError,match='Only Xray'):
        process.start({'backend':'sing-box'},None,0)
