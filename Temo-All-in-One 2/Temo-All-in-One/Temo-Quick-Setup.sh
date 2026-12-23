#!/bin/bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --verify-only ) ]]; then echo "Usage: bash Temo-Quick-Setup.sh [--verify-only]" >&2; exit 2; fi
sha256sum --check --strict --quiet LOCAL-SHA256SUMS
bash VERIFY-RELEASE.sh --verify-only
# Check signed payload identity and every supported upgrade before reporting success.
/usr/bin/python3 -I -B -c 'import sys; sys.path.insert(0,sys.argv[1]); import easy_setup; easy_setup.local_maintenance(None)' "$PWD"
printf 'Local build key (NOT Instinct publisher): '; openssl pkey -pubin -in local-release/local-build-public.pem -outform DER | sha256sum
if [[ ${1:-} == --verify-only ]]; then exit 0; fi
if [[ $# -ne 0 || $EUID -eq 0 || ! -t 0 || -n ${SSH_CONNECTION:-} || -n ${SSH_TTY:-} ]]; then echo 'Use the local Ubuntu Terminal as a normal user.'; exit 2; fi
if [[ $(uname -m) != x86_64 ]] || ! grep -qx 'ID=ubuntu' /etc/os-release || ! grep -Eq '^VERSION_ID="?24\.04"?$' /etc/os-release; then echo 'Ubuntu 24.04 amd64 required.'; exit 2; fi
printf '\nTemo13.3 is a locally signed LAB build. The verified Xray release is included. Ubuntu packages may require Internet access. Existing publisher updates are NOT supported until publisher signs a bridge for this build.\n1. Accept local LAB build\n0. Exit\n'; read -r answer; [[ $answer == 1 ]] || exit 0
exec /usr/bin/python3 -I -c 'import sys,runpy; sys.path.insert(0,sys.argv[1]); runpy.run_path(sys.argv[1]+"/easy_setup.py",run_name="__main__")' "$PWD"
