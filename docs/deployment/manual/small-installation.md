---
title: "Manual Compose: a small installation"
description: Install one control host, one DNS host, and one edge host with Docker Compose alone, one command block at a time.
---

# A small installation with Docker Compose

You will install three hosts and see a DNS answer that sends a visitor to your edge host. Every command is below, in order.

**You need:**

- three Linux hosts with Docker Engine, Docker Compose v2, Git, OpenSSL, `python3`, `curl`, `dig`, and `iptables`, and a root shell on each (see [prepare the hosts](prepare-hosts.md));
- one public IPv4 address on each host;
- an operator zone at your DNS provider, such as `ops.example.com`;
- a platform zone that you can delegate at its registrar, such as `example.net`;
- the signed `release-manifest.json` of the release you install.

| Host | Name here | Address here | Runs |
| --- | --- | --- | --- |
| Control | `control-1` | `192.0.2.10` | Panels, API, databases, and the hidden DNS primary |
| DNS | `dns-1` | `192.0.2.20` | Public authoritative DNS |
| Edge | `edge-1` | `192.0.2.30` | HTTP and HTTPS for visitors |

The DNS host also runs the edge services. The agent on that host is what hands the zones to PowerDNS, so a DNS host without it serves nothing. It gets no service address, so it receives no HTTP traffic.

::: warning This layout is for learning and testing
One DNS host, one edge host, and one control host are three single points of failure. For production, add a second DNS and edge host in another failure domain ([node types](node-types.md)).
:::

Keep **one root shell open on each host** from start to end. Later blocks use variables and the `set_env` function from earlier ones. If you lose the shell, run block 1 and, where you already ran it, block 4 again.

## 1. Write down your plan (all hosts)

The addresses below are documentation addresses. **Replace them with your own public addresses.** The control plane refuses documentation and private addresses for nameservers and edge services.

<!-- on: all -->
```bash
export CONTROL_IP=192.0.2.10
export DNS_IP=192.0.2.20
export EDGE_IP=192.0.2.30
export OPS_ZONE=ops.example.com
export PLATFORM_ZONE=example.net
export ADMIN_EMAIL=admin@example.com
export ADMIN_NETWORK=203.0.113.7/32
export RELEASE=vX.Y.Z
```

`ADMIN_NETWORK` is the address you work from. Only it can reach the administrator panel. `RELEASE` is the release tag you install.

At your DNS provider, create these records in the operator zone, each pointing to the control host: `control`, `edge-control`, `telemetry`, and `grafana`.

## 2. Get the release (all hosts)

Clone with the normal file mode. The containers read files from this checkout.

<!-- on: all; not-run: needs the public repository and a released tag -->
```bash
umask 022
git clone --depth 1 --branch "$RELEASE" https://github.com/CDNFoundry/CDNFoundry.git /opt/cdnfoundry
```

