"""Verify-only must reject inconsistent local release files without installing."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent


def verify(root, *args):
    return subprocess.run(['bash', str(root/'Temo-Quick-Setup.sh'), '--verify-only', *args],
                          cwd=root, capture_output=True, text=True, timeout=30)


def test_verify_only_accepts_complete_signed_release():
    result = verify(ROOT)
    assert result.returncode == 0, result.stderr
    assert 'Signed installer, payload and all upgrade manifests agree.' in result.stdout


def test_verify_only_rejects_extra_arguments():
    assert verify(ROOT, 'extra').returncode == 2


@pytest.mark.parametrize('fault, message', [
    ('uninstall', 'Signature Verification Failure'),
    ('payload', 'Local payload checksum mismatch'),
    ('signature', 'Signature Verification Failure'),
    ('missing', 'Missing or unexpected signed upgrade manifests'),
    ('identity', 'Build identity differs from signed manifest'),
])
def test_verify_only_rejects_inconsistent_release_even_with_updated_checksums(tmp_path, fault, message):
    root = tmp_path/'release'
    shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns('__pycache__', '.pytest_cache'))
    local = root/'local-release'
    if fault == 'uninstall':
        with (local/'Temo-Uninstall.py').open('ab') as stream:
            stream.write(b'# modified')
    elif fault == 'payload':
        with (local/'payload.tar.gz').open('ab') as f:
            f.write(b'inconsistent audit fixture')
    elif fault == 'signature':
        path = next((local/'manifests').glob('*/manifest.sig'))
        data = bytearray(path.read_bytes()); data[0] ^= 1; path.write_bytes(data)
    elif fault == 'missing':
        shutil.rmtree(next((local/'manifests').iterdir()))
    else:
        path = root/'BUILD-IDENTITY.json'
        identity = json.loads(path.read_text()); identity['version'] = '1.0.0-lab.changed'
        path.write_text(json.dumps(identity))
    # Recompute the outer, unsigned file list: signed content still must agree.
    sums = root/'LOCAL-SHA256SUMS'
    lines = []
    for line in sums.read_text().splitlines():
        _, name = line.split('  ', 1)
        path = root/name
        if path.is_file():
            lines.append(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n')
    sums.write_text(''.join(lines))
    result = verify(root)
    assert result.returncode != 0
    assert message.lower() in (result.stdout + result.stderr).lower(), result.stdout + result.stderr
