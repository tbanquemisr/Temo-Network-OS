"""Run as root only in a fresh private Linux network namespace."""
import errno
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import yaml
from test_console_v125 import case,LAN,CIDR
from test_clients_v11 import PLAN,MAC,Plan
from temo import lan_recovery as lr


def ip(*args):
    subprocess.run(['ip',*args],check=True)


def run():
    if os.geteuid()!=0 or os.stat('/proc/self/ns/net').st_ino==os.stat('/proc/1/ns/net').st_ino or [x["ifname"] for x in lr.interfaces()]!=['lo']:
        raise RuntimeError("Use unshare -n with a fresh private loopback only")
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        case(root)
        ip('link','set','lo','up')
        ip('link','add',LAN,'type','veth','peer','name','disconnected')
        ip('link','set',LAN,'address',MAC)
        target=('10.10.0.1',8080)
        with socket.socket() as sock:
            try: sock.bind(target)
            except OSError as exc: assert exc.errno==errno.EADDRNOTAVAIL
            else: raise AssertionError("Unexpected bind before recovery")
        assert lr.restore(root)==(LAN,CIDR,False)
        assert lr.restore(root)==(LAN,CIDR,False)
        with lr.reserve_dashboard(Plan(PLAN),*target) as server:
            assert server.getsockname()==target
            with socket.create_connection(target,timeout=2):
                conn,_=server.accept()
                conn.close()
            try: lr.reserve_dashboard(Plan(PLAN),*target)
            except OSError as exc: assert exc.errno==errno.EADDRINUSE
            else: raise AssertionError("Duplicate bind")
            ip('-4','addr','del',CIDR,'dev',LAN)
            assert lr.restore(root)==(LAN,CIDR,False)
            ip('link','set','disconnected','up')
            assert lr.restore(root)==(LAN,CIDR,True)
            with socket.create_connection(target,timeout=2):
                conn,_=server.accept()
                conn.close()
        print('PASS missing IP, exact bind, duplicate port, repair after loss and cable reconnect')
        config=root/lr.NETPLAN
        config.write_text(yaml.safe_dump(Plan(PLAN).netplan()))
        config.chmod(0o600)
        subprocess.run(['netplan','generate','--root-dir',str(root)],check=True)
        generated=(root/'run/systemd/network/10-netplan-enp2s0.network').read_text()
        assert 'ConfigureWithoutCarrier=yes' in generated or 'ConfigureWithoutCarrier=true' in generated,generated
        print('PASS netplan networkd ConfigureWithoutCarrier for physical LAN')


if __name__=='__main__': run()
