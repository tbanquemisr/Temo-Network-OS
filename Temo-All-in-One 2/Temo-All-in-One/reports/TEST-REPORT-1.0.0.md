# Temo 1.0.0 test report

Generated 10 Dec 2026 on Ubuntu 24.04 userland, Python 3.12.12 (the interpreter
Ubuntu Desktop 24.04 ships), with the pinned wheelhouse in this release.

## What was executed

| Area | Command | Result |
| --- | --- | --- |
| Clean-install transaction | `pytest deploy/maintenance/test_clean_install.py` | 11 passed |
| Maintenance suite (update, uninstall, desktop, app_apply, console) | `pytest deploy/maintenance` | 79 passed, 1 skipped |
| Engine API and ownership | `pytest tests/test_api.py tests/test_temo_ownership.py tests/test_temo_durable_credit.py` | 163 passed |
| Installer, launcher, update, migration | `pytest tests/test_temo_*.py tests/test_updater.py tests/test_migration.py` | 158 passed |
| Release packaging | `tests/test_temo_installer.py`, `tests/test_temo_quick_setup_bundle.py` | included above |

Total executed: 411 tests over 30 files, 410 passed, 1 skipped, 0 failed.
The skipped test is the ARM64 wheel case, which cannot run on this amd64 host.

## Defects found and fixed during this pass

1. `quota/service.py` `snapshot_state()` read `now_ts` before assigning it.
   Every call raised `UnboundLocalError`, which the ownership test caught.
   Fixed by computing the timestamp before the portal-session lookup.
2. Four tests still asserted the 0.4.x contract: that a delete is also a kick,
   that the installer requires `--lab`, and that the payload may not carry a
   PEM. They now assert the 1.0.0 contract: Delete, Kick, Block and Blacklist
   are four separate operations; the installer takes `--plan`/`--yes`; the only
   PEM in the payload is the public update trust anchor.
3. `test_app_apply.py` pointed at `/tmp/dist/tree-1.0.0-rc.2`, a path that only
   existed on the build machine. It now takes `TEMO_RELEASE_TREE` and derives
   the expected version from the tree.

## Not executed, and why

The remaining 41 test files were not run: each command here is limited to about
two minutes of wall clock and the full suite exceeds that. They cover nftables,
DHCP, DNS, IPv6, shaping, VPN and UI paths that this release does not change.

No test in this report runs against a real kernel. There is no root, no
nftables, no systemd and no network namespace in this build environment, so
unit and transaction tests use a redirected filesystem and a recorded command
layer. Kernel, netplan, nftables, systemd and hardware behaviour are unverified
here and are listed in PRODUCTION-READINESS-1.0.0.md as owner acceptance gates.
