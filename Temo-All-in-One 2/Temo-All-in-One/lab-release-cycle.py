"""Offline directory exchange and SQLite smoke test. Requires private test runtime.
Run as an unprivileged user under unshare -Urn, with a supported prior local ZIP and
a disposable Python 3.12 venv built from the supplied wheels as arguments.
No service, real network, firewall or installed application is accessed.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile

BASE = Path(__file__).resolve().parent
LOCAL = BASE / 'local-release'
SPEC = importlib.util.spec_from_file_location('update', LOCAL / 'Temo-Update.py')
up = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(up)
DB_EXERCISE = '''
import asyncio, sys
sys.path.insert(0,sys.argv[1])
from quota.db import Database
async def run():
    db = Database(sys.argv[2])
    await db.connect()
    try:
        if sys.argv[3]=='create':
            u=await db.create_user('Regression')
            d=await db.upsert_device('02:11:22:33:44:55',user_id=u.id,limit_down_mbps=3,limit_up_mbps=1)
            await db.add_usage(d.id,'2026-12-12',2048,4096)
        u=next(u for u in await db.list_users() if u.name=='Regression')
        d=next(d for d in await db.list_devices() if d.mac.lower()=='02:11:22:33:44:55')
        assert d.user_id==u.id and (d.limit_down_mbps,d.limit_up_mbps)==(3,1)
        if sys.argv[3]=='add':
            await db.add_usage(d.id,'2026-12-12',128,256)
        amounts=await db.get_usage(d.id)
        assert amounts['total_bytes']==int(sys.argv[4]), amounts
        print('user',u.id,'device',d.id,'Mbps',d.limit_down_mbps,d.limit_up_mbps,'usage',amounts)
    finally:
        await db.close()
asyncio.run(run())
'''


def test_cycle(root, original, venv):
    app = up.APP = root/'opt/temo'
    up.DATA, up.ETC, up.ROOT = root/'data', root/'etc', root/'state'
    up.SYSTEMD, up.NETPLAN = root/'units', root/'netplan'
    for p in (app, up.DATA, up.ETC, up.ROOT, up.SYSTEMD, up.NETPLAN):
        p.mkdir(parents=True)
    db = up.DATA/'quota.db'
    def exercise(action, count):
        print('Testing', (app/'release.version').read_text().strip(), flush=True)
        subprocess.run([app/'venv/bin/python','-IB','-c',DB_EXERCISE,app/'app',db,action,str(count)],check=True)
    with zipfile.ZipFile(original) as old:
        blob = old.read('Temo-All-in-One/local-release/payload.tar.gz')
    previous = hashlib.sha256(blob).hexdigest()
    assert previous in up.PREVIOUS_MANIFESTS
    archive = root/'prior.tar.gz'
    archive.write_bytes(blob)
    up.extract_payload(archive, app)
    (app/'release.sha256').write_text(previous+'\n')
    assert up.installed_identity(app)==previous
    shutil.copytree(venv,app/'venv',symlinks=True)
    shutil.copytree(app/'systemd',up.SYSTEMD,dirs_exist_ok=True)
    exercise('create',6144)
    schema = up.check_db(True,db)
    before = up.customer_fingerprint(db)
    bundle = root/'update.zip'
    with zipfile.ZipFile(bundle,'w') as z:
        for name in ('manifest.json','manifest.sig'):
            z.write(LOCAL/'manifests'/previous/name,name)
        z.write(LOCAL/'payload.tar.gz','payload.tar.gz')
    ident = '1'*32
    transaction = dict(id=ident,phase='committed',source=previous,target=up.LOCAL_TARGET,old_inode=up.ident(app))
    candidate = up.slot(transaction)
    candidate.mkdir(parents=True)
    up.stage_package(bundle,candidate,previous)
    up.same_runtime(candidate,app)
    up.copy_snapshot(transaction)
    up.validate_candidate(candidate,up.snap(transaction),schema)
    up.exchange(app,candidate)
    assert up.installed_identity(app)==up.LOCAL_TARGET and up.customer_fingerprint(db)==before
    exercise('verify',6144)
    exercise('add',6528)
    # Exercise persistent V2 portable identities on this upgraded database.
    portable_code = '''import asyncio,sys,json
sys.path.insert(0,sys.argv[1])
from quota.db import Database
from temo.portable_config import export
async def main():
    d=Database(sys.argv[2]);await d.connect()
    try:
        print(json.dumps(await export(d,['people','devices','limits']),sort_keys=True))
    finally:await d.close()
asyncio.run(main())'''
    def portable_snapshot():
        with sqlite3.connect(db) as conn:
            return conn.execute("SELECT key,value FROM settings WHERE key LIKE 'portable.%' ORDER BY key").fetchall()
    subprocess.run([app/'venv/bin/python','-IB','-c',portable_code,app/'app',db],check=True,capture_output=True)
    identity_records=portable_snapshot()
    assert identity_records
    updated = up.customer_fingerprint(db)
    assert updated != before
    up.last_record().write_text(json.dumps(transaction))
    rollback = root/'rollback'
    rollback.mkdir()
    assert up.stage_rollback(rollback,up.LOCAL_TARGET)==previous
    up.same_runtime(rollback,app)
    up.verify_rollback_profile(rollback)
    up.exchange(app,rollback)
    assert up.installed_identity(app)==previous
    exercise('verify',6528)
    assert up.customer_fingerprint(db)==updated and up.check_db(True,db)==schema
    assert portable_snapshot()==identity_records
    repeat = root/'again'/'release'
    repeat.mkdir(parents=True)
    up.stage_package(bundle,repeat,previous)
    up.same_runtime(repeat,app)
    up.exchange(app,repeat)
    assert up.installed_identity(app)==up.LOCAL_TARGET
    exercise('verify',6528)
    assert up.customer_fingerprint(db)==updated and up.check_db(True,db)==schema
    assert up.customer_fingerprint(up.snap(transaction)/'data/quota.db')==before
    assert portable_snapshot()==identity_records
    subprocess.run([app/'venv/bin/python','-IB','-c',portable_code,app/'app',db],check=True,capture_output=True)
    assert portable_snapshot()==identity_records
    print('PASS: V2 portable identities survive rollback/re-upgrade and re-export.')
    print('PASS: signed stage, SQLite snapshot, runtime equality, schema check, exchange, later usage, rollback and re-upgrade.')


if __name__ == '__main__':
    if len(sys.argv)!=3 or not __debug__ or os.geteuid()!=0:
        raise SystemExit('Use unshare -Urn python3 -B lab-release-cycle.py OLD_ZIP TEST_VENV')
    with tempfile.TemporaryDirectory(prefix='temo-release-lab-') as folder:
        test_cycle(Path(folder),Path(sys.argv[1]),Path(sys.argv[2]).resolve())
