"""The saved signature alone is not proof of a working shared limit."""
from unittest.mock import Mock
import pytest
from quota.shaping import TcShaper
from test_clients_v11 import config
from test_qos_scope import shaper

LIVE='class htb 1:100 parent 1:1 rate 6Mbit ceil 6Mbit burst 9000b\nclass htb 1:2 parent 1:100 rate 125Kbit ceil 6Mbit burst 9000b\n'

def fake(tmp_path):
    cfg=config(tmp_path)
    cfg.shaping.interface='lane'
    tc=TcShaper(cfg,lambda *args:(0,'[]'))
    tc._apply=Mock(return_value=True)
    tc._teardown=Mock()
    tc._run_command=Mock(return_value=(0,LIVE))
    return tc


@pytest.mark.parametrize("missing",["",LIVE.replace("6Mbit","20Mbit"),LIVE.replace('parent 1:100','parent 1:1')])
def test_cache_must_repair_missing_or_changed_tree(tmp_path,missing):
    tc=fake(tmp_path)
    for _ in range(2): tc.update_state([],True,50,0,download_cap=6)
    assert tc.applied and tc._apply.call_count==1
    tc._run_command.return_value=(0,missing)
    tc.update_state([],True,50,0,download_cap=6)
    assert tc._apply.call_count==2
    assert not tc.applied
    tc._run_command.return_value=(0,LIVE)
    tc.update_state([],True,50,0,download_cap=6)
    assert tc.applied


def test_read_error_never_reports_success_or_removes_live_tree(tmp_path):
    tc=fake(tmp_path)
    tc.update_state([],True,50,0,download_cap=6)
    tc._teardown.reset_mock()
    tc._run_command.return_value=(124,'command timed out')
    tc.update_state([],True,50,0,download_cap=6)
    assert not tc.applied
    tc._teardown.assert_not_called()
    tc._run_command.return_value=(0,LIVE)
    tc.update_state([],True,50,0,download_cap=6)
    assert tc.applied


@pytest.mark.parametrize('target,text',[(0.008,'8Kbit'),(1.625,'1625Kbit'),(6,'6Mbit'),(1000,'1Gbit')])
def test_real_tc_units(tmp_path,target,text):
    tc=fake(tmp_path)
    tc._run_command.return_value=(0,LIVE.replace('6Mbit',text))
    tc.update_state([],True,5000,0,download_cap=target)
    assert tc.applied


@pytest.mark.parametrize("high",[32001,32767,32768,65536,2**63-1])
def test_user_and_device_numbers_fit_disjoint_htb_handles(high):
    rows=[dict(ip=f'10.10.0.{n}',user_id=i,device_id=i,down=2) for n,i in enumerate([1,2,high],11)]
    tree=shaper(rows)
    cmds=tree._tree_cmds("lane",6,"dst")
    classes=[a[a.index('classid')+1] for a in cmds if 'classid' in a]
    minor=[int(x.split(':')[1],16) for x in classes]
    assert len(set(minor))==len(minor)
    assert all(0<i<0xffff for i in minor)
    assert len([x for x in minor if 0x300<x<0x8000])==3
    assert len([x for x in minor if 0x8000<x<0xffff])==3


@pytest.mark.parametrize("target,output,ok",[(5.951,"6Mbit",False),(1.62591,"1625Kbit",True),
                                             (1000.996,"1Gbit",True),(0.00812,"8120bit",True)])
def test_tc_truncates_instead_of_rounding(tmp_path, target, output, ok):
    tc=fake(tmp_path)
    tc._run_command.return_value=(0,LIVE.replace('6Mbit',output))
    tc.update_state([],True,5000,0,download_cap=target)
    assert tc.applied is ok
