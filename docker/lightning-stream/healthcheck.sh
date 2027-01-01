#!/bin/bash
# Healthy when Lightning Stream answers 200 on its status port. The image has no HTTP client, so bash opens the connection.
exec 3<>/dev/tcp/127.0.0.1/8500 || exit 1
printf 'GET /healthz HTTP/1.0\r\n\r\n' >&3
read -r status <&3
[[ $status == *' 200 '* ]]
