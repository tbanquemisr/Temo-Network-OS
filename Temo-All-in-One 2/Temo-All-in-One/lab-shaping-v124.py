"""Ubuntu VM only. Exercise link reset and high SQLite identifiers on a private LAN."""
import asyncio
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory

from quota.shaping import TcShaper
from test_clients_v11 import lab, MAC, IP
from test_shared_v123 import apply, prepare, ON


def cmd(*args):
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=12).stdout


async def run(mode):
    if (not __debug__ or os.geteuid()!=0 or
            os.stat('/proc/self/ns/net').st_ino == os.stat('/proc/1/ns/net').st_ino
            or len(cmd('ip','-o','link','show').splitlines()) != 1):
        raise RuntimeError('Requires a fresh, isolated Linux network namespace')
    multi = mode == 'multi'
    for name in (['lane','lanb'] if multi else ['lane']):
        cmd('ip','link','add',name,'type','dummy')
        cmd('ip','link','set',name,'up')
    cmd('ip','addr','add','10.10.0.1/23','dev','lane')
    if not Path('/sys/class/net/ifb0').exists():
        cmd('ip','link','add','ifb0','type','ifb')
    with TemporaryDirectory() as tmp:
        async with lab(Path(tmp)) as (gw,db,c):
            await prepare(gw,c,dict(ON,fixed_mbps=6))
            gw.cfg.shaping.interface='lane'
            gw.cfg.shaping.client_subnet='10.10.0.0/23'
            gw.shaper=TcShaper(gw.cfg)
            if multi:
                gw.shaper.routed_lans=(('lane','10.10.0.0/23'),('lanb','10.20.0.0/24'))
            gw.shaper.start()
            if mode=='high':
                await db.conn.execute("UPDATE sqlite_sequence SET seq=72000 WHERE name IN ('users','devices')")
                await db.conn.commit()
            dev=await db.upsert_device(MAC,quota_mode='disabled',limit_down_mbps=2)
            await db.upsert_lease(MAC,IP,24)
            assert not (await apply(gw))[MAC]['blocked'], 'shared permission not available'
            out='temoifbd0' if multi else 'lane'
            def classes():
                return cmd('tc','class','show','dev',out)
            assert 'ceil 6Mbit' in classes()
            if mode=='high':
                assert dev.id>65535 and 'ceil 2Mbit' in classes()
            else:
                if multi:
                    cmd('tc','filter','del','dev','lanb','egress','protocol','ip','pref','47001','flower')
                elif mode=='rate':
                    cmd('tc','class','change','dev',out,'parent','1:1','classid','1:100','htb','rate','20mbit','ceil','20mbit')
                else:
                    cmd('tc','qdisc','del','dev',out,'root')
                for retry in range(2):
                    state=await apply(gw)
                    actual=(any(line.startswith('class htb 1:100 ') and 'ceil 6Mbit' in line for line in classes().splitlines()) and (not multi or
                            'temoifbd0' in cmd('tc','-j','filter','show','dev','lanb','egress')))
                    assert actual or state[MAC]['blocked'], 'admitted without the configured download limit'
                assert actual and not state[MAC]['blocked']
            print('PASS',mode,'actual tc classes, metered shared admission and per-device cap')


if __name__=='__main__':
    import sys
    asyncio.run(run(sys.argv[1]))
