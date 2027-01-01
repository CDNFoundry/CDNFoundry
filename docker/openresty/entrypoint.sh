#!/bin/sh
set -eu

if [ "${EDGE_REQUIRE_MEMORY_TLS:-false}" = true ]; then
    [ "$(wc -l < /proc/swaps)" -le 1 ] || {
        echo 'edge hosts must disable swap for memory-backed TLS keys' >&2
        exit 1
    }
    [ "$(stat -f -c %T /run/edge/tls.key)" = tmpfs ] || {
        echo 'edge bootstrap private key must reside on tmpfs' >&2
        exit 1
    }
    [ "$(stat -f -c %T /var/lib/cdnfoundry/runtime)" = tmpfs ] || {
        echo 'edge runtime must reside on tmpfs' >&2
        exit 1
    }
fi

# PROXY protocol headers are trusted only from these networks (the gateway's).
# With none configured, no peer is trusted and every client keeps the address of
# the connection that reached the cell.
trust=/var/lib/nginx/tmp/real-ip-trust.conf
: > "$trust"
for cidr in $(printf '%s' "${EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS:-}" | tr ',' ' '); do
    case "$cidr" in
        *[!0-9a-fA-F:./]*) echo "EDGE_PROXY_PROTOCOL_TRUSTED_CIDRS contains an invalid network: $cidr" >&2; exit 1 ;;
    esac
    printf 'set_real_ip_from %s;\n' "$cidr" >> "$trust"
done

# Size the worker count from the CPU limit the container really has (cgroup v2, then v1),
# not from the host's cores. One worker per started CPU, at least one, at most eight.
cpu_limit() {
    if [ -r /sys/fs/cgroup/cpu.max ]; then
        read -r quota period < /sys/fs/cgroup/cpu.max || return 0
        [ "$quota" != max ] && [ "${period:-0}" -gt 0 ] && echo $(( (quota + period - 1) / period ))
    elif [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ]; then
        quota=$(cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us)
        period=$(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us)
        [ "$quota" -gt 0 ] && [ "$period" -gt 0 ] && echo $(( (quota + period - 1) / period ))
    fi
    return 0
}
workers=$(cpu_limit)
[ -n "${workers:-}" ] || workers=$(nproc)
[ "$workers" -ge 1 ] || workers=1
max_workers=${EDGE_MAX_WORKERS:-8}
[ "$workers" -le "$max_workers" ] || workers=$max_workers
printf 'worker_processes %s;\n' "$workers" > /var/lib/nginx/tmp/worker-processes.conf

# The cache areas share EDGE_CACHE_MAX_SIZE (for example 200g) in the default
# proportions 256 MiB : 1 GiB : 4 GiB : 8 GiB. Unset, they keep exactly those sizes.
# Key memory grows with each area but stops at a fixed ceiling, because it is shared
# memory that counts against the cell's memory limit. min_free is free space kept on
# the file system, so it does not scale.
cache_paths=/var/lib/nginx/tmp/cache-paths.conf
default_cache_mib=13568
cache_mib=$default_cache_mib
if [ -n "${EDGE_CACHE_MAX_SIZE:-}" ]; then
    case "$EDGE_CACHE_MAX_SIZE" in
        *[!0-9mgtMGT]*|[!0-9]*|*[mgtMGT]?*) echo "EDGE_CACHE_MAX_SIZE must be a whole number with m, g or t, for example 200g" >&2; exit 1 ;;
    esac
    number=${EDGE_CACHE_MAX_SIZE%[mgtMGT]}
    case "$EDGE_CACHE_MAX_SIZE" in
        *[mM]) cache_mib=$number ;;
        *[gG]) cache_mib=$((number * 1024)) ;;
        *[tT]) cache_mib=$((number * 1048576)) ;;
        *) echo "EDGE_CACHE_MAX_SIZE needs a unit: m, g or t" >&2; exit 1 ;;
    esac
    if [ "$cache_mib" -lt 1024 ] || [ "$cache_mib" -gt 67108864 ]; then
        echo "EDGE_CACHE_MAX_SIZE must be between 1g and 64t" >&2
        exit 1
    fi
