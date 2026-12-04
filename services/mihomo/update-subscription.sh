#!/data/data/com.termux/files/usr/bin/sh
set -eu

PREFIX=/data/data/com.termux/files/usr
HOME=/data/data/com.termux/files/home
DATA="$HOME/router-data/mihomo"
SERVICE="$HOME/router-stack/services/mihomo"
URL_FILE="$DATA/subscription.url"
TARGET="$DATA/config.yaml"
BACKUP="$DATA/config.last-good.yaml"
SETTINGS="$DATA/runtime-settings.yaml"
MODE_FILE="$DATA/runtime-mode"
ROUTING_POLICY_FILE="$DATA/routing-policy"
DISABLED="$DATA/disabled"
LOCK="$DATA/.subscription-update.lock"
WORK="$DATA/.subscription-update.$$"
SOCAT="$PREFIX/bin/socat"
CURL="$PREFIX/bin/curl"
JQ="$PREFIX/bin/jq"
SU="$PREFIX/bin/su"
MODE_LOCK="$DATA/.mode-transaction.lock"
CORE_PIDFILE="$DATA/supervised-core.pid"
MANAGED_AI_DOMAINS="$DATA/ai-proxy-domains.txt"
CUSTOM_AI_DOMAINS="$DATA/custom-ai-proxy-domains.txt"
MANAGED_ANTIGRAVITY_DOMAINS="$DATA/antigravity-proxy-domains.txt"
CUSTOM_ANTIGRAVITY_DOMAINS="$DATA/custom-antigravity-proxy-domains.txt"
NODE_POOL_CONFIG="${MIHOMO_NODE_POOL_CONFIG_FILE:-$DATA/node-pool.json}"
MANAGED_RULE_DOMAINS="$DATA/selective-proxy-domains.txt"
CUSTOM_RULE_DOMAINS="$DATA/custom-proxy-domains.txt"
TCP_ONLY_DOMAINS="$DATA/tcp-only-domains.txt"
TCP_ONLY_SUBSCRIPTION_URL="$DATA/tcp-only-subscription.url"

if [ -z "${MIHOMO_SUBSCRIPTION_URL:-}" ]; then
    [ -s "$URL_FILE" ] || { echo 'subscription URL is not configured' >&2; exit 1; }
fi
if ! mkdir "$LOCK" 2>/dev/null; then
    echo 'subscription update already running' >&2
    exit 75
