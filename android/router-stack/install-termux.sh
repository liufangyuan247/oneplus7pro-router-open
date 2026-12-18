#!/data/data/com.termux/files/usr/bin/sh
set -eu

# ISOLATED_RELEASE_FIRST_INSTALL_ONLY
# Existing managed services must never be replaced by this whole-stack bootstrap.
for managed_service in rclone qbittorrent openlist mihomo cpa cpa-usage-keeper aria2 caddy adguardhome router-admin samba pairdrop searxng browser-mcp; do
  if [ -e "/data/local/router-releases/$managed_service/current" ] || [ -L "/data/local/router-releases/$managed_service/current" ]; then
    echo 'This router has isolated service releases; the original whole-stack installer is disabled.' >&2
    exit 1
  fi
done

PREFIX=/data/data/com.termux/files/usr
HOME=/data/data/com.termux/files/home
STACK="$HOME/router-stack"
DATA="$HOME/router-data"
SERVICES="$STACK/services"
GUARD="$STACK/bin/termux-service-guard"

export PREFIX HOME PATH="$PREFIX/bin:$PREFIX/bin/applets"
export TMPDIR="$PREFIX/tmp"
umask 077

mkdir -p "$STACK/bin" "$STACK/www/ariang" "$SERVICES" \
  "$DATA/downloads" "$DATA/openlist" "$DATA/aria2" \
  "$DATA/qbittorrent/qBittorrent/config" "$DATA/caddy"

[ -s "$HOME/.stage/termux-service-guard" ] || {
  echo 'missing staged termux-service-guard' >&2
  exit 1
}
cp "$HOME/.stage/termux-service-guard" "$GUARD.new"
chmod 700 "$GUARD.new"
mv "$GUARD.new" "$GUARD"

ARIA_CONF="$DATA/aria2/aria2.conf"
ARIA_SECRET=$(sed -n 's/^rpc-secret=//p' "$ARIA_CONF" 2>/dev/null | head -n 1 || true)
[ -n "$ARIA_SECRET" ] || ARIA_SECRET=$(openssl rand -hex 32)
ARIA_SECRET_B64=$(printf '%s' "$ARIA_SECRET" | base64 | tr -d '\r\n')

# Keep web credentials private and stable across reinstall/upgrade operations.
mkdir -p "$DATA/security"
chmod 700 "$DATA/security"
UI_ENV="$DATA/security/web-ui.env"
if [ ! -s "$UI_ENV" ]; then
  UI_PASSWORD=$(openssl rand -hex 24)
  UI_PASSWORD_HASH=$(printf '%s\n' "$UI_PASSWORD" | caddy hash-password --bcrypt-cost 12)
  printf "OP7_UI_USER='admin'\nOP7_UI_PASSWORD='%s'\nOP7_UI_PASSWORD_HASH='%s'\n" \
    "$UI_PASSWORD" "$UI_PASSWORD_HASH" > "$UI_ENV"
  chmod 600 "$UI_ENV"
fi
. "$UI_ENV"

# Google Public DNS is unreliable on this uplink. Keep Termux-native package
# tools and daemons on the same reachable resolvers used by router dnsmasq.
cat > "$PREFIX/etc/resolv.conf" <<'EOF'
nameserver 127.0.0.1
nameserver ::1
EOF

# AriaNg is staged by the desktop deployment script.
if [ -f "$HOME/.stage/AriaNg-1.3.14-AllInOne.zip" ]; then
  unzip -oq "$HOME/.stage/AriaNg-1.3.14-AllInOne.zip" -d "$STACK/www/ariang"
fi

if [ ! -f "$DATA/aria2/aria2.session" ]; then
  : > "$DATA/aria2/aria2.session"
fi

if [ ! -f "$ARIA_CONF" ]; then
  cat > "$ARIA_CONF" <<EOF
dir=$DATA/downloads
continue=true
file-allocation=none
max-connection-per-server=8
min-split-size=20M
split=8
disk-cache=128M
enable-rpc=true
rpc-listen-all=false
rpc-listen-port=6800
rpc-allow-origin-all=false
input-file=$DATA/aria2/aria2.session
save-session=$DATA/aria2/aria2.session
save-session-interval=60
auto-save-interval=60
save-not-found=true
max-tries=0
retry-wait=10
bt-save-metadata=true
bt-enable-lpd=false
enable-dht=true
enable-dht6=false
enable-peer-exchange=true
seed-time=0
log=-
log-level=notice
console-log-level=notice
EOF
fi