Download `release-manifest.json` and its signature from the release, [verify them](../../operations/software-supply-chain.md#verify-a-release), and put the manifest in `/opt/cdnfoundry` on every host. Then, on every host:

<!-- on: all -->
```bash
cd /opt/cdnfoundry
python3 - <<'PY' > images.env
import json
for image in json.load(open('release-manifest.json'))['images']:
    print('CDNF_%s_IMAGE=%s' % (image['component'].upper().replace('-', '_'), image['image']))
PY
cat images.env
```

You see one `CDNF_..._IMAGE=...@sha256:...` line for each image of the release.

## 3. Create the secrets and the private certificate authorities (control host) {#create-secrets}

For this small installation you create them on the control host. For production, create them on a separate, protected administration machine ([secrets and certificates](prepare-hosts.md#secrets-and-certificates)).

<!-- on: control -->
```bash
(
umask 077
mkdir -p /root/cdnf-kit/pki /root/cdnf-kit/dns-1 /root/cdnf-kit/edge-1
cd /root/cdnf-kit
hex() { openssl rand -hex 32; }
cat > control.env <<KEYS
APP_KEY=base64:$(openssl rand -base64 32)
EDGE_ARTIFACT_SIGNING_KEY=$(hex)
CONTROL_DB_PASSWORD=$(hex)
REDIS_PASSWORD=$(hex)
PDNS_DB_PASSWORD=$(hex)
PDNS_API_KEY=$(hex)
CLICKHOUSE_PASSWORD=$(hex)
CLICKHOUSE_INGEST_PASSWORD=$(hex)
CLICKHOUSE_READER_PASSWORD=$(hex)
CLICKHOUSE_ZONES_PASSWORD=$(hex)
GRAFANA_ADMIN_PASSWORD=$(hex)
GRAFANA_CLICKHOUSE_PASSWORD=$(hex)
GRAFANA_POSTGRES_PASSWORD=$(hex)
LOG_AUTH_TOKEN=$(hex)
KEYS

cd pki
for ca in edge-identity-ca edge-server-ca; do
  openssl ecparam -name prime256v1 -genkey -noout -out "$ca.key"
  openssl req -x509 -new -sha256 -days 3650 -key "$ca.key" -out "$ca.crt" -subj "/CN=CDNFoundry $ca" \
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign'
done

server_certificate() {
  openssl ecparam -name prime256v1 -genkey -noout -out "$1.key"
  openssl req -new -sha256 -key "$1.key" -out "$1.csr" -subj "/CN=$2" \
    -addext "subjectAltName=DNS:$2" -addext 'extendedKeyUsage=serverAuth'
  openssl x509 -req -sha256 -days 825 -in "$1.csr" -CA edge-server-ca.crt -CAkey edge-server-ca.key \
    -CAcreateserial -copy_extensions copy -out "$1.crt"
  rm "$1.csr"
}
server_certificate edge-control-server "edge-control.$OPS_ZONE"
server_certificate dns-1 "dns-1.$OPS_ZONE"
server_certificate edge-1 "edge-1.$OPS_ZONE"
openssl verify -CAfile edge-server-ca.crt edge-control-server.crt dns-1.crt edge-1.crt
)
```

You see `OK` for the three certificates.

Each node gets a folder with only what that node needs. The certificate authority keys never leave this machine.

<!-- on: control -->
```bash
(
umask 077
cd /root/cdnf-kit
for node in dns-1 edge-1; do
  cp pki/edge-server-ca.crt pki/edge-identity-ca.crt "$node/"
  cp "pki/$node.crt" "$node/edge-runtime.crt"
  cp "pki/$node.key" "$node/edge-runtime.key"
  grep -E '^CLICKHOUSE_INGEST_PASSWORD=' control.env > "$node/node.env"
done
)
```

## 4. Write the environment file (all hosts)

Every host needs a `.env.prod` made from the template. `set_env` changes one value. The template values that a host does not use stay as they are, because Compose reads the whole file even for services it does not start.

<!-- on: all -->
```bash
cd /opt/cdnfoundry
cp .env.prod.example .env.prod
chmod 0600 .env.prod
set_env() {
  grep -v "^$1=" .env.prod > .env.prod.new || true
  printf '%s=%s\n' "$1" "$2" >> .env.prod.new
  cat .env.prod.new > .env.prod
  rm .env.prod.new
}
set_env_file() {
  while IFS= read -r line; do set_env "${line%%=*}" "${line#*=}"; done < "$1"
}
set_env_file images.env
set_env CDNF_RELEASE "$RELEASE"
set_env EDGE_CONTROL_URL "https://edge-control.$OPS_ZONE:8443"
```

On the control host, install the secret files, then fill in the control values:

<!-- on: control -->
```bash
install -d -m 0750 /etc/cdnfoundry
install -d -m 0700 /etc/cdnfoundry/pki /etc/cdnfoundry/secrets
cd /root/cdnf-kit/pki
install -m 0644 edge-identity-ca.crt edge-server-ca.crt edge-control-server.crt /etc/cdnfoundry/pki/
install -m 0600 edge-control-server.key /etc/cdnfoundry/pki/
install -o root -g 82 -m 0640 edge-identity-ca.key /etc/cdnfoundry/pki/
cd /etc/cdnfoundry/secrets
(umask 077
openssl rand -hex 32 > metrics-token
printf 'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "%s";\n' "$(openssl rand -hex 32)" > edge-proxy-secret.conf
sed -n 's/^REDIS_PASSWORD=/requirepass /p' /root/cdnf-kit/control.env > valkey.conf)
chgrp 82 metrics-token edge-proxy-secret.conf
chgrp 1000 valkey.conf
chmod 0640 metrics-token edge-proxy-secret.conf valkey.conf
```

<!-- on: control -->
```bash
cd /opt/cdnfoundry
set_env_file /root/cdnf-kit/control.env
set_env APP_URL "https://control.$OPS_ZONE"
set_env CONTROL_HOSTNAME "control.$OPS_ZONE"
set_env TELEMETRY_HOSTNAME "telemetry.$OPS_ZONE"
set_env GRAFANA_HOSTNAME "grafana.$OPS_ZONE"
set_env GRAFANA_EXPLORE_URL "https://grafana.$OPS_ZONE/explore"
set_env ACME_CONTACT_EMAIL "$ADMIN_EMAIL"
set_env MANAGEMENT_NETWORKS "$ADMIN_NETWORK"
set_env EDGE_PUBLIC_IPV4_ALLOWLIST "$DNS_IP/32 $EDGE_IP/32"
set_env LOG_SOURCE_IPV4_ALLOWLIST "$DNS_IP/32 $EDGE_IP/32"
set_env METRICS_TOKEN_FILE /etc/cdnfoundry/secrets/metrics-token
set_env EDGE_PROXY_SECRET_FILE /etc/cdnfoundry/secrets/edge-proxy-secret.conf
set_env VALKEY_CONFIG_FILE /etc/cdnfoundry/secrets/valkey.conf
set_env EDGE_IDENTITY_CA_CERTIFICATE /etc/cdnfoundry/pki/edge-identity-ca.crt
set_env EDGE_IDENTITY_CA_PRIVATE_KEY /etc/cdnfoundry/pki/edge-identity-ca.key
set_env EDGE_CONTROL_SERVER_CERTIFICATE /etc/cdnfoundry/pki/edge-control-server.crt
set_env EDGE_CONTROL_SERVER_PRIVATE_KEY /etc/cdnfoundry/pki/edge-control-server.key
set_env DB_CA_FILE /etc/cdnfoundry/pki/edge-server-ca.crt
set_env USAGE_DB_CA_FILE /etc/cdnfoundry/pki/edge-server-ca.crt
./scripts/write-allowlists.sh .env.prod
docker compose --env-file .env.prod -f compose.prod.yml config --quiet
```

`config --quiet` prints nothing when the file is complete. The meaning of each value is in the [configuration reference](../../reference/configuration.md).

## 5. Close the zone transfer port (control host)

Docker publishes ports past a normal host firewall such as `ufw`, so the rule goes in Docker's own `DOCKER-USER` chain. Only the DNS host may copy your zones.

<!-- on: control -->
```bash
cat > /usr/local/sbin/cdnf-firewall.sh <<RULES
#!/bin/sh
set -eu
iptables -w -N CDNF 2>/dev/null || iptables -w -F CDNF
iptables -w -A CDNF -i docker0 -j RETURN
iptables -w -A CDNF -i br-+ -j RETURN
for protocol in tcp udp; do
  iptables -w -A CDNF -p \$protocol -m conntrack --ctorigdstport 5300 --ctdir ORIGINAL -s $DNS_IP -j RETURN
  iptables -w -A CDNF -p \$protocol -m conntrack --ctorigdstport 5300 --ctdir ORIGINAL -j DROP
done
iptables -w -C DOCKER-USER -j CDNF 2>/dev/null || iptables -w -I DOCKER-USER 1 -j CDNF
RULES
chmod 0700 /usr/local/sbin/cdnf-firewall.sh
/usr/local/sbin/cdnf-firewall.sh
```

Make the rules come back after a reboot with the [firewall unit](prepare-hosts.md#firewall).

## 6. Start the control plane (control host)

<!-- on: control -->
```bash
cd /opt/cdnfoundry
dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }
dc --profile control pull
dc --profile control up -d --wait --wait-timeout 300 control-db redis cache mmdb-updater
dc --profile control exec -T control-db sh -c 'until pg_isready -q -h 127.0.0.1 -U cdnf -d cdnf; do sleep 2; done'
dc --profile control --profile tools run --rm migrate
dc --profile control up -d --wait --wait-timeout 180 pdns-db
dc --profile control exec -T pdns-db sh /usr/local/bin/ensure-pdns-runtime.sh
dc --profile control --profile tools run --rm pdns-migrate
dc --profile control up -d --wait --wait-timeout 300
curl --fail --silent --show-error http://127.0.0.1:8080/api/ready
```

Every service reports healthy and the last command answers with a status of `ready`. A migration never runs by itself. If one fails, fix the cause and run the same command again.

Create the first administrator. The command asks for the password twice.

<!-- on: control -->
```bash
dc --profile control run --rm core php artisan cdnf:admin:create --name='Operations Administrator' --email="$ADMIN_EMAIL"
```

You see `Administrator admin@example.com created.` Then open `https://control.ops.example.com/admin` from `ADMIN_NETWORK`.

## 7. Set up DNS in the control plane (control host) {#set-up-dns}

Store the platform zone, its two nameserver names, and the address they answer on. Then register the hidden primary. You can do both in the panel instead: see [system DNS identity](../../handbook/admin/infrastructure.md#system-dns-identity).

<!-- on: control -->
```bash
dc --profile control exec -T core php artisan cdnf:dns:identity:seed "$(cat <<JSON
{"platform_domain":"$PLATFORM_ZONE","proxy_hostname":"proxy.$PLATFORM_ZONE",
"nameservers":[{"hostname":"ns1.$PLATFORM_ZONE","ipv4":"$DNS_IP"},{"hostname":"ns2.$PLATFORM_ZONE","ipv4":"$DNS_IP"}],
"soa_primary":"ns1.$PLATFORM_ZONE","soa_mailbox":"hostmaster.$PLATFORM_ZONE",
"soa_refresh":3600,"soa_retry":600,"soa_expire":604800,"soa_minimum_ttl":300,"default_ttl":300}
JSON
)"
dc --profile control exec -T -e PDNS_API_KEY="$(sed -n 's/^PDNS_API_KEY=//p' .env.prod)" core \
  php artisan cdnf:dns:register-primary --transfer-endpoint="$CONTROL_IP:5300" \
  --nameserver="ns1.$PLATFORM_ZONE" --nameserver="ns2.$PLATFORM_ZONE"
for attempt in $(seq 1 60); do
  state=$(dc --profile control exec -T control-db psql -U cdnf -d cdnf -Atc 'select enabled, last_health_status from dns_clusters')
  [ "$state" = 't|healthy' ] && break
  sleep 5
done
echo "DNS primary: $state"
```

You see `DNS primary: t|healthy`. The platform zone is now rendered on the hidden primary.

## 8. Enroll the two nodes (control host)

Enrollment gives each node an identity and a token that works once. `edge-1` also gets its public service address. `dns-1` gets none.

<!-- on: control -->
```bash
enroll() {
  name=$1
  shift
  dc --profile control exec -T core php artisan cdnf:edges:enroll "$name" "$@" | tail -n 1 |
    python3 -c 'import json, sys; answer = json.load(sys.stdin); print("EDGE_ID=%s\nEDGE_BOOTSTRAP_TOKEN=%s" % (answer["edge_id"], answer["bootstrap_token"]))' \
    >> "/root/cdnf-kit/$name/node.env"
}
enroll dns-1 --country=SG --continent=AS
enroll edge-1 --country=DE --continent=EU --ipv4="$EDGE_IP"
grep -c '^EDGE_ID=' /root/cdnf-kit/dns-1/node.env /root/cdnf-kit/edge-1/node.env
```

Each file holds one `EDGE_ID`. Copy each folder to its node, then delete your copy of the keys and tokens:

<!-- on: control; not-run: needs SSH between your hosts -->
```bash
tar -C /root/cdnf-kit/dns-1 -cf - . | ssh "root@$DNS_IP" 'umask 077; mkdir -p /root/cdnf-kit && tar -C /root/cdnf-kit -xf -'
tar -C /root/cdnf-kit/edge-1 -cf - . | ssh "root@$EDGE_IP" 'umask 077; mkdir -p /root/cdnf-kit && tar -C /root/cdnf-kit -xf -'
rm /root/cdnf-kit/dns-1/edge-runtime.key /root/cdnf-kit/dns-1/node.env /root/cdnf-kit/edge-1/edge-runtime.key /root/cdnf-kit/edge-1/node.env
```

## 9. Prepare the node keys (DNS and edge host)

An edge host must have **no swap**, because its TLS keys may only live in memory. The cells refuse to start otherwise.

<!-- on: dns edge; not-run: changes the swap settings of the machine -->
```bash
swapoff -a
sed -i.before-cdnfoundry -E '/^[^#].*[[:space:]]swap[[:space:]]/ s/^/#/' /etc/fstab
test "$(wc -l < /proc/swaps)" -le 1
```

Put the keys in memory (`/dev/shm`). Create a recovery key for this node. The agent encrypts its stored copy of your sites with it.

<!-- on: dns edge -->
```bash
install -d -m 0750 /etc/cdnfoundry
install -d -m 0700 /etc/cdnfoundry/pki /dev/shm/cdnfoundry
install -m 0644 /root/cdnf-kit/edge-server-ca.crt /root/cdnf-kit/edge-identity-ca.crt /etc/cdnfoundry/pki/
install -m 0444 /root/cdnf-kit/edge-runtime.crt /dev/shm/cdnfoundry/edge-runtime.crt
install -o 10101 -g 10101 -m 0400 /root/cdnf-kit/edge-runtime.key /dev/shm/cdnfoundry/edge-runtime.key
(umask 077; openssl rand -hex 32 > /root/cdnf-kit/edge-state-encryption.key)
install -o 10101 -g 10101 -m 0400 /root/cdnf-kit/edge-state-encryption.key /dev/shm/cdnfoundry/edge-state-encryption.key
```

::: danger A reboot empties /dev/shm
Store a copy of the three files of each node in your secret store, and set up the [restore at boot](node-types.md#keys-after-a-reboot) before you rely on the host.
:::

## 10. Write the node environment files (DNS and edge host)

On both nodes:

<!-- on: dns edge -->
```bash
cd /opt/cdnfoundry
set_env_file /root/cdnf-kit/node.env
set_env CLICKHOUSE_URL "https://telemetry.$OPS_ZONE:8444"
set_env EDGE_STATUS_TOKEN "$(openssl rand -hex 32)"
set_env EDGE_CONTROL_CA_CERTIFICATE /etc/cdnfoundry/pki/edge-server-ca.crt
set_env EDGE_IDENTITY_CA_CERTIFICATE /etc/cdnfoundry/pki/edge-identity-ca.crt
set_env EDGE_RUNTIME_TLS_CERTIFICATE /dev/shm/cdnfoundry/edge-runtime.crt
set_env EDGE_RUNTIME_TLS_PRIVATE_KEY /dev/shm/cdnfoundry/edge-runtime.key
set_env EDGE_STATE_ENCRYPTION_KEY_FILE /dev/shm/cdnfoundry/edge-state-encryption.key
set_env LOG_HOST "$(hostname -s)"
set_env CDNF_TELEMETRY_POP "$(hostname -s)"
```

On the DNS host only, give PowerDNS its own API key, tell the agent where it is, and bind DNS to the public address. Binding one address leaves the resolver of the host on `127.0.0.53` alone.

<!-- on: dns -->
```bash
pdns_key=$(openssl rand -hex 32)
set_env PDNS_API_KEY "$pdns_key"
set_env EDGE_DNS_API_URL http://pdns-auth:8081
set_env EDGE_DNS_API_KEY "$pdns_key"
set_env DNS_BIND_V4 "$DNS_IP"
```

::: info Behind NAT
If the public address is not on an interface of the host, set `DNS_BIND_V4` to the private address, and on an edge host map the public address to it with `EDGE_GATEWAY_ADDRESS_MAP`, for example `{"198.51.100.40":"10.20.0.40"}`.
:::

## 11. Start the nodes (DNS and edge host)

The edge gateway reports its counters on port 9105 of the host itself. Keep that port private. The agent reaches it from a container, so allow the Docker bridges.

<!-- on: dns edge -->
```bash
cat > /usr/local/sbin/cdnf-firewall.sh <<'RULES'
#!/bin/sh
set -eu
iptables -w -N CDNF-HOST 2>/dev/null || iptables -w -F CDNF-HOST
iptables -w -A CDNF-HOST -i lo -j RETURN
iptables -w -A CDNF-HOST -i docker0 -j RETURN
iptables -w -A CDNF-HOST -i br-+ -j RETURN
iptables -w -A CDNF-HOST -p tcp --dport 9105 -j DROP
iptables -w -C INPUT -j CDNF-HOST 2>/dev/null || iptables -w -I INPUT 1 -j CDNF-HOST
RULES
chmod 0700 /usr/local/sbin/cdnf-firewall.sh
/usr/local/sbin/cdnf-firewall.sh
```

On the DNS host:

<!-- on: dns -->
```bash
dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }
dc config --quiet
dc --profile dns --profile edge pull
dc --profile dns --profile edge up -d --wait --wait-timeout 600
```

On the edge host:

<!-- on: edge -->
```bash
dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }
dc config --quiet
dc --profile edge pull
dc --profile edge up -d --wait --wait-timeout 600
```

Both commands return when every container is healthy. The first start can take some minutes, because the node downloads the GeoIP databases.

## 12. Check that it works

On the control host, wait until the edge is ready:

<!-- on: control -->
```bash
for attempt in $(seq 1 90); do
  status=$(dc --profile control exec -T core php artisan cdnf:edges:lifecycle status edge-1 | tail -n 1)
  echo "$status" | python3 -c 'import json, sys; s = json.load(sys.stdin); sys.exit(0 if s["listener_ready"] and any(e["published"] for e in s["endpoints"]) else 1)' && break
  sleep 10
done
echo "$status" | python3 -c 'import json, sys; s = json.load(sys.stdin); print("registered", s["registered"], "heartbeat", s["heartbeat_fresh"], "cells ready", s["cells_ready"], "of", s["cells_assigned"], "published", [e["published"] for e in s["endpoints"]])'
```

You see `registered True heartbeat True cells ready 8 of 8 published [True]`.

Now ask the DNS host, from any machine:

<!-- on: control -->
```bash
for attempt in $(seq 1 60); do
  answer=$(dig +short +time=2 +tries=1 "@$DNS_IP" "proxy.$PLATFORM_ZONE" A)
  [ "$answer" = "$EDGE_IP" ] && break
  sleep 5
done
dig +short "@$DNS_IP" "$PLATFORM_ZONE" SOA
dig +short "@$DNS_IP" "proxy.$PLATFORM_ZONE" A
curl --silent --output /dev/null --write-out '%{http_code}\n' "http://$EDGE_IP/"
```

You see the SOA record of your platform zone, then the address of `edge-1`, then an HTTP status code. The edge answers. It has no site for this name yet, so the code is an error code.

Once `dns-1` answers, create the glue records for `ns1` and `ns2` at the registrar of the platform zone, both pointing to the DNS host, and delegate the zone to them. Then [add your first domain](../../handbook/domain-user/index.md).

Last, clear the used enrollment token on each node. The agent keeps its identity in a volume.

<!-- on: dns edge -->
```bash
set_env EDGE_BOOTSTRAP_TOKEN ''
rm -f /root/cdnf-kit/edge-runtime.key /root/cdnf-kit/node.env
```

## If a step fails

| You see | Check |
| --- | --- |
| `config --quiet` names a variable | That line in `.env.prod`. A path must exist on a host that starts the service that uses it |
| A service stays unhealthy | `dc logs --tail=200 SERVICE` |
| `register-primary` never becomes healthy | `dc logs --tail=100 horizon pdns-primary` |
| The agent cannot enroll | The `edge-control` record, the server CA file, port 8443, and the clocks of both hosts |
| `dig` gets no answer | `dc logs --tail=100 edge-agent pdns-auth dnsdist` on the DNS host, and port 5300 from the DNS host to the control host |
| Cells exit at once | Swap is on, or the TLS key is not in `/dev/shm` |

## Next

- [Add monitoring, logs, and analytics](node-types.md#monitoring-and-logs). This small installation has none, so the panels say analytics is unavailable and DNS and HTTP keep working.
- [Turn on backups](maintain.md#back-up), then practise a restore.
- [Upgrade, restore, or remove a node](maintain.md).
