# Temo 1.0.0 production readiness

## Delivered and verified here

- Standalone clean installer for Ubuntu Desktop or Server 24.04 LTS, carrying
  the engine, the pinned cp312 wheelhouse and the systemd units.
- A clean-install transaction that backs up before it removes, keeps customer
  data, removes the old application, units and firewall tables, restores
  NetworkManager and Ubuntu's own netplan, installs the new engine, activates
  the network and verifies the result.
- One menu, thirteen entries, with the replacement path as entry 1.
- One signed update package, for the installed baseline 0.4.0-rc-deploy.3
  (484e2593). The 0.4.2 and 0.4.3 packages were built and then dropped from
  this delivery.
- Release trust anchor carried inside the installer at
  `/opt/temo/update-public.pem`, so the installed system trusts the key that
  signed its own release.
- 411 tests executed, 410 passed, 1 skipped, 0 failed.

## Signing status: read this before installing

Every artifact here is signed with the **lab** key generated for this build:

    public half: dist/Temo-Release-Public.pem
    sha256 of the public key (DER): 38edc2e30e8ae41f376190b1274ce1c9f7a15f909125ce1df05a3b24aeec3d42

The publisher private key is not in this environment. To produce the delivery
signed by the owner's key, run one command where that key lives:

    ./deploy/build-release.sh --key /secure/temo-publisher.pem \
        --out /secure/dist --wheelhouse /path/to/wheels/amd64

It rebuilds the installer, the launcher and the update packages, re-signs all
of them, verifies each signature and writes SHA256SUMS. Nothing else changes:
the embedded trust anchor becomes the publisher public key automatically.

## Engine work carried over from rc.2

The engine in this release is the rc.2 engine with one fix (`now_ts` ordering in
`quota/service.py snapshot_state()`). No other engine behaviour changed, so the
release gates rc.2 left open stay open: **G16** security and privilege
separation (the web process still runs as root; no `User=` in
`temo-gateway.service`), **G17** real sing-box/Xray VPN and sustained shaping,
and **G28** weighted multi-WAN on real links. **G20**, **G21** and **G22** are
partially addressed by the clean-install work (verified backup before removal,
signed update package built and verified, uninstall restores NetworkManager and
Ubuntu's netplan) but none of them has been executed on a box. They are named
one by one in KNOWN-LIMITATIONS-1.0.0-AR.md.

## Owner acceptance gates (cannot be closed here)

1. Clean installation on the Mini PC from the signed launcher, on a machine
   that still runs 0.4.0-rc-deploy.3.
2. Removal and restore: after the uninstall, the machine must come back on
   Ubuntu's own networking and the desktop must still log in.
3. Startup after reboot: gateway, DHCP, dashboard and the routed guard active
   with no manual step.
4. Recovery: interrupt the network confirmation window and confirm the previous
   network returns.
5. Future upgrade: apply a signed update package to the 1.0.0 install and
   confirm data and credentials survive.
6. Signature verification on the target machine with the publisher public key.

## Honest limits

- No kernel, nftables, systemd or netplan execution happened in this build
  environment. Those paths are written, reviewed and unit-tested, not run.
- The engine requires systemd-networkd. On Ubuntu Desktop the installer keeps
  the desktop and the GUI, backs up the NetworkManager profiles and netplan
  files, and switches networking to networkd; Wi-Fi and other NetworkManager
  connections are paused while Temo runs. Menu 4 and the uninstall both put
  NetworkManager back.
- The 1.0.0 engine migrates a 0.4.x database in place on first start
  (`CREATE TABLE IF NOT EXISTS` plus column migrations in `quota/db.py`).