fi
# The runtime reports this as the cell's cache size.
export EDGE_CACHE_SIZE_MIB="$cache_mib"
cache_area() {
    # name, default size MiB, default keys MiB, keys ceiling MiB, inactive, min_free MiB
    size=$(( $2 * cache_mib / default_cache_mib ))
    [ "$size" -ge 16 ] || size=16
    keys=$(( $3 * cache_mib / default_cache_mib ))
    [ "$keys" -ge 1 ] || keys=1
    [ "$keys" -le "$4" ] || keys=$4
    printf '    proxy_cache_path /var/cache/nginx/content/%s levels=1:2 keys_zone=cache_%s:%sm max_size=%sm inactive=%s min_free=%sm use_temp_path=off;\n' \
        "$1" "$1" "$keys" "$size" "$5" "$6"
}
{
    cache_area small 256 8 32 30m 32
    cache_area standard 1024 16 128 1h 64
    cache_area large 4096 32 64 6h 256
    cache_area streaming 8192 32 64 24h 512
} > "$cache_paths"

mkdir -p \
    /var/cache/nginx/tmp \
    /var/cache/nginx/content/small \
    /var/cache/nginx/content/standard \
    /var/cache/nginx/content/large \
    /var/cache/nginx/content/streaming
chown -R cdnf:cdnf /var/cache/nginx

if [ "${1:-}" = /usr/local/openresty/bin/openresty ] && [ -f /usr/lib/libjemalloc.so.2 ]; then
    # ModSecurity allocates and copies strings for every rule it evaluates. With musl's allocator that was about a third of
    # a WAF request's CPU; jemalloc served the same requests with about 30 % less CPU and about 30 MiB less memory per cell.
    export LD_PRELOAD=/usr/lib/libjemalloc.so.2
fi

# Host network mode (host-network.sh) points this at its rewritten copy.
config=${EDGE_NGINX_CONFIG:-/usr/local/openresty/nginx/conf/nginx.conf}
host_network=${EDGE_NGINX_CONFIG:+true}

# The key exchange of each direction (docs/operations/key-exchange.md): `auto` offers the hybrid one beside the classic
# ones, `classic` only the classic ones. The runtime reads the value for origins itself.
for direction in "${EDGE_TLS_VISITORS:-auto}" "${EDGE_TLS_ORIGINS:-auto}" "${EDGE_TLS_INTERNAL:-auto}"; do
    case "$direction" in
        auto|classic) ;;
        *) echo 'EDGE_TLS_VISITORS, EDGE_TLS_ORIGINS and EDGE_TLS_INTERNAL must be auto or classic' >&2; exit 1 ;;
    esac