fi
mkdir -p "$WORK"
MODE_LOCK_HELD=0
release_mode_lock() {
    [ "$MODE_LOCK_HELD" = 1 ] || return 0
    if [ "$(cat "$MODE_LOCK/pid" 2>/dev/null || true)" = "$$" ]; then
        rm -f "$MODE_LOCK/pid"
        rmdir "$MODE_LOCK" 2>/dev/null || true
    fi
    MODE_LOCK_HELD=0
}
cleanup() {
    release_mode_lock
    rm -rf "$WORK" "$LOCK"
}
trap cleanup EXIT INT TERM
DOMAIN_POLICY_SNAPSHOT="$WORK/domain-policy"
touch "$DOMAIN_POLICY_SNAPSHOT"
for domain_file in "$MANAGED_AI_DOMAINS" "$CUSTOM_AI_DOMAINS"; do
    [ ! -f "$domain_file" ] || "$PREFIX/bin/awk" '
        { line=$0; sub(/[[:space:]]*#.*/, "", line); gsub(/\r/, "", line); if (line != "") print "AI\t" line }
    ' "$domain_file" >> "$DOMAIN_POLICY_SNAPSHOT"
done
if ! grep -q '^AI' "$DOMAIN_POLICY_SNAPSHOT"; then
    cat << 'EOF_DOMAINS' >> "$DOMAIN_POLICY_SNAPSHOT"
AI	openai.com
AI	chatgpt.com
AI	oaistatic.com
AI	oaiusercontent.com
EOF_DOMAINS
fi
for domain_file in "$MANAGED_ANTIGRAVITY_DOMAINS" "$CUSTOM_ANTIGRAVITY_DOMAINS"; do
    [ ! -f "$domain_file" ] || "$PREFIX/bin/awk" '
        { line=$0; sub(/[[:space:]]*#.*/, "", line); gsub(/\r/, "", line); if (line != "") print "ANTIGRAVITY\t" line }
    ' "$domain_file" >> "$DOMAIN_POLICY_SNAPSHOT"
done
if ! grep -q '^ANTIGRAVITY' "$DOMAIN_POLICY_SNAPSHOT"; then
    cat << 'EOF_DOMAINS' >> "$DOMAIN_POLICY_SNAPSHOT"
ANTIGRAVITY	cloudcode-pa.googleapis.com
ANTIGRAVITY	daily-cloudcode-pa.googleapis.com
ANTIGRAVITY	oauth2.googleapis.com
ANTIGRAVITY	gemini.google.com
ANTIGRAVITY	aistudio.google.com
ANTIGRAVITY	generativelanguage.googleapis.com
EOF_DOMAINS
fi
for domain_file in "$MANAGED_RULE_DOMAINS" "$CUSTOM_RULE_DOMAINS"; do
    [ ! -f "$domain_file" ] || "$PREFIX/bin/awk" '
        { line=$0; sub(/[[:space:]]*#.*/, "", line); gsub(/\r/, "", line); if (line != "") print "RULE\t" line }
    ' "$domain_file" >> "$DOMAIN_POLICY_SNAPSHOT"
done

"$PREFIX/bin/awk" -F '\t' '
    NF != 2 || $1 !~ /^(AI|ANTIGRAVITY|RULE)$/ || $2 !~ /^([A-Za-z0-9_*-]+\.)*[A-Za-z0-9_*-]+$/ {
        print "invalid managed proxy domain at line " NR > "/dev/stderr"
        bad=1
    }
    END { exit bad }
' "$DOMAIN_POLICY_SNAPSHOT"

valid_mode() {
    case "$1" in
        rule|global|direct) return 0 ;;
        *) return 1 ;;
    esac
}

controller_mode() {
    body=$("$CURL" -fsS --max-time 2 http://127.0.0.1:9091/configs 2>/dev/null || true)
    [ -n "$body" ] || return 1
    candidate=$(printf '%s' "$body" | "$JQ" -r '.mode // empty' 2>/dev/null || true)
    valid_mode "$candidate" || return 1
    printf '%s\n' "$candidate"
}

persisted_mode() {
    if [ -s "$MODE_FILE" ]; then
        candidate=$(tr -d '\r\n' < "$MODE_FILE")
        if valid_mode "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    fi
    if [ -s "$TARGET" ]; then
        candidate=$(sed -n 's/^mode:[[:space:]]*\([^[:space:]#]*\).*/\1/p' "$TARGET" | head -n 1)
        if valid_mode "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    fi
    return 1
}

resolve_mode() {
    if [ -n "${MIHOMO_DESIRED_MODE:-}" ]; then
        valid_mode "$MIHOMO_DESIRED_MODE" || {
            echo "invalid MIHOMO_DESIRED_MODE: $MIHOMO_DESIRED_MODE" >&2
            return 1
        }
        printf '%s\n' "$MIHOMO_DESIRED_MODE"
        return 0
    fi
    # runtime-mode is the durable desired state. The controller is only a
    # migration fallback for installations that do not have that file yet.
    persisted_mode && return 0
    controller_mode && return 0
    printf '%s\n' rule
}

acquire_mode_lock() {
    attempts=0
    while [ "$attempts" -lt 30 ]; do
        if mkdir "$MODE_LOCK" 2>/dev/null; then
            printf '%s\n' "$$" > "$MODE_LOCK/pid"
            MODE_LOCK_HELD=1
            return 0
        fi
        owner=$(cat "$MODE_LOCK/pid" 2>/dev/null || true)
        case "$owner" in
            ''|*[!0-9]*) ;;
            *)
                if ! "$SU" -c "kill -0 $owner" >/dev/null 2>&1; then
                    rm -f "$MODE_LOCK/pid"
                    rmdir "$MODE_LOCK" 2>/dev/null || true
                    continue
                fi
                ;;
        esac
        if [ "$attempts" -eq 29 ] && [ -z "$owner" ]; then
            rmdir "$MODE_LOCK" 2>/dev/null || true
        fi
        sleep 1
        attempts=$((attempts + 1))
    done
    echo 'timed out waiting for a Mihomo mode change' >&2
    return 1
}

replace_mode() {
    path="$1"
    desired="$2"
    updated="$path.mode.$$"
    "$PREFIX/bin/awk" -v desired_mode="$desired" '
        /^mode:[[:space:]]*/ { print "mode: " desired_mode; found=1; next }
        { print }
        END { if (!found) print "mode: " desired_mode }
    ' "$path" > "$updated"
    chmod 600 "$updated"
    mv "$updated" "$path"
}

write_persisted_mode() {
    desired="$1"
    tmp="$MODE_FILE.new.$$"
    printf '%s\n' "$desired" > "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$MODE_FILE"
}

# Prefer the live controller while available. A subscription refresh must
# preserve the mode users are actually running, even if another control plane
# has not yet synchronized the persistent mode file.
MODE=$(resolve_mode)

ROUTING_POLICY="${MIHOMO_ROUTING_POLICY:-}"
if [ -z "$ROUTING_POLICY" ] && [ -s "$ROUTING_POLICY_FILE" ]; then
    ROUTING_POLICY=$(tr -d '\r\n' < "$ROUTING_POLICY_FILE")
fi
case "$ROUTING_POLICY" in
    '') ROUTING_POLICY=allowlist ;;
    allowlist|cn-direct) ;;
    *) echo "unsupported Mihomo routing policy: $ROUTING_POLICY" >&2; exit 1 ;;
