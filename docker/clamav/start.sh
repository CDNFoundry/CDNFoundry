#!/bin/sh
# Starts the upload scanner. The image's own start script keeps running after clamd dies, so the restart policy would never act.
set -e
chown clamav:clamav /run/clamav
chown -R clamav:clamav /var/lib/clamav
rm -f /run/clamav/clamd.sock

# freshclam exits when the update server refuses it (403 with a cool-down), which would end every later update while the
# scanner stays healthy. It is started again each hour; it contacts nothing until its cool-down ends.
(while :; do freshclam --daemon --foreground --stdout --checks=1 --user=clamav || true; sleep 3600; done) &
exec clamd --foreground
