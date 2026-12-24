#!/bin/sh
# Starts a cell on the host network (the optional host network mode). The container's own network is the host's, so the
# cell must not open the fixed ports the default configuration uses: every cell of a host would share them, and a request
# could cross from one pool to another. This rewrites a private copy of the configuration:
#   - service traffic: only the addresses of the cell's pool, ports 80 and 443, read from the runtime generation;
#   - the gateway handover: PROXY protocol listeners on 127.0.0.1, on the ports the gateway already targets;
#   - status and control: a unix socket only this host's edge agent mounts, and 127.0.0.1 for the health check;
#   - the internal origin and scoring hops: unix sockets inside the container;
#   - HTTP/3 (off unless EDGE_HTTP3=true): QUIC on UDP 443 of the same pool addresses, and the Alt-Svc value that says so.
# It then hands over to the normal entrypoint. An image without this file fails to start in this mode, never half-starts.
set -eu

fail() { echo "host network mode: $1" >&2; exit 1; }
port() {
    case "$1" in ''|*[!0-9]*) fail "invalid port '$1'" ;; esac
    { [ "$1" -ge 1024 ] && [ "$1" -le 65535 ]; } || fail "port $1 out of range"
}

cell=${EDGE_CELL_NAME:?EDGE_CELL_NAME is required}
case "$cell" in cell-[0-9][0-9]) ;; *) fail "invalid cell name $cell" ;; esac
http_port=${EDGE_LOOPBACK_HTTP_PORT:?}
https_port=${EDGE_LOOPBACK_HTTPS_PORT:?}
status_port=${EDGE_LOOPBACK_STATUS_PORT:?}
port "$http_port"
port "$https_port"
port "$status_port"
sockets=${EDGE_CELL_SOCKET_DIR:?EDGE_CELL_SOCKET_DIR is required}
listen_file=${EDGE_LISTEN_FILE:-$(dirname "${EDGE_RUNTIME_FILE:?EDGE_RUNTIME_FILE is required}")/listen.txt}
source_config=${EDGE_HOST_SOURCE_CONFIG:-/usr/local/openresty/nginx/conf/nginx.conf}
source_server=${EDGE_HOST_SOURCE_SERVER:-/etc/nginx/conf.d/default.conf}
work=${EDGE_HOST_WORK_DIR:-/var/lib/nginx/tmp/host}
mkdir -p "${work:?}/conf.d"
# A configuration test (-t) runs in a second container that shares the socket directory with the running cell: it must
# neither remove that cell's socket nor follow addresses.
testing=false
for argument in "$@"; do
    case "$argument" in -t|-T) testing=true ;; esac
done
# nginx refuses to bind a unix socket whose file is left over from a killed process.
[ "$testing" = true ] || rm -f "${sockets:?}/${cell:?}.sock" "${work:?}/origin.sock" "${work:?}/score.sock"

connections=${EDGE_WORKER_CONNECTIONS:-4096}
case "$connections" in ''|*[!0-9]*) fail 'EDGE_WORKER_CONNECTIONS must be a number' ;; esac
{ [ "$connections" -ge 1024 ] && [ "$connections" -le 65536 ]; } || fail 'EDGE_WORKER_CONNECTIONS must be between 1024 and 65536'

# The container has no embedded DNS on the host network: origins are resolved through the host's own resolvers.
resolvers=$(awk '$1 == "nameserver" && $2 ~ /^[0-9a-fA-F.:]+$/ { print $2 }' "${EDGE_RESOLV_CONF:-/etc/resolv.conf}" | head -n 3 | tr '\n' ' ')
resolvers=${resolvers% }
[ -n "$resolvers" ] || fail 'no usable nameserver in /etc/resolv.conf'
nginx_resolvers=
for address in $resolvers; do
    case "$address" in *:*) address="[$address]" ;; esac
    nginx_resolvers="$nginx_resolvers $address"
done

http3=${EDGE_HTTP3:-false}
case "$http3" in true|false) ;; *) fail 'EDGE_HTTP3 must be true or false' ;; esac
# Seconds a visitor may remember that UDP 443 answers. Short, so turning HTTP/3 off is soon forgotten.
alt_svc_age=300
# The key of QUIC address validation and stateless reset tokens. It outlives a reload, so both workers accept each other's.
if [ "$http3" = true ] && [ ! -s "$work/quic-host.key" ]; then
    (umask 077 && head -c 32 /dev/urandom > "$work/quic-host.key")
fi

telemetry=${EDGE_TELEMETRY_HOST:-}
case "$telemetry" in *[!0-9a-fA-F.:]*) fail 'EDGE_TELEMETRY_HOST must be an IP address' ;; esac

digest_of() { printf '%s' "$1" | sha256sum | cut -c1-64; }