done
classic_groups=X25519:prime256v1:X448:secp384r1:secp521r1:ffdhe2048:ffdhe3072
if [ "${EDGE_TLS_VISITORS:-auto}" = classic ]; then
    # A copy of the configuration without the hybrid group. Everything it includes stays where it is.
    classic=/var/lib/nginx/tmp/classic
    mkdir -p "$classic/conf.d"
    servers=$(sed -n 's#^[[:space:]]*include \(.*/conf\.d\)/\*\.conf;.*#\1#p' "$config")
    for file in "$servers"/*.conf; do
        sed 's#?\*X25519MLKEM768/##' "$file" > "$classic/conf.d/$(basename "$file")"
    done
    sed "s#include $servers/#include $classic/conf.d/#" "$config" > "$classic/nginx.conf"
    if grep -q MLKEM "$classic"/conf.d/* || ! grep -q "include $classic/conf.d/" "$classic/nginx.conf" || ! grep -q ssl_ecdh_curve "$classic/conf.d/default.conf"; then
        echo 'the configuration for the classic key exchange could not be written' >&2
        exit 1
    fi
    config=$classic/nginx.conf
    export EDGE_NGINX_CONFIG="$config"
fi

# One cache per PoP (docs/operations/peer-cache.md) and the regional cache tier (docs/operations/cache-tier.md). Off
# unless asked for; anything wrong with one of them leaves the cell serving without it.
hop_files=/var/lib/nginx/tmp
rm -f "$hop_files"/peer-http.conf "$hop_files"/peer-hop.conf "$hop_files"/peer-headers.conf "$hop_files"/tier-http.conf "$hop_files"/tier-hop.conf

# The listen lines of a comma-separated address list.
listen_lines() {
    for address in $(printf '%s' "$2" | tr ',' ' '); do
        case "$address" in
            *[!0-9a-fA-F:.\[\]]*) echo "$1 contains an invalid address: $address" >&2; exit 1 ;;
            \[::\]:*) printf '    listen %s ssl reuseport ipv6only=on backlog=4096;\n' "$address" ;;
            *) printf '    listen %s ssl reuseport backlog=4096;\n' "$address" ;;
        esac
    done
}

# The files of the links between edge hosts, on standard output: with EDGE_TLS_INTERNAL=classic, the listener and the hop
# offer only the classic key exchange.
internal_groups() {
    if [ "${EDGE_TLS_INTERNAL:-auto}" = classic ]; then
        awk -v groups="$classic_groups" '{ print }
            /^    include \/etc\/nginx\/peer\/peer-server.conf;/ { print "    ssl_ecdh_curve " groups ";" }
            /^lua_ssl_verify_depth / { print "lua_ssl_conf_command Groups " groups ";" }
            /^    proxy_ssl_protocols / { print "    proxy_ssl_conf_command Groups " groups ";" }'
    else
        cat
    fi
}

hop_material() { [ -r "$1/ca.crt" ] && [ -r "$1/node.crt" ] && [ -r "$1/node.key" ]; }

peer_cache=false
case "${EDGE_PEER_CACHE:-false}" in
    false) ;;
    true)
        peer_dir=${EDGE_PEER_DIR:-/run/peer-cache}
        if [ "$host_network" = true ] && [ -z "${EDGE_PEER_LISTEN:-}" ]; then
            # On the host network the default port would be shared by every cell, and so by every pool.
            echo 'host network mode needs EDGE_PEER_LISTEN; serving without the peer cache' >&2
        elif [ "$peer_dir" = /run/peer-cache ] && hop_material "$peer_dir"; then
            listen=$(listen_lines EDGE_PEER_LISTEN "${EDGE_PEER_LISTEN:-8445,[::]:8445}")
            LISTEN="$listen" awk '$0 == "    #LISTEN" { print ENVIRON["LISTEN"]; next } { print }' \
                /etc/nginx/peer/peer-http.conf | internal_groups > "$hop_files/peer-http.conf"
            internal_groups < /etc/nginx/peer/peer-hop.conf > "$hop_files/peer-hop.conf"
            cp /etc/nginx/peer/peer-headers.conf "$hop_files/"
            peer_cache=true
        else
            echo 'peer cache files are missing from /run/peer-cache; serving without the peer cache' >&2
        fi
        ;;
    *) echo 'EDGE_PEER_CACHE must be true or false' >&2; exit 1 ;;
esac
export EDGE_PEER_CACHE="$peer_cache"

cache_tier=false
case "${EDGE_CACHE_TIER:-false}" in
    false) ;;
    true)
        if hop_material /run/cache-tier; then
            # Only a host of a tier listens for other PoPs; every other host only asks.
            listen=$(listen_lines EDGE_TIER_LISTEN "${EDGE_TIER_LISTEN:-}")
            LISTEN="$listen" awk '$0 == "#SERVER" { if (ENVIRON["LISTEN"] == "") exit; next }
                $0 == "    #LISTEN" { print ENVIRON["LISTEN"]; next } { print }' \
                /etc/nginx/peer/tier-http.conf | internal_groups > "$hop_files/tier-http.conf"
            internal_groups < /etc/nginx/peer/tier-hop.conf > "$hop_files/tier-hop.conf"
            cp /etc/nginx/peer/peer-headers.conf "$hop_files/"
            cache_tier=true
        else
            echo 'cache tier files are missing from /run/cache-tier; serving without the cache tier' >&2
        fi
        ;;
    *) echo 'EDGE_CACHE_TIER must be true or false' >&2; exit 1 ;;
esac
export EDGE_CACHE_TIER="$cache_tier"

# A certificate or setting nginx refuses turns the shared caches off instead of stopping the cell: first the tier, so
# a fault there leaves the cache of the PoP in use.
check_peer_cache() {
    [ "$EDGE_PEER_CACHE" = true ] || [ "$EDGE_CACHE_TIER" = true ] || return 0
    "$1" -t -c "$2" >/dev/null 2>&1 && return 0
    if [ "$EDGE_CACHE_TIER" = true ]; then
        echo 'the cache tier configuration was refused; serving without the cache tier' >&2
        rm -f "$hop_files/tier-http.conf" "$hop_files/tier-hop.conf"
        [ "$EDGE_PEER_CACHE" = true ] || rm -f "$hop_files/peer-headers.conf"
        export EDGE_CACHE_TIER=false
        "$1" -t -c "$2" >/dev/null 2>&1 && return 0
    fi
    if [ "$EDGE_PEER_CACHE" = true ]; then
        echo 'the peer cache configuration was refused; serving without the peer cache' >&2
        rm -f "$hop_files/peer-http.conf" "$hop_files/peer-hop.conf" "$hop_files/peer-headers.conf"
        export EDGE_PEER_CACHE=false
    fi
}
syslog_access_log='^[[:space:]]*access_log syslog:server=vector:9000,'
stdout_access_log='    access_log /dev/stdout edge_json buffer=64k flush=1s if=$cdn_log_line;'
case "${EDGE_ACCESS_LOG_STDOUT:-false}" in
    true|false) ;;
    *) echo 'EDGE_ACCESS_LOG_STDOUT must be true or false' >&2; exit 1 ;;
esac

if [ "${1:-}" = /usr/local/openresty/bin/openresty ] && grep -Eq "$syslog_access_log" "$config" && ! getent hosts vector >/dev/null 2>&1; then
    # OpenResty resolves syslog destinations while loading its configuration.
    # Keep serving from the bounded Docker stdout log if Vector is unavailable
    # during startup; a telemetry outage must not make every cell unavailable.
    fallback_config=/var/lib/nginx/tmp/nginx-without-syslog.conf
    awk -v pattern="$syslog_access_log" -v line="$stdout_access_log" '$0 ~ pattern { print line; next } { print }' \
        "$config" > "$fallback_config"
    echo 'Vector DNS unavailable; serving with bounded stdout telemetry only' >&2
    check_peer_cache "$1" "$fallback_config"
    exec "$@" -c "$fallback_config"
fi

if [ "${1:-}" = /usr/local/openresty/bin/openresty ] && [ "${EDGE_ACCESS_LOG_STDOUT:-false}" = true ]; then
    # A local copy of every access-log line on the container log, for qualification and diagnosis. It costs dockerd CPU on
    # every request, so it is off unless asked for.
    stdout_config=/var/lib/nginx/tmp/nginx-with-stdout-log.conf
    awk -v pattern="$syslog_access_log" -v line="$stdout_access_log" '{ print } $0 ~ pattern { print line }' \
        "$config" > "$stdout_config"
    check_peer_cache "$1" "$stdout_config"
    exec "$@" -c "$stdout_config"
fi

if [ "${1:-}" = /usr/local/openresty/bin/openresty ]; then check_peer_cache "$1" "$config"; fi
if [ "${1:-}" = /usr/local/openresty/bin/openresty ] && [ -n "${EDGE_NGINX_CONFIG:-}" ]; then
    exec "$@" -c "$config"
fi

exec "$@"