esac

URL="${MIHOMO_SUBSCRIPTION_URL:-$(cat "$URL_FILE")}"
RAW="$WORK/raw.yaml"
ADAPTED="$WORK/adapted.yaml"
RAW_CACHE_OUTPUT="${MIHOMO_RAW_CACHE_OUTPUT:-$DATA/active-subscription.raw.yaml}"

persist_raw_cache() {
    [ -n "$RAW_CACHE_OUTPUT" ] || return 0
    cache_dir=$(dirname "$RAW_CACHE_OUTPUT")
    mkdir -p "$cache_dir"
    cache_tmp="$RAW_CACHE_OUTPUT.tmp.$$"
    cp "$RAW" "$cache_tmp"
    chmod 600 "$cache_tmp"
    mv "$cache_tmp" "$RAW_CACHE_OUTPUT"
}

download_subscription() {
    if "$PREFIX/bin/curl" -fsS --max-time 2 http://127.0.0.1:9091/version >/dev/null 2>&1; then
        "$PREFIX/bin/curl" -fsSL \
            --proxy http://127.0.0.1:17890 \
            --connect-timeout 15 --max-time 90 --retry 2 \
            --user-agent 'clash.meta' --output "$RAW" "$URL" && return 0
    fi
    "$PREFIX/bin/curl" -fsSL \
        --connect-timeout 15 --max-time 90 --retry 2 \
        --user-agent 'clash.meta' --output "$RAW" "$URL"
}

if [ -n "${MIHOMO_RAW_SUBSCRIPTION_FILE:-}" ]; then
    [ -s "$MIHOMO_RAW_SUBSCRIPTION_FILE" ] || { echo 'cached subscription is missing' >&2; exit 1; }
    cp "$MIHOMO_RAW_SUBSCRIPTION_FILE" "$RAW"
else
    download_subscription
fi
[ "$(wc -c < "$RAW")" -ge 512 ] || { echo 'subscription response is unexpectedly small' >&2; exit 1; }

