"""Calendar boundaries, durable quota and pack billing with real SQLite."""
import asyncio
import calendar
import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from core import timeutil
from temo import plan_lifecycle
from test_clients_v11 import lab,MAC

ZONE=ZoneInfo("Africa/Cairo")
GB=1024**3


@pytest.mark.parametrize('year,month,reset,last,next_day',[
 (2027,2,29,28,29),(2027,2,30,28,30),(2027,2,31,28,31),
 (2028,2,30,29,30),(2028,2,31,29,31),(2027,4,31,30,31)])
def test_short_month_rolls_at_midnight_once(year,month,reset,last,next_day):
    now=dt.datetime(year,month,last,tzinfo=ZONE)
    start,end=timeutil.period_bounds(now,reset)
    assert start==now and end==dt.datetime(year,month+1,next_day,tzinfo=ZONE)
    assert timeutil.next_reset(now-dt.timedelta(seconds=1),reset)==now
    assert timeutil.is_reset_instant(now,reset)
    assert timeutil.days_remaining(now,reset)==next_day


def test_calendar_grid_invariant():
    # For each reset choice and every civil day in a four-year leap cycle.
    for y in range(2026,2030):
        for m in range(1,13):
            for d in range(1,calendar.monthrange(y,m)[1]+1):
                now=dt.datetime(y,m,d,12,tzinfo=ZONE)
                for reset in range(1,32):
                    lo,hi=timeutil.period_bounds(now,reset)
                    assert lo<=now<hi
                    assert timeutil.period_bounds(hi,reset)[0]==hi


async def period(gw,db,monkeypatch,when,reset=1):
    clock=[when]
    monkeypatch.setattr(gw.service,'_now',lambda:clock[0])
    b=await db.get_bundle()
    b.reset_day=reset
    b.period_type='renew_day'
    b.total_gb=10
    b.period_start=b.period_end=''
    await db.set_bundle(b)
    await gw.service.open_period()
    u=await db.create_user('home','fixed',10)
    d=await db.upsert_device(MAC,user_id=u.id)
    await gw.service.recompute_allowances()
    return clock,u,d


@pytest.mark.asyncio
async def test_end_month_preserves_new_credit_and_guests_between_ticks(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,2,27,tzinfo=ZONE),31)
        clock[0]+=dt.timedelta(days=1)
        await gw.service.ensure_period()
        await db.add_topup_user(u.id,3)
        guest=await db.create_user("visitor",guest=True)
        await gw.service.ensure_period()
        assert (await db.get_user(u.id)).topup_gb==3
        assert await db.get_user(guest.id) is not None
        assert (await db.get_bundle()).period_end=='2027-03-31'


@pytest.mark.asyncio
@pytest.mark.parametrize("operation",["seed","recompute","credit"])
async def test_first_operation_after_midnight_cannot_skip_reset(tmp_path,monkeypatch,operation):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,1,31,tzinfo=ZONE))
        await db.add_usage(d.id,'2027-01-31',GB,GB)
        await db.add_topup_user(u.id,4)
        clock[0]+=dt.timedelta(days=1)
        if operation=="seed":
            gw.cfg.bundle.reset_day=1
            await gw._seed_bundle_from_cfg()
        elif operation=="credit":
            await gw.service.top_up_user(u.id,1)
        else:
            await gw.service.recompute_allowances()
        await gw.service.ensure_period()
        assert (await db.get_bundle()).period_start=='2027-02-01'
        assert await db.get_period_usage_total()==0
        assert (await db.get_user(u.id)).topup_gb==(1 if operation=="credit" else 0)


@pytest.mark.asyncio
async def test_simultaneous_first_visits_do_not_repeat_rollover(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,1,31,tzinfo=ZONE))
        await plan_lifecycle.save(db,u.id,rollover='carry')
        await db.add_usage(d.id,'2027-01-31',GB,2*GB)
        clock[0]+=dt.timedelta(days=1)
        await asyncio.gather(*(gw.service.ensure_period() for _ in range(5)))
        assert await plan_lifecycle.load_carry(db,u.id)==7
        assert len(await db.conn.execute_fetchall("SELECT 1 FROM events WHERE message LIKE 'Rollover:%'"))==1


