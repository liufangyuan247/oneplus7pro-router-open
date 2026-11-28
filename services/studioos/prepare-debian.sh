#!/bin/sh
# Run inside the dedicated studioos Debian guest, never in the Termux host.
set -eu
test "${PD_CONTAINER:-}" = studioos
test -f /etc/debian_version
export DEBIAN_FRONTEND=noninteractive
export http_proxy="${STUDIOOS_BUILD_PROXY:-http://127.0.0.1:17890}"
export https_proxy="$http_proxy"
apt-get update
apt-get install -y --no-install-recommends python3 python3-venv git nodejs pandoc libarchive-tools libreoffice-writer ca-certificates
python3 --version
git --version
node --version
pandoc --version | head -1