# A lossy tunnel can carry TCP streams reliably while dropping proxied QUIC
# datagrams. Optionally force selected HTTPS domains to fall back to TCP. Scope
# this local policy to one subscription URL when other providers work with QUIC.
TCP_ONLY_SNAPSHOT="$WORK/tcp-only-domains"
touch "$TCP_ONLY_SNAPSHOT"
if [ -s "$TCP_ONLY_DOMAINS" ] && {
	[ -s "$NODE_POOL_CONFIG" ] ||
    [ ! -s "$TCP_ONLY_SUBSCRIPTION_URL" ] ||
    [ "$(tr -d '\r\n' < "$TCP_ONLY_SUBSCRIPTION_URL")" = "$URL" ]
}; then
    "$PREFIX/bin/awk" '
        { line=$0; sub(/#.*/, "", line); gsub(/\r/, "", line); gsub(/^[[:space:]]+|[[:space:]]+$/, "", line) }
        line == "" { next }
        line !~ /^([A-Za-z0-9_-]+\.)*[A-Za-z0-9_-]+$/ { print "invalid TCP-only domain at line " NR > "/dev/stderr"; bad=1; next }
        !seen[tolower(line)]++ { print tolower(line) }
        END { exit bad }
    ' "$TCP_ONLY_DOMAINS" > "$TCP_ONLY_SNAPSHOT"
fi

# Parse raw YAML, inject household RULE and AI proxy groups, TUN, DNS, and Sniffer
POOL_PROVIDERS=''
POOL_GROUPS=''
if [ -s "$NODE_POOL_CONFIG" ]; then
    cp "$NODE_POOL_CONFIG" "$WORK/node-pool.json"
    "$JQ" -e '.version == 1 and (.providersYaml | type == "string" and length > 0) and (.groupsYaml | type == "string" and length > 0)' "$WORK/node-pool.json" >/dev/null
    POOL_PROVIDERS="$WORK/pool-providers.yaml"
    POOL_GROUPS="$WORK/pool-groups.yaml"
    "$JQ" -r '.providersYaml' "$WORK/node-pool.json" > "$POOL_PROVIDERS"
    "$JQ" -r '.groupsYaml' "$WORK/node-pool.json" > "$POOL_GROUPS"
fi
"$PREFIX/bin/awk" -v desired_mode="$MODE" -v routing_policy="$ROUTING_POLICY" -v domain_policy_file="$DOMAIN_POLICY_SNAPSHOT" -v pool_provider_file="$POOL_PROVIDERS" -v pool_group_file="$POOL_GROUPS" '
function top_level(line) { return line ~ /^[A-Za-z0-9_-]+:[[:space:]]*/ }
function emit_pool_providers(provider_line) {
    while ((getline provider_line < pool_provider_file) > 0) print "  " provider_line
    close(pool_provider_file)
}
function emit_proxy_groups(indent, child, group_line) {
    if (pool_group_file != "") {
        while ((getline group_line < pool_group_file) > 0) print indent group_line
        close(pool_group_file)
        return
    }
    child=indent "  "
    metadata_filter="(?i)剩余|流量[:：]|到期|过期|有效期|重置|官网|订阅[:：]|套餐|余额|traffic[[:space:]]*(left|remain(ing)?)|quota[[:space:]]*(left|remain(ing)?)|expire(d|s)?|expiry|reset[[:space:]]*(date|day)|official[[:space:]]*(site|website)"
    print indent "- name: \"家庭RULE自动\""
    print child "type: url-test"
    print child "include-all-proxies: true"
    print child "exclude-filter: \"" metadata_filter "\""
    print child "url: https://www.gstatic.com/generate_204"
    print child "interval: 300"
    print child "tolerance: 150"
    print child "lazy: true"
    print child "timeout: 5000"
    print child "max-failed-times: 2"
    print indent "- name: \"家庭RULE\""
    print child "type: select"
    print child "proxies: [\"家庭RULE自动\", \"DIRECT\"]"
    print child "include-all-proxies: true"
    print child "exclude-filter: \"" metadata_filter "\""
    print indent "- name: \"AI-日本自动\""
    print child "type: url-test"
    print child "include-all-proxies: true"
    print child "filter: \"(?i)🇯🇵|日本|Japan|(^|[^A-Za-z])JP([^A-Za-z]|$)\""
    print child "exclude-filter: \"" metadata_filter "\""
    print child "url: https://www.gstatic.com/generate_204"
    print child "interval: 60"
    print child "tolerance: 250"
    print child "lazy: false"
    print child "timeout: 5000"
    print child "max-failed-times: 2"
    print indent "- name: \"AI\""
    print child "type: select"
    print child "proxies: [\"AI-日本自动\", \"DIRECT\"]"
    print child "include-all-proxies: true"
    print child "filter: \"(?i)🇯🇵|日本|Japan|(^|[^A-Za-z])JP([^A-Za-z]|$)\""
    print child "exclude-filter: \"" metadata_filter "\""
    print indent "- name: \"家庭测速\""
    print child "type: select"
    print child "include-all-proxies: true"
    print child "exclude-filter: \"" metadata_filter "\""
    print indent "- name: \"Antigravity\""
    print child "type: select"
    print child "proxies: [\"AI-日本自动\"]"
    print child "include-all-proxies: true"
    print child "filter: \"(?i)🇯🇵|日本|Japan|(^|[^A-Za-z])JP([^A-Za-z]|$)\""
    print child "exclude-filter: \"" metadata_filter "\""
}
function emit_ai_listener() {
    print "listeners:"
    print "  - name: openai-selective"
    print "    type: mixed"
    print "    listen: 127.0.0.1"
    print "    port: 17891"
    print "    proxy: \"AI\""
    print "    udp: true"
    print "  - name: antigravity-selective"
    print "    type: mixed"
    print "    listen: 127.0.0.1"
    print "    port: 17892"
    print "    proxy: \"Antigravity\""
    print "    udp: true"
    print "  - name: lan-transparent"
    print "    type: tproxy"
    print "    listen: 0.0.0.0"
    print "    port: 17893"
    print "    udp: true"
    print "  - name: node-benchmark"
    print "    type: mixed"
    print "    listen: 127.0.0.1"
    print "    port: 17894"
    print "    proxy: \"家庭测速\""
    print "    udp: true"
}
function emit_sniffer() {
    print "sniffer:"
    print "  enable: true"
    print "  force-dns-mapping: true"
    print "  parse-pure-ip: true"
    print "  sniff:"
    print "    HTTP:"
    print "      ports: [80, 8080-8880]"
    print "      override-destination: true"
    print "    TLS:"
    print "      ports: [443, 8443]"
    # A TLS SNI can be a REALITY camouflage name. Use it for rule matching
    # while connecting to the IP the client actually requested.
    print "      override-destination: false"
    print "    QUIC:"
    print "      ports: [443, 8443]"
}
function emit_tun() {
    print "tun:"
    print "  enable: true"
    print "  stack: mixed"
    print "  gso: true"
    print "  gso-max-size: 65536"
    print "  device: op7tun"
    print "  auto-route: true"
    print "  auto-redirect: false"
    print "  auto-detect-interface: false"
    print "  strict-route: false"
    print "  iproute2-table-index: 2022"
    print "  iproute2-rule-index: 8100"
    print "  dns-hijack:"
    print "    - any:53"
    print "    - tcp://any:53"
    print "  route-exclude-address:"
    print "    - 127.0.0.0/8"
    print "    - 10.0.0.0/8"
    print "    - 172.16.0.0/12"
    print "    - 192.168.0.0/16"
    print "    - 100.64.0.0/10"
    print "    - 169.254.0.0/16"
    print "    - 224.0.0.0/4"
    print "  exclude-uid:"
    print "    - 0"
}
function emit_dns() {
    print "dns:"
    print "  enable: true"
    print "  listen: 127.0.0.1:1053"
    print "  ipv6: false"
    print "  cache-algorithm: arc"
    # Preserve the deployed selective fake-IP behavior in both routing
    # policies. AI and force-proxy domains keep their stable fake mappings;
    # mainland and previously unknown overseas domains receive real answers.
    # The latter is important for source-IP clients that bypass op7tun.
    print "  enhanced-mode: fake-ip"
    print "  fake-ip-range: 198.18.0.1/16"
    print "  fake-ip-filter-mode: whitelist"
    print "  fake-ip-filter:"
    for (i=1; i<=dns_antigravity_count; i++) print "    - \"+." dns_antigravity_domains[i] "\""
    for (i=1; i<=dns_ai_count; i++) print "    - \"+." dns_ai_domains[i] "\""
    for (i=1; i<=dns_rule_count; i++) print "    - \"+." dns_rule_domains[i] "\""
    print "  respect-rules: false"
    print "  default-nameserver:"
    print "    - 223.5.5.5"
    print "    - 119.29.29.29"
    print "  proxy-server-nameserver:"
    print "    - 223.5.5.5"
    print "    - 119.29.29.29"
    print "  direct-nameserver:"
    print "    - 223.5.5.5"
    print "    - 119.29.29.29"
    print "  direct-nameserver-follow-policy: false"
    print "  nameserver-policy:"
    for (i=1; i<=dns_antigravity_count; i++) {
        print "    \"+." dns_antigravity_domains[i] "\":"
        print "      - https://1.1.1.1/dns-query#Antigravity"
        print "      - https://8.8.8.8/dns-query#Antigravity"
    }
    for (i=1; i<=dns_ai_count; i++) {
        print "    \"+." dns_ai_domains[i] "\":"
        print "      - https://1.1.1.1/dns-query#AI"
        print "      - https://8.8.8.8/dns-query#AI"
    }
    for (i=1; i<=dns_rule_count; i++) {
        print "    \"+." dns_rule_domains[i] "\":"
        print "      - https://1.1.1.1/dns-query#家庭RULE"
        print "      - https://8.8.8.8/dns-query#家庭RULE"
    }
    if (routing_policy == "cn-direct") {
        print "    \"geosite:cn\":"
        print "      - 223.5.5.5"
        print "      - 119.29.29.29"
        print "    \"geosite:geolocation-!cn\":"
        print "      - https://1.1.1.1/dns-query#家庭RULE"
        print "      - https://8.8.8.8/dns-query#家庭RULE"
        print "  nameserver:"
        print "    - https://1.1.1.1/dns-query#家庭RULE"
        print "    - https://8.8.8.8/dns-query#家庭RULE"
    } else {
        print "  nameserver:"
        print "    - 223.5.5.5"
        print "    - 119.29.29.29"
    }
}
BEGIN {
    skip=0
    while ((getline policy_line < domain_policy_file) > 0) {
        policy=policy_line
        sub(/\t.*/, "", policy)
        domain=policy_line
        sub(/^[^\t]*\t/, "", domain)
        policy_key=policy SUBSEP domain
        if (domain == "" || dns_seen[policy_key]) continue
        dns_seen[policy_key]=1
        if (policy == "AI") dns_ai_domains[++dns_ai_count]=domain
        else if (policy == "ANTIGRAVITY") dns_antigravity_domains[++dns_antigravity_count]=domain
        else if (policy == "RULE") dns_rule_domains[++dns_rule_count]=domain
    }
    close(domain_policy_file)
}
{
    if (skip) {
        if (top_level($0)) skip=0
        else next
    }
    if (pool_provider_file != "" && $0 ~ /^proxy-providers:[[:space:]]*/) {
        if ($0 !~ /^proxy-providers:[[:space:]]*(#.*)?$/) {
            print "node pool requires block-style proxy-providers" > "/dev/stderr"
            exit 1
        }
        print "proxy-providers:"
        emit_pool_providers()
        pool_provider=1
        next
    }
    if ($0 ~ /^proxy-groups:[[:space:]]*/) {
        print "proxy-groups:"
        emit_proxy_groups("  ")
        groups=1
        skip=1
        next
    }
    # A subscription supplies transport nodes only. Its policy groups, remote
    # rule providers and rules are intentionally discarded so a vendor update
    # can never expand the set of household traffic sent through the proxy.
    if ($0 ~ /^(rule-providers|rules):[[:space:]]*/) {
        skip=1
        next
    }
    if ($0 ~ /^(dns|tun|listeners|profile|sniffer):[[:space:]]*/) {
        key=$0
        sub(/:.*/, "", key)
        if (key == "dns") {
            emit_dns()
            dns=1
        } else if (key == "tun") {
            emit_tun()
            tun=1
        } else if (key == "listeners") {
            emit_ai_listener()
            listeners=1
        } else if (key == "sniffer") {
            emit_sniffer()
            sniffer=1
        } else {
            print "profile:"
            print "  store-selected: true"
            print "  store-fake-ip: true"
            profile=1
        }
        skip=1
        next
    }
    if ($0 ~ /^mixed-port:[[:space:]]*/) { print "mixed-port: 17890"; mixed=1; next }
    if ($0 ~ /^port:[[:space:]]*/) { print "port: 0"; port=1; next }
    if ($0 ~ /^socks-port:[[:space:]]*/) { print "socks-port: 0"; socks=1; next }
    if ($0 ~ /^redir-port:[[:space:]]*/) { print "redir-port: 0"; redir=1; next }
    if ($0 ~ /^tproxy-port:[[:space:]]*/) { print "tproxy-port: 0"; tproxy=1; next }
    if ($0 ~ /^allow-lan:[[:space:]]*/) { print "allow-lan: false"; allow=1; next }
    if ($0 ~ /^bind-address:[[:space:]]*/) { print "bind-address: 127.0.0.1"; bind=1; next }
    if ($0 ~ /^mode:[[:space:]]*/) { print "mode: " desired_mode; mode=1; next }
    if ($0 ~ /^find-process-mode:[[:space:]]*/) { print "find-process-mode: off"; process_mode=1; next }
    if ($0 ~ /^interface-name:[[:space:]]*/) { print "interface-name: ppp0"; outbound_interface=1; next }
    if ($0 ~ /^external-controller:[[:space:]]*/) { print "external-controller: 127.0.0.1:9091"; controller=1; next }
    if ($0 ~ /^external-ui:[[:space:]]*/) { print "external-ui: ui"; ui=1; next }
    if ($0 ~ /^secret:[[:space:]]*/) { print "secret: \"\""; secret=1; next }
    if ($0 ~ /^ipv6:[[:space:]]*/) { print "ipv6: false"; ipv6=1; next }
    if ($0 ~ /^unified-delay:[[:space:]]*/) { print "unified-delay: true"; unified_delay=1; next }
    if ($0 ~ /^tcp-concurrent:[[:space:]]*/) { print "tcp-concurrent: true"; tcp_concurrent=1; next }
    print
}
END {
    if (pool_provider_file != "" && !pool_provider) {
        print "proxy-providers:"
        emit_pool_providers()
    }
    if (!groups) { print "proxy-groups:"; emit_proxy_groups("  ") }
    if (!mixed) print "mixed-port: 17890"
    if (!port) print "port: 0"
    if (!socks) print "socks-port: 0"
    if (!redir) print "redir-port: 0"
    if (!tproxy) print "tproxy-port: 0"
    if (!allow) print "allow-lan: false"
    if (!bind) print "bind-address: 127.0.0.1"
    if (!mode) print "mode: " desired_mode
    if (!process_mode) print "find-process-mode: off"
    if (!outbound_interface) print "interface-name: ppp0"
    if (!controller) print "external-controller: 127.0.0.1:9091"
    if (!ui) print "external-ui: ui"
    if (!secret) print "secret: \"\""
    if (!ipv6) print "ipv6: false"
    if (!unified_delay) print "unified-delay: true"
    if (!tcp_concurrent) print "tcp-concurrent: true"
    if (!dns) emit_dns()
    if (!tun) emit_tun()
    if (!listeners) emit_ai_listener()
    if (!sniffer) emit_sniffer()
    if (!profile) {
        print "profile:"
        print "  store-selected: true"
        print "  store-fake-ip: true"
    }
}
' "$RAW" > "$ADAPTED"

# Append the complete locally managed policy. No subscription rule survives.
WITH_RULES="$WORK/with-rules.yaml"
"$PREFIX/bin/awk" -v routing_policy="$ROUTING_POLICY" -v tcp_only_file="$TCP_ONLY_SNAPSHOT" '
function emit_managed_rules(indent) {
    # Private subnets & Tailscale direct bypass
    print indent "- IP-CIDR,127.0.0.0/8,DIRECT,no-resolve"
    print indent "- IP-CIDR,192.168.0.0/16,DIRECT,no-resolve"
    print indent "- IP-CIDR,10.0.0.0/8,DIRECT,no-resolve"
    print indent "- IP-CIDR,172.16.0.0/12,DIRECT,no-resolve"
    print indent "- IP-CIDR,100.64.0.0/10,DIRECT,no-resolve"
    print indent "- IP-CIDR6,fe80::/10,DIRECT,no-resolve"
    print indent "- IP-CIDR6,fd00::/8,DIRECT,no-resolve"

    for (i=1; i<=tcp_only_count; i++) {
        print indent "- AND,((NETWORK,UDP),(DST-PORT,443),(DOMAIN-SUFFIX," tcp_only_domains[i] ")),REJECT"
    }

    # Telegram clients commonly use MTProto connections to literal IP
    # addresses, so domain suffixes alone do not cover the mobile app.
    print indent "- IP-CIDR,91.108.0.0/16,家庭RULE,no-resolve"
    print indent "- IP-CIDR,95.161.64.0/20,家庭RULE,no-resolve"
    print indent "- IP-CIDR,149.154.160.0/20,家庭RULE,no-resolve"

    # Antigravity and Gemini share their independently selectable Google AI
    # exit. ChatGPT and household traffic keep their own group choices.
    for (i=1; i<=antigravity_domain_count; i++) {
        print indent "- DOMAIN-SUFFIX," antigravity_domains[i] ",Antigravity"
    }
    for (i=1; i<=ai_domain_count; i++) {
        print indent "- DOMAIN-SUFFIX," ai_domains[i] ",AI"
    }
    for (i=1; i<=rule_domain_count; i++) {
        print indent "- DOMAIN-SUFFIX," rule_domains[i] ",家庭RULE"
    }
    if (routing_policy == "cn-direct") {
        # Keep mainland services direct using both domain and resolved-IP
        # geodata. The final proxy fallback covers unknown overseas services,
        # eliminating the need to maintain an exhaustive domain allowlist.
        print indent "- GEOSITE,CN,DIRECT"
        print indent "- GEOIP,CN,DIRECT"
    }
}
BEGIN {
    while ((getline domain < tcp_only_file) > 0) tcp_only_domains[++tcp_only_count]=domain
    close(tcp_only_file)
}
NR == FNR {
    policy=$1
    domain=$0
    sub(/^[^\t]*\t/, "", domain)
    if (domain != "" && !(domain in seen_domain)) {
        if (policy == "AI") ai_domains[++ai_domain_count]=domain
        else if (policy == "ANTIGRAVITY") antigravity_domains[++antigravity_domain_count]=domain
        else if (policy == "RULE") rule_domains[++rule_domain_count]=domain
        seen_domain[domain]=1
    }
    next
}
{ print }
END {
    print ""
    print "rules:"
    emit_managed_rules("  ")
    if (routing_policy == "cn-direct") print "  - MATCH,家庭RULE"
    else print "  - MATCH,DIRECT"
}
' "$DOMAIN_POLICY_SNAPSHOT" "$ADAPTED" > "$WITH_RULES"
mv "$WITH_RULES" "$ADAPTED"

if [ -s "$SETTINGS" ]; then
    WITH_SETTINGS="$WORK/with-settings.yaml"
    "$PREFIX/bin/awk" '
BEGIN { count=split("mixed-port port socks-port redir-port tproxy-port allow-lan bind-address", order, " ") }
NR==FNR {
    if ($0 ~ /^[a-z-]+:[[:space:]]*/) {
        key=$0
        sub(/:.*/, "", key)
        override[key]=$0
    }
    next
}
{
    line=$0
    if (line ~ /^[a-z-]+:[[:space:]]*/) {
        key=line
        sub(/:.*/, "", key)
        if (key in override) {
            if (!(key in seen)) print override[key]
            seen[key]=1
            next
        }
    }
    print line
}
END {
    for (i=1; i<=count; i++) {
        key=order[i]
        if ((key in override) && !(key in seen)) print override[key]
    }
}
' "$SETTINGS" "$ADAPTED" > "$WITH_SETTINGS"
    mv "$WITH_SETTINGS" "$ADAPTED"
fi

# Downloading and adapting a subscription can take long enough for the user to
# change modes. Re-snapshot immediately before validation and activation so an
# update or subscription switch cannot roll that newer selection back.
acquire_mode_lock
LATEST_MODE=$(resolve_mode)
if [ "$LATEST_MODE" != "$MODE" ]; then
    MODE="$LATEST_MODE"
    replace_mode "$ADAPTED" "$MODE"
fi

chmod 600 "$ADAPTED"
"$PREFIX/bin/mihomo" -t -d "$DATA" -f "$ADAPTED"

if [ "${MIHOMO_UPDATE_VALIDATE_ONLY:-0}" = 1 ]; then
    persist_raw_cache
    candidate="$DATA/config.unified-candidate.yaml"
    cp "$ADAPTED" "$candidate"
    chmod 600 "$candidate"
    echo "SUBSCRIPTION_CANDIDATE_READY path=$candidate policy=$ROUTING_POLICY"
    exit 0
fi

[ -s "$TARGET" ] && cp -p "$TARGET" "$BACKUP"
mv "$ADAPTED" "$TARGET"

if [ -f "$DISABLED" ]; then
    echo SUBSCRIPTION_UPDATED_CORE_DISABLED
    exit 0
fi

controller_ready() {
    "$PREFIX/bin/curl" -fsS --max-time 2 http://127.0.0.1:9091/version >/dev/null 2>&1
}

ports_ready() {
    [ -x "$SOCAT" ] || return 1
    for port in 9091 17890 17891 17892 17894; do
        "$SOCAT" -T1 -u /dev/null "TCP:127.0.0.1:$port,connect-timeout=1" >/dev/null 2>&1 || return 1
    done
}

core_identity_ready() {
    supervised="$(cat "$CORE_PIDFILE" 2>/dev/null || true)"
    case "$supervised" in ''|*[!0-9]*) return 1 ;; esac
    [ -x "$SU" ] || return 1

    # Mihomo runs as root for native TUN. Android hides root-owned /proc entries
    # from the Termux UID, so perform only the identity checks through Magisk su.
    uid=$("$SU" -c "awk '/^Uid:/ { print \$2; exit }' /proc/$supervised/status" 2>/dev/null || true)
    [ "$uid" = 0 ] || return 1
    cmdline=$("$SU" -c "/system/bin/timeout 2 /system/bin/tr '\\000' ' ' < /proc/$supervised/cmdline" 2>/dev/null || true)
    case "$cmdline" in *"$TARGET"*) ;; *) return 1 ;; esac
    pids=$("$SU" -c 'pidof mihomo' 2>/dev/null || true)
    set -- $pids
    [ "$#" = 1 ] && [ "$1" = "$supervised" ]
}

