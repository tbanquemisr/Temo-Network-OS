"""Exercise the daily loop and the same SQLite files the dashboard serves."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import threading

from fastapi import FastAPI, HTTPException
import httpx
import pytest

from api import temo_update_api as api
from temo import backup_job as job


def add(path, user):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS users(name TEXT)")
        db.execute("INSERT INTO users VALUES (?)", (user,))


def users(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute("SELECT name FROM users ORDER BY rowid").fetchall()


def test_first_automatic_snapshot_after_crossing_slot(tmp_path, monkeypatch):
    source = tmp_path/'quota.db'
    add(source, 'A')
    clock = iter([datetime(2026, 12, 10, 3, 29, 50), datetime(2026, 12, 10, 3, 30, 50),
                  datetime(2026, 12, 10, 3, 31, 50)])
    class Clock:
        now = next(clock)
    class Stop(BaseException):
        pass
    results = []
    async def pause(seconds):
        results.append(job.read_last_run(tmp_path))
        Clock.now = next(clock, None)
        if Clock.now is None:
            raise Stop()
    async def setting(key, default):
        return default
    monkeypatch.setattr(job, 'datetime', type('Time', (), {'now': staticmethod(lambda: Clock.now)}))
    monkeypatch.setattr(job.asyncio, 'sleep', pause)
    with pytest.raises(Stop):
        asyncio.run(job.watch(setting, source, tmp_path))
    assert not results[0]
    assert results[1].get('ok') and results[1] == results[2]
    files = list((tmp_path/'backups').glob('*.db'))
    assert len(files) == 1 and users(files[0]) == [('A',)]


def pair(root, monkeypatch, retention):
    monkeypatch.setattr(job.time, 'strftime', lambda *args: '20261210-123400')
    src = root/'quota.db'
    add(src, 'A')
    first = job.run(src, root, retention=None, trigger='manual')
    add(src, 'B')
    second = job.run(src, root, retention=retention)
    assert first['ok'] and second['ok']
    return Path(first['path']), Path(second['path'])


def test_retention_keeps_the_newest_snapshot(tmp_path, monkeypatch):
    first, second = pair(tmp_path, monkeypatch, 1)
    assert second.exists() and not first.exists()
    assert users(second) == [('A',), ('B',)]


def test_dashboard_serves_and_verifies_same_second_latest(tmp_path, monkeypatch):
    first, second = pair(tmp_path, monkeypatch, 5)
    monkeypatch.setattr(api, 'DATA', tmp_path)
    monkeypatch.setattr(api, 'UPDATER_ROOT', tmp_path/'updater')
    app = FastAPI()
    api.install_update_routes(app, lambda: None)
    async def visit():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            base = '/api/temo/update'
            state = (await client.get(base)).json()
            verified = await client.post(base+'/backup/verify', headers={'x-qm-csrf':'1'})
            download = await client.get(base+'/backup/download')
            assert verified.status_code == download.status_code == 200
            assert download.content == second.read_bytes() != first.read_bytes()
            assert state['backups'][0]['name'] == verified.json()['name'] == second.name
    asyncio.run(visit())


@pytest.mark.parametrize('data', [b'', b'not a database'])
def test_invalid_backup_never_verifies(tmp_path, data):
    file = tmp_path/'temo-20261210-010000.db'
    file.write_bytes(data)
    assert not job.verify(file)['ok']
    with pytest.raises(HTTPException) as err:
        api._verify(file)
    assert err.value.status_code == 409


def test_overlap_manual_and_scheduled(tmp_path, monkeypatch):
    monkeypatch.setattr(job.time, 'strftime', lambda *a: '20261210-123405')
    source = tmp_path/'quota.db'
    add(source, 'A')
    pending = threading.Barrier(2)
    def snapshot(trigger):
        pending.wait(timeout=5)
        return job.run(source, tmp_path, retention=4, trigger=trigger)
    with ThreadPoolExecutor(max_workers=2) as workers:
        records = list(workers.map(snapshot, ['manual', 'schedule']))
    assert all(rec['ok'] for rec in records)
    assert len({rec['name'] for rec in records}) == 2
    assert job.read_last_run(tmp_path) in records
    assert all(users(Path(rec['path'])) == [('A',)] for rec in records)


def test_replacing_newest_with_older_valid_db_fails_digest(tmp_path, monkeypatch):
    first, second = pair(tmp_path, monkeypatch, 5)
    monkeypatch.setattr(api, 'DATA', tmp_path)
    second.write_bytes(first.read_bytes())
    with pytest.raises(HTTPException) as err:
        api._verify(second)
    assert err.value.status_code == 409


def test_bad_source_does_not_displace_previous_good_backup(tmp_path):
    src = tmp_path/'quota.db'
    add(src, 'A')
    prev = job.run(src, tmp_path, retention=1)
    src.write_bytes(b'')
    bad = job.run(src, tmp_path, retention=1)
    assert not bad['ok']
    assert list((tmp_path/'backups').glob('temo-*.db')) == [Path(prev['path'])]
