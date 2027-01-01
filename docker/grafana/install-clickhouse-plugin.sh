#!/bin/sh
# Installs the ClickHouse data source of Grafana once, at a fixed version whose checksum is known.
set -e
VERSION=4.21.3
SHA256=53c0602214e7ca1af1733962779293587386b0b9a8c544ecead80b819e5f560b

if [ -f /plugins/grafana-clickhouse-datasource/plugin.json ]; then
    echo present
    exit 0
fi
wget -qO /tmp/plugin.zip "https://grafana.com/api/plugins/grafana-clickhouse-datasource/versions/$VERSION/download?os=linux&arch=amd64"
echo "$SHA256  /tmp/plugin.zip" | sha256sum -c -
unzip -q /tmp/plugin.zip -d /plugins
rm /tmp/plugin.zip
