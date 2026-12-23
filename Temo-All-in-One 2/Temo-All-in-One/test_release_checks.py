"""Exercise the actual offline release files without installing on the host."""
import base64
import hashlib
import json
import subprocess
import zipfile
from pathlib import Path
import pytest
from test_integrated_release import up, L, bundle

R = Path(__file__).resolve().parent
VPN5 = 'dfc3be30a69da045679137ef63464e61ad2739df0825fde073a60769da2bb0d3'


def test_uploaded_build_has_signed_upgrade(tmp_path):
    identity = json.loads((R/'BUILD-IDENTITY.json').read_text())
    assert VPN5 in identity['supported_sources'] and VPN5 != identity['target_sha256']
    package, dest = bundle(tmp_path, VPN5)
    info = up.stage_package(package, dest, VPN5)
    assert info['target_sha256'] == identity['target_sha256']
    assert info['version'] == (dest/'app/release.version').read_text().strip()


def test_clean_and_update_install_identical_bytes():
    raw = (L/'installer.sh').read_bytes()
    embedded = raw.split(b'TEMO_PAYLOAD_START\n',1)[1].split(b'\nTEMO_PAYLOAD_END',1)[0]
    data = base64.b64decode(b''.join(embedded.splitlines()),validate=True)
    assert data == (L/'payload.tar.gz').read_bytes()
    assert hashlib.sha256(data).hexdigest()==up.LOCAL_TARGET
    subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',L/'local-build-public.pem',
                    '-rawin','-in',L/'installer.sh','-sigfile',L/'installer.sh.sig'],check=True)


def test_altered_manifest_signature_rejected(tmp_path):
    package = tmp_path/'test.zip'
    metadata = L/'manifests'/up.ORIGINAL
    signature = bytearray((metadata/'manifest.sig').read_bytes())
    signature[0] ^= 1
    with zipfile.ZipFile(package, 'w') as z:
        z.write(metadata/'manifest.json','manifest.json')
        z.writestr('manifest.sig',signature)
        z.write(L/'payload.tar.gz','payload.tar.gz')
    dest = tmp_path/'candidate'
    dest.mkdir()
    with pytest.raises(up.Error,match='signature'):
        up.stage_package(package,dest,up.ORIGINAL)
    assert not list(dest.iterdir())
