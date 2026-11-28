#!/bin/sh
# Inside the dedicated Debian guest with its app bound at /srv/studioos.
set -eu
test "${PD_CONTAINER:-}" = studioos
test -f /etc/debian_version
APP=/srv/studioos
umask 077
mkdir -p "$APP/config" "$APP/data" "$APP/cache/tiktoken" "$APP/releases"
export https_proxy="${STUDIOOS_BUILD_PROXY:-http://127.0.0.1:17890}"
export http_proxy="$https_proxy"
export no_proxy=127.0.0.1,localhost,192.168.2.1
export PIP_DISABLE_PIP_VERSION_CHECK=1
test -f "$APP/requirements.lock.txt"
if [ ! -x "$APP/venv/bin/python" ]; then
    python3 -m venv "$APP/venv"
fi
"$APP/venv/bin/python" -m pip install --only-binary=:all: -r "$APP/requirements.lock.txt"
"$APP/venv/bin/python" -m pip check
export TIKTOKEN_CACHE_DIR="$APP/cache/tiktoken"
"$APP/venv/bin/python" -c 'import tiktoken; print("tokenizer ready:", len(tiktoken.get_encoding("o200k_base").encode("StudioOS")))'
"$APP/venv/bin/python" -c 'import pandas, pypdfium2, pypdf, PIL, cryptography; print("document dependencies ready")'