if ! grep -q '^rpc-secret=.' "$ARIA_CONF"; then
  sed '/^rpc-secret=/d' "$ARIA_CONF" > "$ARIA_CONF.auth-new"
  printf '\nrpc-secret=%s\n' "$ARIA_SECRET" >> "$ARIA_CONF.auth-new"
  chmod 600 "$ARIA_CONF.auth-new"
  mv "$ARIA_CONF.auth-new" "$ARIA_CONF"
fi
chmod 600 "$ARIA_CONF"

# AriaNg changes global aria2 options through RPC. aria2 normally keeps those
# changes only in memory, so mirror changed runtime options back to the
# persistent config without imposing our own values. Connection-critical RPC
# settings remain owned by the stack so the management endpoint cannot be
# accidentally disconnected.
cat > "$STACK/bin/aria2-config-sync" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
set -eu

PREFIX=/data/data/com.termux/files/usr
HOME=/data/data/com.termux/files/home
CONF="$HOME/router-data/aria2/aria2.conf"
STATE="$HOME/router-data/aria2/runtime-options.json"
TMP="$HOME/router-data/aria2/.aria2.conf.sync.$$"
PATH="$PREFIX/bin"

cleanup() {
  rm -f "$TMP"
}
trap cleanup EXIT
trap 'exit 0' HUP INT TERM

secret=$(sed -n 's/^rpc-secret=//p' "$CONF" | head -n 1)
auth=
[ -n "$secret" ] && auth="\"token:$secret\""

fetch_options() {
  curl -fsS --max-time 5 \
    -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":\"persist\",\"method\":\"aria2.getGlobalOption\",\"params\":[$auth]}" \
    http://127.0.0.1:6800/jsonrpc | jq -c '.result // empty'
}

set_config_value() {
  key="$1"
  value="$2"
  awk -v key="$key" -v value="$value" '
    BEGIN { prefix = key "="; found = 0 }
    index($0, prefix) == 1 {
      if (!found) print prefix value
      found = 1
      next
    }
    { print }
    END { if (!found) print prefix value }
  ' "$CONF" > "$TMP"
  chmod 600 "$TMP"
  mv "$TMP" "$CONF"
}

