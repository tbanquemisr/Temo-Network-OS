from datetime import datetime
from pathlib import Path
import os
import pytest
from fastapi import HTTPException
from api import temo_update_api as api
from temo import backup_job as job
from test_backup_regression import add, users

@pytest.mark.parametrize('value', ['invalid', [], {'a':1}, float('inf'), float('nan'), 10**80])
def test_invalid_or_future_success_cannot_suspend_schedule(value):
    now = datetime(2026,12,18,10,0)
    assert job.due(now,{"ok":True,"at":value},3,30)
    assert not job.due(now,{"ok":True,"at":now.timestamp()},3,30)


def test_clock_rollback_does_not_prune_the_snapshot_just_created(tmp_path):
    src = tmp_path/'quota.db'
    add(src,'A')
    prev = job.run(src,tmp_path,retention=1)
    future = prev["at"]+86400
    os.utime(prev["path"],(future,future))
    add(src,'B')
    result = job.run(src,tmp_path,retention=1)
    assert result["ok"] and Path(result["path"]).is_file()
    assert job.snapshots(tmp_path/'backups') == [Path(result['path'])]
    assert users(Path(result["path"])) == [('A',),('B',)]


def test_failed_retry_does_not_lose_checksum_of_latest_good_file(tmp_path,monkeypatch):
    monkeypatch.setattr(api,"DATA",tmp_path)
    src = tmp_path/'quota.db'
    add(src,'A')
    good = job.run(src,tmp_path,retention=1)
    src.write_bytes(b'')
    for _ in range(2):
        assert not job.run(src,tmp_path,retention=1)['ok']
        assert not job.read_last_run(tmp_path)['ok']
    file = Path(good["path"])
    assert api._verify(file)["sha256"] == good["sha256"]
    add(file,'B')
    with pytest.raises(HTTPException) as err:
        api._verify(file)
    assert err.value.status_code == 409
