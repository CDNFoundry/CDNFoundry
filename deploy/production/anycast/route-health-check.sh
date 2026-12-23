#!/bin/sh
# Read-only check of an edge host's route health statement, for the operator's own route speaker.
# Exit 0 means serve (announce the site). Any other exit means withdraw: a missing, expired, altered or "withdraw" statement.
#
#   route-health-check.sh STATEMENT PUBLIC_KEY
#
# STATEMENT is the route-health file the edge agent writes. PUBLIC_KEY is your pinned copy of route-health.pub.
# Needs openssl. It changes nothing and runs no routing command.
set -eu

statement=${1:?usage: route-health-check.sh STATEMENT PUBLIC_KEY}
key=${2:?usage: route-health-check.sh STATEMENT PUBLIC_KEY}

# Read the statement once: the agent replaces the file every second, and two reads could take lines from two statements.
content=$(cat "$statement")
payload=$(printf '%s\n' "$content" | sed -n 1p)
signature=$(mktemp)
trap 'rm -f "$signature"' EXIT
printf '%s\n' "$content" | sed -n 2p | openssl base64 -d -A >"$signature"
printf '%s' "$payload" | openssl dgst -sha256 -verify "$key" -signature "$signature" >/dev/null 2>&1 || exit 1

case "$payload" in "v1 state=serve "*) ;; *) exit 1 ;; esac
expires=${payload##*expires=}
expires=${expires%% *}
now=$(date +%s)
# A statement is short-lived; one that claims a long life is not one this agent wrote.
[ "$now" -lt "$expires" ] && [ $((expires - now)) -le 60 ]