while :; do
  current=$(fetch_options 2>/dev/null || true)
  if [ -z "$current" ]; then
    sleep 15
    continue
  fi

  # The first observation is only a baseline. This is important for defaults:
  # an option absent from aria2.conf stays absent until the user changes it.
  if [ ! -s "$STATE" ]; then
    printf '%s\n' "$current" > "$STATE.new"
    chmod 600 "$STATE.new"
    mv "$STATE.new" "$STATE"
    sleep 15
    continue
  fi

  previous=$(cat "$STATE" 2>/dev/null || printf '{}')
  printf '%s\n' "$current" | jq -r --argjson old "$previous" '
    ["conf-path", "daemon", "enable-rpc", "help", "human-readable",
     "log", "quiet", "rpc-allow-origin-all", "rpc-listen-all",
     "rpc-listen-port", "rpc-max-request-size", "rpc-save-upload-metadata",
     "rpc-secure", "rpc-secret", "save-session", "show-console-readout", "show-files",
     "stderr", "stop"] as $locked
    | to_entries[]
    | . as $item
    | select(($locked | index($item.key)) == null)
    | select(($old[$item.key] // null) != $item.value)
    | [$item.key, $item.value] | @tsv
  ' | while IFS="$(printf '\t')" read -r key value; do
    [ -n "$key" ] && set_config_value "$key" "$value"
  done

  printf '%s\n' "$current" > "$STATE.new"
  chmod 600 "$STATE.new"
  mv "$STATE.new" "$STATE"
  sleep 15
done
EOF
chmod 700 "$STACK/bin/aria2-config-sync"

QBT_CONF="$DATA/qbittorrent/qBittorrent/config/qBittorrent.conf"
if [ ! -f "$QBT_CONF" ]; then
  cat > "$QBT_CONF" <<EOF
[LegalNotice]
Accepted=true

[Preferences]
Downloads\SavePath=$DATA/downloads/
Downloads\TempPath=$DATA/downloads/.incomplete/
Downloads\TempPathEnabled=true
WebUI\Address=127.0.0.1
WebUI\LocalHostAuth=false
WebUI\Port=8080
WebUI\ServerDomains=localhost
EOF
fi
mkdir -p "$DATA/downloads/.incomplete"

cat > "$DATA/caddy/Caddyfile" <<EOF
{
	admin off
	auto_https off
}

(request_guard) {
	@cross_site header Sec-Fetch-Site cross-site
	respond @cross_site 403
	@foreign_origin expression "{http.request.header.Origin} != '' && {http.request.header.Origin} != 'http://' + {http.request.hostport}"
	respond @foreign_origin 403
	header Cache-Control "no-store"
}

(service_auth) {
	import request_guard
	@external not remote_ip 127.0.0.1 ::1
	basic_auth @external {
		$OP7_UI_USER $OP7_UI_PASSWORD_HASH
	}
}

:6880 {
	route {
		# BEGIN OpenList browser aria2 RPC
		# The official OpenList UI sends JSON-RPC from its own origin. Only
		# that same host's OpenList port may bypass the AriaNg web login;
		# aria2 still authenticates every protected method with rpc-secret.
		@openlist_aria2 {
			path /jsonrpc
			method POST OPTIONS
			expression "{http.request.header.Origin} == 'http://' + {http.request.host} + ':5244'"
		}
		handle @openlist_aria2 {
			header {
				Access-Control-Allow-Origin "{http.request.header.Origin}"
				Access-Control-Allow-Methods "POST, OPTIONS"
				Access-Control-Allow-Headers "Content-Type"
				Vary "Origin"
				Cache-Control "no-store"
				defer
			}
			@openlist_aria2_preflight method OPTIONS
			respond @openlist_aria2_preflight 204
			reverse_proxy 127.0.0.1:6800 {
				header_down -Access-Control-Allow-Origin
				header_down -Access-Control-Allow-Credentials
			}
		}
		# END OpenList browser aria2 RPC

		import service_auth

		@root path /
		redir @root /op7p-setup 302
		redir /op7p-setup "/index.html#!/settings/rpc/set?protocol=http&host=192.168.2.1&port=6880&interface=jsonrpc&secret=$ARIA_SECRET_B64" 302

		handle /jsonrpc* {
			reverse_proxy 127.0.0.1:6800
		}

		handle {
			root * $STACK/www/ariang
			file_server
		}
	}
	log {
		output discard
	}
}

:5573 {
	route {
		import request_guard
		# Serve only UI assets publicly. API and remote-file paths stay protected.
		@web_ui {
			method GET HEAD
			path / /index.html /favicon.ico /manifest.json /asset-manifest.json /robots.txt /logo192.png /logo512.png /static/*
		}
		handle @web_ui {
			root * $HOME/.cache/rclone/webgui/current/build
			file_server
		}
		handle {
			basic_auth {
				$OP7_UI_USER $OP7_UI_PASSWORD_HASH
			}
			reverse_proxy 127.0.0.1:5572 {
				header_up -Authorization
				header_down -Access-Control-Allow-Origin
			}
		}
	}
	# Authentication errors leave the normal handler chain. Strip the browser
	# challenge in the error route so the Rclone form can display login failures.
	handle_errors {
		@rpc method POST OPTIONS
		header @rpc -WWW-Authenticate
		header Cache-Control "no-store"
		respond "{err.status_text}" {err.status_code}
	}
}
EOF

# OpenList's config.json and data.db are persistent application state. The
# installer deliberately does not rewrite them after initialization.

make_service() {
  name="$1"
  mkdir -p "$SERVICES/$name/log/main"
  cat > "$SERVICES/$name/log/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec $PREFIX/bin/svlogd -tt '$SERVICES/$name/log/main'
EOF
  cat > "$SERVICES/$name/log/main/config" <<EOF
s1048576
n5
EOF
  cat > "$SERVICES/$name/finish" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
# Prevent a broken configuration from causing a tight restart loop.
sleep 5
EOF
  chmod 700 "$SERVICES/$name/log/run" "$SERVICES/$name/finish"
}

make_service openlist
cat > "$SERVICES/openlist/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
export HOME='$HOME' PREFIX='$PREFIX' PATH='$PREFIX/bin'
export TMPDIR='$PREFIX/tmp'
export SSL_CERT_FILE='$PREFIX/etc/tls/cert.pem'

# OpenList initializes the Aria2 offline-download backend only once. Wait for
# aria2 during parallel runit startup so a boot race does not disable it.
aria_conf='$DATA/aria2/aria2.conf'
attempt=0
while [ "\$attempt" -lt 15 ]; do
  aria_secret=\$(sed -n 's/^rpc-secret=//p' "\$aria_conf" 2>/dev/null | head -n 1)
  aria_auth=
  [ -n "\$aria_secret" ] && aria_auth="\"token:\$aria_secret\""
  if curl -fsS --max-time 2 \\
    -H 'Content-Type: application/json' \\
    -d "{\"jsonrpc\":\"2.0\",\"id\":\"openlist-start\",\"method\":\"aria2.getVersion\",\"params\":[\$aria_auth]}" \\
    http://127.0.0.1:6800/jsonrpc >/dev/null 2>&1; then
    break
  fi
  attempt=\$((attempt + 1))
  sleep 2
done

if [ "\$attempt" -ge 15 ]; then
  echo 'OpenList startup: aria2 was not ready after 30 seconds; continuing without it'
fi

exec '$PREFIX/bin/openlist' server --data '$DATA/openlist' --log-std
EOF

make_service aria2
cat > "$SERVICES/aria2/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
export HOME='$HOME' PREFIX='$PREFIX' PATH='$PREFIX/bin'
export TMPDIR='$PREFIX/tmp'
exec '$PREFIX/bin/aria2c' --conf-path='$DATA/aria2/aria2.conf'
EOF

make_service aria2-config-sync
cat > "$SERVICES/aria2-config-sync/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
exec '$STACK/bin/aria2-config-sync'
EOF

make_service qbittorrent
cat > "$SERVICES/qbittorrent/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
export HOME='$HOME' PREFIX='$PREFIX' PATH='$PREFIX/bin'
export TMPDIR='$PREFIX/tmp' QT_QPA_PLATFORM=offscreen
exec '$PREFIX/bin/qbittorrent-nox' --profile='$DATA/qbittorrent' --webui-port=8080 --confirm-legal-notice
EOF

make_service caddy
cat > "$SERVICES/caddy/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
export HOME='$HOME' PREFIX='$PREFIX' PATH='$PREFIX/bin'
export TMPDIR='$PREFIX/tmp'
exec '$PREFIX/bin/caddy' run --config '$DATA/caddy/Caddyfile' --adapter caddyfile
EOF

mkdir -p "$PREFIX/etc/ssh/sshd_config.d"
cat > "$PREFIX/etc/ssh/sshd_config.d/router.conf" <<'EOF'
Port 8022
ListenAddress 0.0.0.0
PubkeyAuthentication yes
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin no
MaxAuthTries 3
ClientAliveInterval 60
ClientAliveCountMax 3
TCPKeepAlive yes
UseDNS no
EOF

make_service sshd
cat > "$SERVICES/sshd/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
export HOME='$HOME' PREFIX='$PREFIX' PATH='$PREFIX/bin'
export TMPDIR='$PREFIX/tmp'
exec '$PREFIX/bin/sshd' -D -e
EOF

cat > "$STACK/bin/healthd" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
PREFIX='$PREFIX'
SERVICES='$SERVICES'
STATE='$DATA/health'
PATH="\$PREFIX/bin"
mkdir -p "\$STATE"
sleep 25

probe() {
  name="\$1"
  shift
  # The protected root transaction owns restarts while a slot is switching.
  case "\$name" in
    rclone|qbittorrent|openlist|mihomo|cpa|cpa-usage-keeper|aria2|caddy|adguardhome|router-admin|samba|pairdrop|searxng|browser-mcp)
      if [ -f "/data/local/router-releases/\$name/pending.json" ]; then
        echo 0 > "\$STATE/\$name.fail"
        return
      fi ;;
  esac
  if "\$@" >/dev/null 2>&1; then
    echo 0 > "\$STATE/\$name.fail"
    return
  fi
  count=0
  [ -f "\$STATE/\$name.fail" ] && count=\$(cat "\$STATE/\$name.fail")
  count=\$((count + 1))
  echo "\$count" > "\$STATE/\$name.fail"
  if [ "\$count" -ge 3 ]; then
    if ! '$GUARD' audit "\$name"; then
      echo "healthcheck: refusing to restart \$name because its service files are unsafe"
      return
    fi
    echo "healthcheck: restarting \$name after \$count failed probes"
    "\$PREFIX/bin/sv" restart "\$SERVICES/\$name" || true
    echo 0 > "\$STATE/\$name.fail"
  fi
}

while :; do
  probe openlist curl -fsS --max-time 5 http://127.0.0.1:5244/ping
  ARIA_SECRET=\$(sed -n 's/^rpc-secret=//p' '$ARIA_CONF' | head -n 1)
  aria_auth=
  [ -n "\$ARIA_SECRET" ] && aria_auth="\"token:\$ARIA_SECRET\""
  probe aria2 curl -fsS --max-time 5 -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"aria2.getVersion\",\"params\":[\$aria_auth]}" \
    http://127.0.0.1:6800/jsonrpc
  # A protected qBittorrent WebUI returns HTTP 401 before login, which still
  # proves that the daemon and HTTP listener are healthy. Do not use -f here.
  probe qbittorrent curl -sS --max-time 5 http://127.0.0.1:8080/api/v2/app/version
  probe caddy curl -fsS --max-time 5 http://127.0.0.1:6880/
  if [ -d "\$SERVICES/cpa" ]; then
    probe cpa curl -fsS --max-time 5 http://127.0.0.1:8317/
  fi
  # CPA_MODEL_ALIAS_SYNC
  if [ -r '$STACK/bin/cpa-model-alias-sync-hook' ]; then
    . '$STACK/bin/cpa-model-alias-sync-hook'
  fi
  sleep 60
done
EOF
chmod 700 "$STACK/bin/healthd"

make_service healthd
cat > "$SERVICES/healthd/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
exec '$STACK/bin/healthd'
EOF

for service in openlist aria2 aria2-config-sync qbittorrent caddy sshd healthd; do
  chmod 700 "$SERVICES/$service/run"
done

cat > "$STACK/bin/supervisor" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
export HOME='$HOME' PREFIX='$PREFIX' PATH='$PREFIX/bin'
export TMPDIR='$PREFIX/tmp'
while [ -f '$STACK/enabled' ]; do
  '$PREFIX/bin/runsvdir' -P '$SERVICES'
  sleep 5
done
EOF
chmod 700 "$STACK/bin/supervisor"

cat > "$STACK/bin/routerctl" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
PREFIX='$PREFIX'
STACK='$STACK'
SERVICES='$SERVICES'
PATH="\$PREFIX/bin"
case "\${1:-status}" in
  start)
    : > "\$STACK/enabled"
    echo 'Router stack enabled; the Magisk keeper will start it within 30 seconds.'
    ;;
  stop)
    rm -f "\$STACK/enabled"
    for s in "\$SERVICES"/*; do "\$PREFIX/bin/sv" down "\$s" 2>/dev/null || true; done
    ;;
  restart)
    '$GUARD' audit || {
      echo 'Refusing to restart services with unsafe ownership or permissions.' >&2
      exit 1
    }
    for s in "\$SERVICES"/*; do "\$PREFIX/bin/sv" restart "\$s" 2>/dev/null || true; done
    ;;
  status)
    for s in "\$SERVICES"/*; do "\$PREFIX/bin/sv" status "\$s" 2>/dev/null || true; done
    echo '--- listeners ---'
    su -c "\$PREFIX/bin/ss -lnt" 2>/dev/null | \
      grep -E ':(5244|6800|6880|8022|8080)[[:space:]]' || true
    ;;
  logs)
    service="\${2:-healthd}"
    tail -n 80 "\$SERVICES/\$service/log/main/current"
    ;;
  *)
    echo 'usage: routerctl {start|stop|restart|status|logs SERVICE}' >&2
    exit 2
    ;;
esac
EOF
chmod 700 "$STACK/bin/routerctl"

"$GUARD" repair

: > "$STACK/enabled"
echo "Installed router stack at $STACK"
if [ -n "$ARIA_SECRET" ]; then
  echo 'Aria2 RPC authentication: enabled'
else
  echo 'Aria2 RPC authentication: disabled'
fi
