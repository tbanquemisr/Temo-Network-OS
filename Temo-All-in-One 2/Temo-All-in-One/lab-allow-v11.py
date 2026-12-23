"""Linux test VM only. Run with unshare -n and a fresh loopback-only network."""
import asyncio
import os
import pathlib
import subprocess
import tempfile
import uuid

from test_clients_v11 import ALLOW, IP, MAC, PLAN, Plan, lab
from temo.durable_credit import KernelCredit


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
                    result = await c.post("/api/rogue/allow", json=ALLOW)
                    assert result.status_code == 200, result.text
                    async def refresh():
                        await gw._sync_dnsmasq_leases()
                        await gw._sync_static_hosts()
                        state = (await gw.service.snapshot_state())[MAC]
                        meter.reconcile({state["ip"]:MAC}, {MAC:state["blocked"]},
                                        {MAC:(state["temo_account_id"],state["temo_budget_bytes"])},
                                        {MAC:state["temo_device_id"]},{MAC:state["temo_policy"]})
                    await refresh()
                    assert reaches(), "authorized client failed to reach the isolated test endpoint"
                    meter.checkpoint()
                    usage = await db.get_usage(result.json()["id"])
                    assert usage["up_bytes"] > 0 and usage["down_bytes"] > 0, usage
                    await db.update_user(result.json()["user_id"], block_state="admin_off")
                    await refresh()
                    assert not reaches(), "administrative cut failed"
                    print("PASS: blocked before Allow, reachable after Allow, upstream and downstream metered, blocked again after administrative cut.",usage)
                finally:
                    meter.stop()
    finally:
        for ns in created:
            run("ip","netns","del",ns,check=False)


if __name__=="__main__":
    asyncio.run(test_path())
