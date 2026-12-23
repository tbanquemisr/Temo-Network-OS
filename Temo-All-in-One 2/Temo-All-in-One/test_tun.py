import asyncio, json
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest
from temo.vpn_path import KernelVpn, TUN, TUN_IP, TUN_PREFIX
from temo.routed_vpn import RoutedVpn
from temo.routed import RoutedError

def fake(*, exists=True, kind='tun', addresses=(), up=False):
    calls=[]
    def run(args):
        calls.append(args)
        if args[:4]==['ip','-j','-d','link']:
            if not exists: raise RoutedError('missing')
            return json.dumps([{'ifname':TUN,'flags':['UP'] if up else [],'linkinfo':{'info_kind':kind,'info_data':{'type':'tun'}}}])
        if args[:4]==['ip','-j','-4','addr']:
            return json.dumps([{'addr_info':[{'family':'inet','local':ip,'prefixlen':prefix} for ip,prefix in addresses]}])
        return ''
    return KernelVpn(None,run=run),calls

def test_missing():
    k,c=fake(exists=False); assert k.prepare_xray_tun() is False; assert len(c)==1

def test_configure():
    k,c=fake(); assert k.prepare_xray_tun(); assert c[-2:]==[['ip','-4','addr','add',TUN_PREFIX,'dev',TUN],['ip','link','set','dev',TUN,'up']]

def test_idempotent():
    k,c=fake(addresses=[(TUN_IP,30)],up=True); assert k.prepare_xray_tun(); assert len(c)==2

@pytest.mark.parametrize('kind,addresses',[('bridge',[]),('tun',[('192.0.2.1',24)]),('tun',[(TUN_IP,24)])])
def test_refuse(kind,addresses):
    k,c=fake(kind=kind,addresses=addresses)
    with pytest.raises(RoutedError): k.prepare_xray_tun()
    assert len(c)<=2

@pytest.mark.parametrize('backend',['xray','sing-box'])
def test_wait(backend):
    k=NS(prepare_xray_tun=Mock(return_value=True),run=Mock(return_value=json.dumps([{'addr_info':[{'local':TUN_IP,'prefixlen':30}]}])))
    m=object.__new__(RoutedVpn); m.kernel=k; m.process=NS(running=lambda:True)
    if backend=='xray':
        asyncio.run(m._wait_for_device(1,backend=backend))
    else:
        with pytest.raises(RoutedError,match='Only Xray'): asyncio.run(m._wait_for_device(1,backend=backend))
    assert k.prepare_xray_tun.call_count==int(backend=='xray')

def test_stopped_engine():
    m=object.__new__(RoutedVpn); m.kernel=NS(prepare_xray_tun=Mock()); m.process=NS(running=lambda:False)
    with pytest.raises(RoutedError): asyncio.run(m._wait_for_device(1,backend='xray'))
    m.kernel.prepare_xray_tun.assert_not_called()