# Writes the public listeners for a newline-separated address list and the digest the running configuration reports
# once it holds them. The edge agent computes the same digest (listenDigest).
render_listeners() {
    : > "$work/public-listeners.conf.new"
    for address in $1; do
        case "$address" in
            *[!0-9a-fA-F.:]*) return 1 ;;
            *:*) printf 'listen [%s]:80 ipv6only=on reuseport backlog=4096;\nlisten [%s]:443 ssl ipv6only=on reuseport backlog=4096;\n' "$address" "$address" ;;
            *) printf 'listen %s:80 reuseport backlog=4096;\nlisten %s:443 ssl reuseport backlog=4096;\n' "$address" "$address" ;;
        esac >> "$work/public-listeners.conf.new"
        [ "$http3" = true ] || continue
        case "$address" in
            *:*) printf 'listen [%s]:443 quic ipv6only=on reuseport;\n' "$address" ;;
            *) printf 'listen %s:443 quic reuseport;\n' "$address" ;;
        esac >> "$work/public-listeners.conf.new"
    done
    # Alt-Svc is set here and nowhere else, so only a listener that really offers QUIC advertises it. Retry validates a
    # client's address before the handshake costs anything, and early data stays off, as on TCP.
    if [ "$http3" = true ] && [ -n "$1" ]; then
        {
            printf 'quic_retry on;\nquic_host_key %s/quic-host.key;\nssl_early_data off;\nhttp3_max_concurrent_streams 64;\n' "$work"
            printf 'set $cdn_alt_svc %s;\n' "'h3=\":443\"; ma=$alt_svc_age'"
        } >> "$work/public-listeners.conf.new"
    fi
    mv "$work/public-listeners.conf.new" "$work/public-listeners.conf"
    printf 'set $cdn_listen_digest "%s";\n' "$(digest_of "$1")" > "$work/listen-digest.conf"
}

wanted_addresses() {
    [ -f "$listen_file" ] || return 0
    awk -v cell="$cell" '$1 == cell { print $2 }' "$listen_file" | LC_ALL=C sort -u | head -n 64
}

# Every start begins without service addresses and takes them once nginx runs: an address the host does not have, or one
# the gateway still holds, must not keep the cell from starting.
render_listeners ''

awk -v work="$work" -v sockets="$sockets" -v cell="$cell" -v http="$http_port" -v https="$https_port" -v status="$status_port" '
    BEGIN { print "lua_shared_dict handshake_limits 8m;" }
    /^[[:space:]]*listen (\[::\]:)?(8080|8443|8081|8444)[ ;]/ {
        if (!service) {
            print "    listen 127.0.0.1:" http " proxy_protocol reuseport backlog=4096;"
            print "    listen 127.0.0.1:" https " ssl proxy_protocol reuseport backlog=4096;"
            print "    include " work "/public-listeners.conf;"
            service = 1
        }
        next
    }
    /^[[:space:]]*listen 9080;/ {
        print "    listen unix:" sockets "/" cell ".sock;"
        print "    listen 127.0.0.1:" status ";"
        print "    include " work "/listen-digest.conf;"
        print "    location = /healthz { return 200 \"ok\\n\"; }"
        print "    location = /listeners { return 200 $cdn_listen_digest; }"
        next
    }
    /^[[:space:]]*listen \[::\]:9080 / { next }
    { sub(/127\.0\.0\.1:9081/, "unix:" work "/origin.sock"); sub(/127\.0\.0\.1:9082/, "unix:" work "/score.sock"); print }
' "$source_server" > "$work/conf.d/default.conf"

awk -v work="$work" -v resolvers="$nginx_resolvers" -v connections="$connections" -v telemetry="$telemetry" '
    { sub(/\/etc\/nginx\/conf\.d\/\*\.conf/, work "/conf.d/*.conf")
      sub(/resolver 127\.0\.0\.11 /, "resolver" resolvers " ")
      sub(/worker_connections [0-9]+;/, "worker_connections " connections ";")
      if (telemetry != "") sub(/syslog:server=vector:9000/, "syslog:server=" (telemetry ~ /:/ ? "[" telemetry "]" : telemetry) ":9000")
      print }
' "$source_config" > "$work/nginx.conf"

# Refuse to start on a configuration that was not rewritten completely.
if grep -Eq '^[[:space:]]*listen (\[::\]:)?(8080|8443|8081|8444|9080)[ ;]|127\.0\.0\.1:908[12]' "$work/conf.d/default.conf" \
    || ! grep -q 'public-listeners.conf' "$work/conf.d/default.conf" || ! grep -q "$work/conf.d/" "$work/nginx.conf"; then
    fail 'the shipped configuration could not be rewritten'
fi

export EDGE_NGINX_CONFIG="$work/nginx.conf" EDGE_RESOLVERS="$resolvers" EDGE_SCORE_SOCKET="unix:$work/score.sock"
export EDGE_MAX_WORKERS="${EDGE_MAX_WORKERS:-64}"

running_digest() { wget -q -T 2 -O - "http://127.0.0.1:$status_port/listeners" 2>/dev/null; }

# Takes and releases service addresses by reloading nginx, which keeps the old configuration when the new one cannot be
# loaded, and lets old workers finish their connections. Only an address change reloads, never a domain change.
follow_listeners() {
    reported=
    while sleep 1; do
        addresses=$(wanted_addresses)
        digest=$(digest_of "$addresses")
        current=$(running_digest) || continue
        [ "$current" != "$digest" ] || { reported=; continue; }
        render_listeners "$addresses" || continue
        kill -HUP "${EDGE_NGINX_PID:-1}" || continue
        # nginx retries a busy address for about 2.5 seconds before it gives up on a reload.
        for _ in 1 2 3 4 5 6 7 8; do
            sleep 0.5
            [ "$(running_digest)" != "$digest" ] || break
        done
        if [ "$(running_digest)" = "$digest" ]; then
            echo "host network mode: $cell holds: $(printf '%s' "$addresses" | tr '\n' ' ')" >&2
        elif [ "$reported" != "$digest" ]; then
            echo "host network mode: $cell could not take its addresses yet; the previous listeners stay and it retries" >&2
            reported=$digest
        fi
    done
}

[ "${EDGE_HOST_RENDER_ONLY:-false}" != true ] || exit 0
[ "$testing" = true ] || follow_listeners &
exec "${EDGE_ENTRYPOINT:-/usr/local/bin/cdnfoundry-edge-entrypoint}" "$@"
