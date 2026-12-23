"""Linux test VM only. Run with unshare -n and a fresh loopback-only network."""
import asyncio
import os
import pathlib
import subprocess
import tempfile
import uuid

from test_clients_v11 import IP, MAC, PLAN, Plan, lab
from temo.durable_credit import KernelCredit
from quota.shaping import TcShaper
from quota.engine import RogueHost


def run(*args, data=None, check=True):
    return subprocess.run(args, text=True, capture_output=True, check=check, input=data, timeout=10)


def execute(argv, data=None):
    p = run(*argv, data=data, check=False)
    return p.returncode, p.stdout or p.stderr


async def test_path():
    if (not __debug__ or os.geteuid() != 0 or
        os.stat("/proc/self/ns/net").st_ino == os.stat("/proc/1/ns/net").st_ino or
        len(run("ip", "-o", "link", "show").stdout.splitlines()) != 1):
        raise SystemExit("Run as root in a disposable VM using unshare -n")
    client, upstream = "temo-client-" + str(os.getpid()), "temo-up-" + str(os.getpid())
    created = []
    try:
        for ns, iface, local, address in ((client, "enp2s0", "10.10.0.1/23", IP+"/23"),
                                         (upstream, "enp1s0", "192.168.11.10/24", "192.168.11.1/24")):
            run("ip","netns","add",ns)
            created.append(ns)
            run("ip","link","add",iface,"type","veth","peer","name","peer0")
            run("ip","link","set","peer0","netns",ns)
            run("ip","addr","add",local,"dev",iface)
            run("ip","link","set",iface,"up")
            if ns == client:
                run("ip","-n",ns,"link","set","peer0","address",MAC)
            run("ip","-n",ns,"addr","add",address,"dev","peer0")
            run("ip","-n",ns,"link","set","peer0","up")
            run("ip","-n",ns,"link","set","lo","up")
        run("ip","-n",client,"route","add","default","via","10.10.0.1")
        run("ip","-n",upstream,"addr","add","198.51.100.5/32","dev","lo")
        run("ip","route","add","default","via","192.168.11.1")
        run("sysctl","-qw","net.ipv4.ip_forward=1")
        plan = Plan(PLAN)
        run("nft","-f","-",data=plan.guard())
        def reaches():
            return not run("ip","netns","exec",client,"ping","-c","1","-W","1","198.51.100.5",check=False).returncode
        with tempfile.TemporaryDirectory() as d:
            async with lab(pathlib.Path(d)) as (gw, db, c):
                meter = KernelCredit(db.path, ("10.10.0.0/23",), ("10.10.0.1",), execute,
                                     lambda batch:execute(["nft","-f","-"],"\n".join(batch)+"\n"))
                meter.start(uuid.uuid4().hex)
                try:
                    assert not reaches(), "unmanaged client passed"
                    gw.cfg.shaping.interface="enp2s0"
                    gw.cfg.shaping.client_subnet="10.10.0.0/23"
                    gw.shaper=TcShaper(gw.cfg)
                    if run("ip","link","show","ifb0",check=False).returncode:
                        run("ip","link","add","ifb0","type","ifb")
                    gw.shaper.start()
                    assert gw.shaper.available
                    url="/api/bundle/download-plan"
                    cfg=dict(enabled=True,allow_all_devices=True,daily_gb=.001,mode="fixed",
                             fixed_mbps=6,fallback_mbps=1)
                    assert (await c.post(url,json=cfg)).status_code==200
                    gw._rogues=[RogueHost(mac=MAC,ip=IP)]
                    await gw._register_shared_hosts()
                    dev=await db.get_device(mac=MAC)
                    async def refresh():
                        await gw._sync_dnsmasq_leases()
                        await gw._sync_static_hosts()
                        rows=await gw.service.snapshot_state()
                        shared=await gw._apply_allow_all(rows,{IP:MAC})
                        row=rows[MAC]
                        accounts={MAC:(row["temo_account_id"],row["temo_budget_bytes"])} if "temo_account_id" in row else {}
                        meter.reconcile({IP:MAC},{MAC:row["blocked"]},accounts,
                                        {MAC:dev.id},{MAC:row.get("temo_policy")} if accounts else {})
                        return shared
                    assert await refresh()
                    assert reaches()
                    meter.checkpoint()
                    usage=await db.get_usage(dev.id)
                    assert usage["up_bytes"]>0 and usage["down_bytes"]>0
                    assert sum((await db.get_period_usage_by_user())[dev.user_id].values())==usage["total_bytes"]
                    data=run("tc","class","show","dev","enp2s0").stdout
                    assert "ceil 6Mbit" in data,data
                    print("PASS shared admission at 6 Mbps, real upload and download counted for the device and its owner",usage)
                    await db.add_usage(dev.id,gw.service._now().date().isoformat(),1048576,1048576)
                    assert await refresh()
                    assert (await c.get(url)).json()["state"]=="fallback"
                    assert "ceil 1Mbit" in run("tc","class","show","dev","enp2s0").stdout
                    assert reaches()
                    await db.update_user(dev.user_id,block_state="admin_off")
                    assert await refresh()
                    assert not reaches()
                    await db.update_user(dev.user_id,block_state="ok")
                    assert await refresh()
                    assert reaches()
                    await db.add_mac_list("deny",[MAC])
                    assert await refresh()
                    assert not reaches()
                    await db.set_mac_list("deny",[])
                    assert await refresh()
                    assert reaches()
                    assert (await c.post(url,json=dict(cfg,allow_all_devices=False))).status_code==200
                    assert not await refresh()
                    assert not reaches()
                    print("PASS 1 Mbps fallback installed, administrative hold and blacklist enforced, closing shared access restores normal policy.")
                finally:
                    meter.stop()
    finally:
        for ns in created:
            run("ip","netns","del",ns,check=False)


if __name__=="__main__":
    asyncio.run(test_path())
