import hashlib, importlib.util, json, os, pathlib, shutil, tempfile, zipfile
from types import SimpleNamespace as NS
from unittest.mock import patch
import pytest
from temo.vpn_path import import_node, node_address, engine_config
import vpn_provision as provision
R=pathlib.Path(__file__).resolve().parent
L=R/'local-release'
spec=importlib.util.spec_from_file_location('updater',L/'Temo-Update.py'); up=importlib.util.module_from_spec(spec);spec.loader.exec_module(up)
LINK='vless://00000000-0000-4000-8000-000000000001@vpn.example.test:443?type=tcp&security=reality&sni=example.test&fp=chrome&pbk=example&sid=abcd&flow=xtls-rprx-vision&support-x25519mlkem768=true&encryption=none#test'
def test_xray_reality():
    assert node_address('xray',LINK)=='vpn.example.test'
    node=import_node('xray',LINK,'203.0.113.10')
    cfg=engine_config(node,NS(interface='enp1s0',ip='192.168.11.10'),0)['outbounds'][0]
    assert cfg['settings']['vnext'][0]['address']=='203.0.113.10'
    assert cfg['settings']['vnext'][0]['users'][0]['flow']=='xtls-rprx-vision'
    assert cfg['streamSettings']['realitySettings']['password']=='example'
    assert cfg['streamSettings']['realitySettings']['serverName']=='example.test'
@pytest.mark.parametrize('suffix',['&foo=1','&sid=00','&allowInsecure=1','&headerType=http'])
def test_xray_rejects(suffix):
    with pytest.raises(ValueError): import_node('xray',LINK.split('#')[0]+suffix,'203.0.113.10')
@pytest.mark.parametrize('transport,expected',[('ws&path=%2Ftest&host=example.test','wsSettings'),('grpc&serviceName=service','grpcSettings')])
def test_tls_transports(transport,expected):
    link='vless://00000000-0000-4000-8000-000000000001@vpn.example.test:443?security=tls&sni=example.test&type='+transport
    assert expected in import_node('xray',link,'203.0.113.10')['outbound']['streamSettings']
def bundle(d,source,tamper=False):
    p=d/'update.zip';m=L/'manifests'/source
    with zipfile.ZipFile(p,'w') as z:
        z.write(m/'manifest.json','manifest.json');z.write(m/'manifest.sig','manifest.sig')
        if tamper:z.writestr('payload.tar.gz',b'bad')
        else:z.write(L/'payload.tar.gz','payload.tar.gz')
    dest=d/'candidate';dest.mkdir();return p,dest
@pytest.mark.parametrize('source',[up.ORIGINAL,*up.PREVIOUS_MANIFESTS])
def test_real_signed_update(tmp_path,source):
    p,dest=bundle(tmp_path,source);m=up.stage_package(p,dest,source)
    assert m['source_sha256']==source and up.installed_identity(dest)==up.LOCAL_TARGET
    assert (dest/'update-public.pem').is_file()
    assert (dest/'app/temo/vpn_path.py').is_file()
def test_wrong_source(tmp_path):
    p,dest=bundle(tmp_path,up.ORIGINAL)
    with pytest.raises(up.Error,match='exact local'):up.stage_package(p,dest,next(iter(up.PREVIOUS_MANIFESTS)))
def test_corrupt_payload(tmp_path):
    p,dest=bundle(tmp_path,up.ORIGINAL,True)
    with pytest.raises(up.Error,match='payload hash'):up.stage_package(p,dest,up.ORIGINAL)
@pytest.mark.skipif(os.geteuid()!=0,reason='root ownership checks')
def test_reuse_cores(tmp_path):
    report={}
    for k,s in provision.SPECS.items():
        p=tmp_path/k;p.write_bytes(k.encode());p.chmod(0o755)
        report[k]={'source':provision.release_url(s),'asset_sha256':provision.PINNED[k],'binary_sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
    (tmp_path/'provenance.json').write_text(json.dumps(report));tmp_path.chmod(0o700)
    with patch.object(provision,'ROOT',tmp_path),patch.object(provision,'run',side_effect=lambda args:provision.SPECS[args[0].name][1]),patch.object(provision,'check_configs') as check:
        assert provision.reuse_verified_cores();check.assert_called_once()
        (tmp_path/'xray').write_bytes(b'tampered');assert not provision.reuse_verified_cores()
