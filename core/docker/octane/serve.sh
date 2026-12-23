#!/bin/sh
# The optional Octane mode: serve the panels and the API with Laravel Octane on Swoole instead of PHP-FPM.
# The container entrypoint has already prepared storage and built the production caches, and runs this as www-data.
set -eu

# The entrypoint caches the configuration before this runs, so the mode has to be in the container's environment.
if [ "${CDNF_APPLICATION_SERVER:-}" != "octane" ]; then
    echo "Set CDNF_APPLICATION_SERVER=octane on the service that runs cdnf-octane; the Compose release sets it." >&2
    exit 1
fi
# Load the Swoole extension for this process and every process it starts, and no other.
export PHP_INI_SCAN_DIR=":/usr/local/etc/php/octane.d"

address="0.0.0.0"
if [ -n "${OCTANE_LISTEN_ALIAS:-}" ]; then
    # Only the private network the web server is on reaches this server, as with PHP-FPM.
    address="$(getent hosts "${OCTANE_LISTEN_ALIAS}" | awk 'NR == 1 { print $1 }')"
    if [ -z "${address}" ]; then
        echo "The ${OCTANE_LISTEN_ALIAS} alias does not resolve; attach the service to the fpm network with that alias." >&2
        exit 1
    fi
fi

rm -f /tmp/octane-server-state.json
# Five workers, the number PHP-FPM serves at most; each is replaced after 500 requests. PHP's memory_limit bounds one.
php artisan octane:start --server=swoole --host="${address}" --port=8000 --workers=5 --task-workers=0 --max-requests=500 &
command=$!

# `octane:stop` kills the workers, so a stop is handled here instead. Swoole's master stops delivering answers as soon
# as it is asked to terminate, so first wait until no connection to the server is open, which means no request is
# running (the web server keeps none open between requests). The wait ends after 60 seconds, the longest a request lasts.
busy() {
    awk '$2 ~ /:1F40$/ && $4 == "01" { open = 1 } END { exit !open }' /proc/net/tcp /proc/net/tcp6
}

stop() {
    waited=0
    while [ "${waited}" -lt 300 ] && busy; do
        sleep 0.2
        waited=$((waited + 1))
    done
    master="$(php -r 'echo json_decode((string) @file_get_contents("/tmp/octane-server-state.json"), true)["masterProcessId"] ?? "";')"
    if [ -n "${master}" ]; then
        kill -TERM "${master}" 2>/dev/null || true
    else
        kill -TERM "${command}" 2>/dev/null || true
    fi
}
trap stop TERM INT QUIT

status=0
wait "${command}" || status=$?
# A trapped signal interrupts wait; wait again for the server to finish its requests.
while kill -0 "${command}" 2>/dev/null; do
    status=0
    wait "${command}" || status=$?
done
exit "${status}"
