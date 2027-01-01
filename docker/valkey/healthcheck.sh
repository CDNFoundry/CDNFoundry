#!/bin/sh
# Healthy when Valkey answers a ping. The password is read from the mounted configuration, so it is in no command line.
REDISCLI_AUTH=$(sed -n 's/^requirepass //p' /run/secrets/valkey.conf)
export REDISCLI_AUTH
valkey-cli ping | grep -q PONG
