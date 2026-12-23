"""Read-only Temo health summary. No packets, service changes or raw journal output."""
from collections import defaultdict
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import subprocess
import time


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def command(*args):
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, errors="replace",
                                env={"PATH":"/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL":"C"},
                                timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode and not (args[0] == "/usr/bin/systemctl" and result.stdout.strip()):
        return None
    return result.stdout.strip()


def lease_summary(text, now):
    owners = defaultdict(set)
    macs = set()
    expired = malformed = 0
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] == "duid" or (len(parts)>2 and ":" in parts[2]):
            continue
        try:
            if len(parts)<3 or not re.fullmatch("[0-9]{1,19}", parts[0]):
                raise ValueError
            expiry = int(parts[0])
            mac = parts[1].lower()
            if (not re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", mac)
                    or int(mac[:2],16)&1 or mac=="00:00:00:00:00:00" or expiry>2**63-1):
                raise ValueError
            address = IPv4Address(parts[2])
        except ValueError:
            malformed += 1
            continue
        if expiry and expiry<=now:
            expired += 1
            continue
        macs.add(mac)
        owners[address].add(mac)
    return dict(active_macs=len(macs), active_ips=len(owners),
                conflicting_ips=sum(len(rows)>1 for rows in owners.values()),
                expired=expired, malformed_v4=malformed)


def log_summary(text):
    lines = text.lower().splitlines()
    terms = {"database_busy": ("database is locked","sqlite_busy","database table is locked"),
             "lease_sync_errors": ("lease sync failed",),
             "lan_write_errors": ("lan usage drain failed",),
             "accounting_errors": ("durable accounting renewal failed","durable checkpoint failed"),
             "allow_save_errors": ("failed to register unmanaged device",),
             "pool_errors": ("no address available","no address range available","no free leases"),
             "dnsmasq_start_errors": ("failed to start temo-dnsmasq","failed to create listening socket")}
    for event in ("discover","request","offer","ack","nak","decline"):
        terms[event] = ("dhcp"+event+"(",)
    return {key:sum(any(term in line for term in patterns) for line in lines)
            for key,patterns in terms.items()}


def collect():
    units = ["temo-gateway.service","temo-dnsmasq.service","temo-routed-guard.service"]
    services = {name:command("/usr/bin/systemctl","is-active",name) for name in units}
    raw = read_text("/var/lib/temo/dnsmasq.leases")
    logs = command("/usr/bin/journalctl","--quiet","--no-pager","-o","cat","-n","10000",
                   "--since","15 minutes ago","-u",units[0],"-u",units[1])
    version = (read_text("/opt/temo/release.version") or "").strip()
    conf = read_text("/etc/temo/dnsmasq.conf")
    ranges = []
    if conf is not None:
        for row in conf.splitlines():
            if row.startswith("dhcp-range="):
                parts = row.split("=",1)[1].split(",")
                if parts[0].startswith("set:"):
                    parts = parts[1:]
                try:
                    first,last,mask = map(IPv4Address,parts[:3])
                    if first<=last:
                        ranges.append(dict(first=str(first), last=str(last), mask=str(mask),
                                           addresses=int(last)-int(first)+1))
                except ValueError:
                    continue
    return {"utc":datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "release":version if re.fullmatch(r"[a-zA-Z0-9.+-]{1,64}",version) else None,
            "services":services, "configured_ranges":ranges if conf is not None else None,
            "leases":lease_summary(raw,time.time()) if raw is not None else None,
            "recent_log_counts":log_summary(logs) if logs else None,
            "journal_window":"Up to 10000 lines from the last 15 minutes. Zero may mean no logging."}


if __name__=="__main__":
    print(json.dumps(collect(),indent=2))
