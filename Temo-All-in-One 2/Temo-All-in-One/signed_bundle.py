#!/usr/bin/env python3
# Recovery-only local launcher. The publisher's payload, installer and wizard remain byte-identical.
import base64, hashlib, importlib.util, io, json, os, pathlib, subprocess, sys, tarfile, tempfile
P=pathlib.Path
HERE=P(__file__).resolve().parent
RELEASE=HERE/'release'

def verify_stage(stage):
    raw=(RELEASE/'Temo-Quick-Setup.sh').read_bytes()
    expected='29bd5018bc58495306e0e6f04ce35bcb84964794f1ba577f5288dd02c0a90aa8'
    if hashlib.sha256(raw).hexdigest()!=expected: raise ValueError('Original launcher fingerprint mismatch.')
    subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',str(RELEASE/'Temo-Release-Public.pem'),'-rawin','-in',str(RELEASE/'Temo-Quick-Setup.sh'),'-sigfile',str(RELEASE/'Temo-Quick-Setup.sh.sig')],check=True)
    b=raw.split(b'\nTEMO_QUICK_PAYLOAD_BEGIN\n',1)[1].split(b'\nTEMO_QUICK_PAYLOAD_END\n',1)[0]
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b)),mode='r:gz') as t:
        expected_names={'SHA256SUMS','installer.sh','installer.sh.sig','installer-public.pem','quick_setup.py','clean_install.py','desktop_network.py','Temo-Update.py','Temo-Maintenance.py'}
        members=t.getmembers()
        if len(members)!=len(expected_names) or {m.name for m in members}!=expected_names or not all(m.isfile() for m in members): raise ValueError('Unexpected signed bundle contents.')
        t.extractall(stage,filter='data')
    subprocess.run(['sha256sum','--check','--strict','SHA256SUMS'],cwd=stage,check=True)
    subprocess.run(['openssl','pkeyutl','-verify','-pubin','-inkey',str(stage/'installer-public.pem'),'-rawin','-in',str(stage/'installer.sh'),'-sigfile',str(stage/'installer.sh.sig')],check=True)

def load_wizard(stage):
    spec=importlib.util.spec_from_file_location('original_temo_wizard',stage/'quick_setup.py')
    m=importlib.util.module_from_spec(spec); sys.modules[spec.name]=m; spec.loader.exec_module(m); return m
