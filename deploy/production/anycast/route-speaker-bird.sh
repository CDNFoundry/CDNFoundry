#!/bin/sh
# Example for BIRD 2: enable the given static protocols while this host says serve, and disable them otherwise.
# This is the operator's route speaker glue, not part of CDNFoundry's services. CDNFoundry never runs BGP and never
# changes a route. Review it, then run it under your service manager.
#
#   route-speaker-bird.sh STATEMENT PUBLIC_KEY PROTOCOL [PROTOCOL...]
#
# Set BIRDC if birdc needs options, for example BIRDC="birdc -s /run/bird/bird.ctl".
set -u

statement=${1:?statement}
key=${2:?public key}
shift 2
[ $# -gt 0 ] || { echo "name at least one BIRD protocol" >&2; exit 2; }
check="$(dirname "$0")/route-health-check.sh"
birdc=${BIRDC:-birdc}

# BIRD keeps its last state when this script stops, so withdraw on the way out. Do the same in your service manager for
# the cases a script cannot catch.
withdraw() { for protocol in $PROTOCOLS; do $birdc disable "$protocol" >/dev/null 2>&1; done; }
PROTOCOLS="$*"
trap 'withdraw; exit 0' INT TERM HUP
trap withdraw EXIT

last=
while :; do
    if "$check" "$statement" "$key" 2>/dev/null; then wanted=enable; else wanted=disable; fi
    # The command is repeated every second, so a restarted BIRD converges again.
    for protocol in $PROTOCOLS; do $birdc "$wanted" "$protocol" >/dev/null 2>&1; done
    if [ "$wanted" != "$last" ]; then echo "route speaker: $wanted $PROTOCOLS"; last=$wanted; fi
    sleep 1
done