@pytest.mark.asyncio
async def test_carry_does_not_subtract_first_bytes_of_new_month(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,1,31,tzinfo=ZONE))
        await plan_lifecycle.save(db,u.id,rollover='carry')
        await db.add_usage(d.id,'2027-01-31',GB,2*GB)
        clock[0]+=dt.timedelta(days=1)
        await db.add_usage(d.id,'2027-02-01',GB,0)
        await gw.service.ensure_period()
        assert await plan_lifecycle.load_carry(db,u.id)==7
        assert await db.get_period_usage_total()==GB


@pytest.mark.asyncio
@pytest.mark.parametrize("scope",["all","user","device"])
async def test_pending_pack_draw_is_settled_at_close_excluding_new_day(tmp_path,monkeypatch,scope):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,1,31,tzinfo=ZONE))
        target={"all":None,"user":u.id,"device":d.id}[scope]
        pack=await gw.service.add_recharge_pack(4,target_type=scope,target_id=target)
        await db.add_usage(d.id,'2027-01-31',GB,0 if scope=="device" else 10*GB)
        clock[0]+=dt.timedelta(days=1)
        await db.add_usage(d.id,'2027-02-01',GB,0)
        await gw.service.ensure_period()
        assert (await db.get_recharge(pack.id)).remaining_gb==3
        await gw.service.sync_recharges()
        assert (await db.get_recharge(pack.id)).remaining_gb==(2 if scope=='device' else 3)


@pytest.mark.asyncio
async def test_partial_recurring_pack_keeps_original_renewal_size(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,1,31,tzinfo=ZONE))
        pack=await gw.service.add_recharge_pack(4,recurring=True,target_type='user',target_id=u.id)
        await db.add_usage(d.id,'2027-01-31',GB,10*GB)
        await gw.service.sync_recharges()
        clock[0]+=dt.timedelta(days=1)
        await gw.service.ensure_period()
        assert (await db.get_bundle()).allowances[u.id]==13
        await db.add_usage(d.id,'2027-02-01',GB,12*GB)
        await gw.service.sync_recharges()
        assert (await db.get_recharge(pack.id)).remaining_gb==4
        assert (await db.get_bundle()).allowances[u.id]==17


@pytest.mark.asyncio
async def test_free_rows_without_matching_usage_do_not_reduce_paid_device_bytes(tmp_path):
    async with lab(tmp_path) as (gw,db,_):
        d=await db.upsert_device(MAC)
        b=await db.get_bundle()
        b.period_start="2027-01-01"
        await db.set_bundle(b)
        async with db.write_scope():
            await db.conn.execute("INSERT INTO free_usage(device_id,date,up_bytes,down_bytes) VALUES (?,?,?,?)",
                                  (d.id,"2027-01-01",GB,0))
        await db.add_usage(d.id,"2027-01-02",2*GB,GB)
        assert await db.get_period_usage_total()==3*GB
        assert (await db.get_period_usage())[d.id]["up"]==2*GB


@pytest.mark.asyncio
async def test_multiple_period_readers_do_not_expire_new_month_pack(tmp_path,monkeypatch):
    async with lab(tmp_path) as (gw,db,_):
        clock,u,d=await period(gw,db,monkeypatch,dt.datetime(2027,1,31,tzinfo=ZONE))
        p=await gw.service.add_recharge_pack(4,target_type="user",target_id=u.id)
        await db.add_usage(d.id,'2027-01-31',GB,10*GB)
        clock[0]+=dt.timedelta(days=1)
        await db.add_usage(d.id,'2027-02-01',GB,3*GB)
        await gw.service.sync_recharges()
        await gw.service.ensure_period()
        assert (await db.get_recharge(p.id)).remaining_gb==3
        assert (await db.get_bundle()).period_start=='2027-02-01'
