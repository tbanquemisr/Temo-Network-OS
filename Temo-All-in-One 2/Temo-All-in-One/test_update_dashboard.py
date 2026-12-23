"""HTTP checks with a disposable verifier. No host services or system changes."""
import asyncio
import base64
from pathlib import Path
from subprocess import CompletedProcess

import httpx
from fastapi import FastAPI
import pytest
from api import temo_update_api as api


@pytest.fixture
def updates(tmp_path,monkeypatch):
    engine = tmp_path/'check.py'
    engine.write_text("""import sys
from pathlib import Path
assert sys.argv[1] == 'check'
sys.exit(0 if Path(sys.argv[2]).read_bytes() == b'PKaccepted' else 1)
""")
    monkeypatch.setattr(api,'DATA',tmp_path)
    monkeypatch.setattr(api,'ENGINE',engine)
    monkeypatch.setattr(api,'UPDATER_ROOT',tmp_path/'updater')
    app=FastAPI()
    api.install_update_routes(app,lambda: None)
    def request(endpoint='', body=None, headers=None):
        async def visit():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,raise_app_exceptions=False),
                                         base_url='http://test') as client:
                path='/api/temo/update'+endpoint
                if body is None:
                    return await client.get(path)
                return await client.post(path,json=body,headers={'x-qm-csrf':'1'} if headers is None else headers)
        return asyncio.run(visit())
    return request


def upload(data):
    return {'data':base64.b64encode(data).decode()}


def test_previous_upload_survives_rejection(updates,tmp_path):
    directory=tmp_path/'updates'
    directory.mkdir()
    good=directory/'upload-100.zip'
    good.write_bytes(b'PKaccepted')
    assert updates('/upload',upload(b'PKbad')).status_code==422
    assert updates().json()['staged_package']==str(good)
    assert good.read_bytes()==b'PKaccepted'


def test_no_engine_never_stages_unchecked_data(updates):
    api.ENGINE.unlink()
    assert updates('/upload',upload(b'PKbad')).status_code==409
    assert updates().json()['staged_package'] is None


def test_valid_repeated_uploads_in_one_second(updates,monkeypatch):
    monkeypatch.setattr(api.time,'time',lambda:12345)
    for _ in range(2):
        response=updates('/upload',upload(b'PKaccepted'))
        assert response.status_code==200
        assert Path(response.json()['staged']).read_bytes()==b'PKaccepted'
    assert len(list(api._state_dir().glob('upload-*.zip')))==1


def test_apply_must_not_report_success_without_engine(updates):
    assert updates('/upload',upload(b'PKaccepted')).status_code==200
    api.ENGINE.unlink()
    assert updates('/apply',{'confirm':'UPDATE'}).status_code==409


def test_upload_requires_csrf(updates):
    assert updates('/upload',upload(b'PKaccepted'),headers={}).status_code==403
    assert updates().json()['staged_package'] is None


def test_refused_transient_job_does_not_claim_started(updates,monkeypatch):
    assert updates('/upload',upload(b'PKaccepted')).status_code==200
    def busy(argv, **kwargs):
        return CompletedProcess(argv,1,'','Unit already running')
    monkeypatch.setattr(api.subprocess, 'run', busy)
    result=updates('/apply',{'confirm':'UPDATE'})
    assert result.status_code==409
    assert 'started' not in result.json()


@pytest.mark.parametrize('action,body', [('apply',{'confirm':'UPDATE'}), ('rollback',{'confirm':'ROLLBACK'}), ('recover',{})])
def test_service_job_independent_from_gateway(updates,monkeypatch,action,body):
    assert updates('/upload',upload(b'PKaccepted')).status_code==200
    def dispatcher(argv, **kwargs):
        # Simulate a service manager accepting only an independent, bounded
        # job running the verified helper in the system interpreter.
        tail = ['/usr/bin/python3','-I',str(api.ENGINE),action]
        if action=='apply':
            tail.append(updates_staged)
        valid=(argv[0]=='/usr/bin/systemd-run' and '--no-block' in argv and '--collect' in argv
               and '--unit=temo-dashboard-update.service' in argv and argv[-len(tail):]==tail
               and '--property=UMask=0077' in argv)
        return CompletedProcess(argv,0 if valid else 1,'','unexpected service request')
    updates_staged=updates().json()['staged_package']
    monkeypatch.setattr(api.subprocess,'run', dispatcher)
    result=updates('/'+action,body)
    assert result.status_code==200
    assert result.json().get('started') and result.json().get('unit')=='temo-dashboard-update.service'
