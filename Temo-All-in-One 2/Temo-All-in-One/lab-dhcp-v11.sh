#!/usr/bin/env bash
# Run in a disposable Linux VM. All traffic stays on a private Linux bridge in fresh netns.
set -euo pipefail
if [[ $(id -u) != 0 || -z ${PYTHONPATH:-} ]]; then
  echo 'Requires a disposable test VM, root and PYTHONPATH set to the extracted app.' >&2
  exit 2
fi
if [[ ${1:-} != --inside ]]; then exec unshare --net -- bash "$0" --inside; fi
[[ "$(ip -o link show | wc -l)" -eq 1 && $(ip -o link show lo) == *lo:* ]] || { echo "Expected isolated network"; exit 1; }
cd "$(dirname "$0")"
tmp=$(mktemp -d)
chmod 755 "$tmp"
ns=temo-test-$$
daemon=
cleanup() {
  if [[ -n "$daemon" ]]; then kill "$daemon" 2>/dev/null || :; wait "$daemon" || :; fi
  ip netns del "$ns" 2>/dev/null || :
  rm -rf -- "$tmp"
}
trap cleanup EXIT
ip link set lo up
ip netns add "$ns"
# Model an access point in transparent bridge mode, without a second DHCP server.
ip link add enp2s0 type veth peer name uplink
ip link add radio type veth peer name testclient
ip link add br-ap type bridge
for link in uplink radio; do
  ip link set "$link" master br-ap
  ip link set "$link" up
done
ip link set br-ap up
ip link set testclient netns "$ns"
ip addr add 10.10.0.1/23 dev enp2s0
ip link set enp2s0 up
ip netns exec "$ns" ip link set lo up
python3 -B - "$tmp" <<'PY'
from pathlib import Path
import sys
from test_clients_v11 import config, PLAN, MAC, IP
from temo.routed import Plan
from run import _make_dns_manager
tmp=Path(sys.argv[1])
cfg=config(tmp)
mgr=_make_dns_manager(cfg)
assert mgr.apply([],[],[],{},{MAC:IP})
(tmp/'dns.conf').write_text(Plan(PLAN).dnsmasq()+f'conf-dir={mgr.conf_dir},*.conf\n')
PY
cat > "$tmp/hook" <<'EOF'
#!/bin/sh
case "$1" in bound|renew) echo "$ip $router $dns $subnet" > "$result";; esac
EOF
chmod 755 "$tmp/hook"
dnsmasq --test --conf-file="$tmp/dns.conf"
start_server() {
  dnsmasq --keep-in-foreground --conf-file="$tmp/dns.conf" --dhcp-leasefile="$tmp/dnsmasq.leases" --pid-file="$tmp/dns.pid" --log-facility=- >"$tmp/server.log" 2>&1 &
  daemon=$!
  for i in {1..50}; do if ss -lun | grep -q ':67 '; then return; fi; sleep 0.1; done
  cat "$tmp/server.log"; exit 1
}
request() {
  ip netns exec "$ns" ip link set testclient down
  ip netns exec "$ns" ip link set testclient address "$1"
  ip netns exec "$ns" ip link set testclient up
  rm -f "$tmp/result"
  if ! ip netns exec "$ns" env result="$tmp/result" busybox udhcpc -B -n -q -f -t 4 -T 2 -i testclient -s "$tmp/hook" >"$tmp/client.log" 2>&1; then
    cat "$tmp/client.log" "$tmp/server.log"; exit 1
  fi
  read -r address router dns subnet < "$tmp/result"
  echo "$1 -> $address gateway=$router DNS=$dns mask=$subnet"
  [[ $router == 10.10.0.1 && $dns == 10.10.0.1 && $subnet == 255.255.254.0 ]]
}
start_server
request 30:42:40:11:22:33
first=$address
request c4:27:28:11:22:33
[[ $address == 10.10.0.12 ]]
request 30:42:40:11:22:35
[[ $address != "$first" ]]
kill "$daemon"; wait "$daemon" || :; daemon=
start_server
request 30:42:40:11:22:33
[[ $address == "$first" ]]
python3 -B - "$tmp" <<'PY'
import asyncio,ipaddress,sys
from pathlib import Path
from test_clients_v11 import config, Gateway, MAC, IP
async def check():
    tmp=Path(sys.argv[1])
    gw=Gateway(config(tmp))
    await gw.database.connect()
    try:
        await gw.service.open_period()
        await gw._sync_dnsmasq_leases()
        leases=await gw.database.list_leases()
        assert len(leases)==3 and len({l.ip for l in leases})==3, leases
        assert await gw.database.get_ip_for_mac(MAC)==IP
        for lease in leases:
            if lease.mac != MAC:
                addr=ipaddress.IPv4Address(lease.ip)
                assert ipaddress.IPv4Address("10.10.0.100")<=addr<=ipaddress.IPv4Address("10.10.1.254")
            assert await gw.database.get_device(mac=lease.mac)
        print("PASS: two dynamic clients, one reservation, reacquisition after restart, DB bindings.")
    finally: await gw.database.close()
asyncio.run(check())
PY
