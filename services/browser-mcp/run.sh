#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
: "${PREFIX:?Termux required}"
export BROWSER_MCP_SOCKET="${BROWSER_MCP_SOCKET:-$PWD/state/browser.sock}"
export HOME="$PWD/state" TMPDIR="$PWD/state" XDG_RUNTIME_DIR="$PWD/state"
export XDG_CACHE_HOME="$HOME/cache" XDG_CONFIG_HOME="$HOME/config"
export XDG_DATA_DIRS="$PWD/runtime$PREFIX/share:$PREFIX/share"
export PLAYWRIGHT_BROWSERS_PATH="$HOME"
export BROWSER_MCP_EXECUTABLE="$PWD/runtime$PREFIX/lib/chromium/headless_shell"
export LD_LIBRARY_PATH="$PWD/runtime$PREFIX/lib:$PREFIX/lib"
[[ -x "$BROWSER_MCP_EXECUTABLE" ]]
if [[ "${1:-}" == --socket ]]; then
  exec 9>"$BROWSER_MCP_SOCKET.lock"
  flock -n 9
fi
ulimit -c 0
unset LD_PRELOAD
exec nice -n 8 "$PREFIX/bin/node" server.mjs "$@"
