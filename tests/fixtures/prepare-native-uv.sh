#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# -ne 1 || "$1" != /* ]]; then
  echo "Select an absolute, fresh native fixture directory." >&2
  exit 2
fi
fixtures="$1"
command -v openssl >/dev/null
mkdir -m 700 "$fixtures"
fetch() {
  curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize "$2" --output "$fixtures/$1" "$3"
}
uv_release=https://github.com/astral-sh/uv/releases/download
python_release=https://github.com/astral-sh/python-build-standalone/releases/download
fetch uv.tar.gz 17687260 "$uv_release/0.13.14/uv-x86_64-unknown-linux-gnu.tar.gz"
# The uv that v1.0.0b7 bootstraps and the published Site Ops setup use.
fetch uv-previous.tar.gz 19827214 "$uv_release/0.12.20/uv-x86_64-unknown-linux-gnu.tar.gz"
fetch cpython.tar.gz 36872459 \
  "$python_release/20261201/cpython-3.14.10%2B20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
# The patch release a rerun moves a 3.11 installation to.
fetch cpython-moved.tar.gz 30822444 \
  "$python_release/20261201/cpython-3.11.18%2B20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
# The runtime that v1.0.0b7 bootstraps installed, for existing installation coverage.
fetch cpython-previous.tar.gz 30778566 \
  "$python_release/20260924/cpython-3.11.16%2B20260924-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
# The CPython 3.10 release that uv 0.12.20 installs, which a v1.0.0b7 bootstrap installation can be bound to.
fetch cpython-end-of-life.tar.gz 29303875 \
  "$python_release/20260924/cpython-3.10.21%2B20260924-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
# The runtime the published Site Ops setup installs.
fetch cpython-published.tar.gz 36237838 \
  "$python_release/20260924/cpython-3.14.7%2B20260924-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
printf '%s  %s\n' \
  7102a7a85acbd33cd847451ead0b1e955ce28029e17ddb6bcc2bbc35f8fa2595 "$fixtures/uv.tar.gz" \
  6590717592ace991ff83a63fef799e3ad9d33ecc8f96c5d6bdd732496e79337f "$fixtures/uv-previous.tar.gz" \
  5fb0ad8fb10728de5e0edc7d70b816263cbeed6760cea9d0bcd9846fd2039589 "$fixtures/cpython.tar.gz" \
  7fd4150a294393de06f419a5b4f4b76ade73ca6f8e976efc3363e7fe5a2044b2 "$fixtures/cpython-moved.tar.gz" \
  68c6739376b65258dee5058ccf6777232fe38d31a578965ae8bda327ec7da3a8 "$fixtures/cpython-previous.tar.gz" \
  d2aca34b88f07ca8de6b08c65ca87b67cb4f94dbfca55c74aceadbeea1890712 "$fixtures/cpython-end-of-life.tar.gz" \
  bd0d0568ccded07bbf1c87727230dc5dd0187e706a87da23c4de78388a229b78 "$fixtures/cpython-published.tar.gz" |
  sha256sum --check --status
for name in native native-previous; do mkdir -m 700 "$fixtures/$name"; done
tar -xzf "$fixtures/uv.tar.gz" -C "$fixtures/native" --strip-components=1 \
  uv-x86_64-unknown-linux-gnu/uv
tar -xzf "$fixtures/uv-previous.tar.gz" -C "$fixtures/native-previous" --strip-components=1 \
  uv-x86_64-unknown-linux-gnu/uv