wait_ready() {
    attempt=0
    while [ "$attempt" -lt 15 ]; do
        controller_ready && ports_ready && core_identity_ready && return 0
        attempt=$((attempt + 1))
        sleep 1
    done
    return 1
}

hot_reload_path() {
    config_path="$1"
    controller_ready || return 1
    "$PREFIX/bin/curl" -fsS --max-time 5 \
        -X PUT -H 'Content-Type: application/json' \
        --data-binary "{\"path\":\"$config_path\"}" \
        'http://127.0.0.1:9091/configs?force=true' >/dev/null
    wait_ready
}

hot_reload_with_tun_handoff() {
    tun_disabled="$WORK/tun-disabled.yaml"
    "$PREFIX/bin/awk" '
        /^tun:[[:space:]]*$/ { in_tun=1; print; next }
        in_tun && /^  enable:[[:space:]]*/ { print "  enable: false"; in_tun=0; next }
        { print }
    ' "$TARGET" > "$tun_disabled"
    chmod 600 "$tun_disabled"
    "$PREFIX/bin/mihomo" -t -d "$DATA" -f "$tun_disabled" >/dev/null

    # Switching TUN stacks while op7tun is owned by the live core can fail.
    # Release it inside the same process first: the controller and selective
    # listeners (including Codex on 17891) remain available throughout.
    hot_reload_path "$tun_disabled" || return 1
    hot_reload_path "$TARGET"
}

activate_target() {
    if hot_reload_path "$TARGET"; then
        return 0
    fi
    hot_reload_with_tun_handoff
}

if ! activate_target; then
    if [ -s "$BACKUP" ]; then
        cp -p "$BACKUP" "$TARGET"
        activate_target || true
    fi
    echo 'updated config failed health checks; restored previous config' >&2
    exit 1
fi

actual_mode=$(controller_mode || true)
if [ "$actual_mode" != "$MODE" ]; then
    echo "subscription activation changed Mihomo mode: wanted=$MODE actual=${actual_mode:-unavailable}" >&2
    if [ -n "$actual_mode" ]; then
        "$JQ" -nc --arg mode "$MODE" '{mode:$mode}' | \
            "$CURL" -fsS --max-time 5 -X PATCH -H 'Content-Type: application/json' \
                --data-binary @- http://127.0.0.1:9091/configs >/dev/null || true
    fi
    [ "$(controller_mode || true)" = "$MODE" ] || exit 1
fi
write_persisted_mode "$MODE"
release_mode_lock

persist_raw_cache

echo "SUBSCRIPTION_UPDATED policy=$ROUTING_POLICY mode=$MODE"
