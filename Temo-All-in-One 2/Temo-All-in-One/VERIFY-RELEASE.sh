#!/bin/bash
# Local convenience wrapper; original publisher launcher is unmodified.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --verify-only ) ]]; then
  echo 'Usage: bash START-Temo.sh [--verify-only]' >&2; exit 2
fi
for tool in openssl sha256sum; do command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; }; done
cd release
sha256sum --check --strict <<'SUMS'
29bd5018bc58495306e0e6f04ce35bcb84964794f1ba577f5288dd02c0a90aa8  Temo-Quick-Setup.sh
711765c5a6a8934f67922d7b4548d831d85a68e278f5c748054e44284f2107c9  Temo-Quick-Setup.sh.sig
e34a02c294ca0243137092cce71f8cc9273165675dd8236b1d0fdab2dbe31c22  Temo-Release-Public.pem
SUMS
fingerprint=$(openssl pkey -pubin -in Temo-Release-Public.pem -outform DER | sha256sum | cut -d' ' -f1)
[[ "$fingerprint" == 38edc2e30e8ae41f376190b1274ce1c9f7a15f909125ce1df05a3b24aeec3d42 ]] || { echo 'Key mismatch.' >&2; exit 1; }
openssl pkeyutl -verify -pubin -inkey Temo-Release-Public.pem -rawin -in Temo-Quick-Setup.sh -sigfile Temo-Quick-Setup.sh.sig
printf 'Lab key fingerprint (DER SHA-256): %s\n' "$fingerprint"
echo 'Verification only. No changes made.'
