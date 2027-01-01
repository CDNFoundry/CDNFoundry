---
title: "Manual Compose: prepare hosts"
description: What every CDNFoundry host needs before the first docker compose command, with private networks, firewalls, certificates, and .env.prod.
---

# Prepare hosts, secrets, and the environment file

This page is the preparation that Fleet would do for you. Do it once for every host, then follow the [node type](node-types.md) of that host.

::: warning Checked against the files, not run
Only the `config --quiet` check of the template is run automatically. The host tuning, WireGuard, and firewall commands were checked against the scripts and were not run as written.
:::

## Each host

| Need | Detail |
| --- | --- |
| Linux | A 64-bit distribution that runs a current Docker Engine. A kernel of 5.9 or later is needed for the [packet filter](optional-features.md#packet-filter) |
| Tools | Docker Engine, Docker Compose v2, Git, OpenSSL, `python3`, `curl`, `dig`, `iptables`, `ss` |
| Clock | Synchronized (for example `systemd-timesyncd` or `chrony`). Certificates and signatures depend on it |
| Swap | Off on every host that runs the edge services, DNS hosts included |
| Size | See [hardware requirements](../../operations/hardware-requirements.md) |
| Release | The same release tag, checked out in `/opt/cdnfoundry` with `umask 022`, and the same verified `release-manifest.json` |

Raise the kernel network limits. Fleet runs this script, and it only raises values that are too low:

```bash
sh /opt/cdnfoundry/scripts/cdnfoundry_fleet/host-tuning.sh
```

A DNS host that binds DNS to `0.0.0.0` must first release port 53 from `systemd-resolved`. Binding one address avoids this. To bind the wildcard, set `DNSStubListener=no` in a file under `/etc/systemd/resolved.conf.d/`, point `/etc/resolv.conf` at `/run/systemd/resolve/resolv.conf`, and restart `systemd-resolved`. Check that the host still resolves names.

## Private network or WireGuard {#private-network}

A single control host, DNS hosts, and edge hosts need no private network between them: they speak TLS over public addresses. You need a private path only for these:

| Feature | Who must reach whom privately |
| --- | --- |
| [Application nodes](node-types.md#application-node) | Control and application nodes |
| [Database failover](node-types.md#database-members) | Control node, standby, witness, replica |
| [Two-node control plane](node-types.md#control-standby) | The two control nodes |
| [One cache per PoP](optional-features.md#peer-cache) | The edge hosts of one PoP |
| [Monitoring members](node-types.md#monitoring-members) | The monitoring hosts and the hosts they scrape |

A provider's private network or an existing VPN is enough. CDNFoundry does not encrypt traffic on it (the peer cache is the exception). If you have none, set up WireGuard between each pair that must talk.

On each of the two hosts create its own key. The private key never leaves the host:

```bash
(umask 077; wg genkey | tee /etc/wireguard/private.key | wg pubkey > /etc/wireguard/public.key)
```

Then write `/etc/wireguard/cdnf0.conf`. This example joins `control-1` (`192.0.2.10`) and `db-1` (`198.51.100.20`) with tunnel addresses `10.213.0.1` and `10.213.0.2`:

```ini
# On control-1. On db-1, swap the addresses and use control-1's public key.
[Interface]
PrivateKey = <contents of /etc/wireguard/private.key on this host>
Address = 10.213.0.1/32
ListenPort = 51830

[Peer]
PublicKey = <public.key of the other host>
AllowedIPs = 10.213.0.2/32
Endpoint = 198.51.100.20:51830
PersistentKeepalive = 25
```

```bash
systemctl enable --now wg-quick@cdnf0
ping -c 3 10.213.0.2
```

Open **UDP 51830** in your provider firewall from the other host's public address only. Use a range that no host already uses. Fleet uses `10.213.0.0/16`; see [how nodes connect](../../operations/node-connections.md).

## Firewall

Two different paths need two different rules:

| Listener | Where to filter |
| --- | --- |
| A port that Compose publishes with `ports:` | The `DOCKER-USER` chain. Docker forwards these past the `INPUT` chain, so `ufw` alone does not protect them |
| A port of a `network_mode: host` service (edge gateway, packet filter, cells in host network mode) | The `INPUT` chain |

In `DOCKER-USER`, match the original destination port, because Docker rewrites it:

```bash
iptables -I DOCKER-USER 1 -p tcp -m conntrack --ctorigdstport 5300 --ctdir ORIGINAL ! -s 198.51.100.20 -j DROP
```

Repeat for UDP where the port has UDP, and use `ip6tables` for IPv6. Keep containers working: let traffic from `docker0` and `br-+` through before you drop anything.

The port list for each node type is on [node types](node-types.md). The full list of listeners is in [services and ports](../../reference/services-and-ports.md).

### Keep the rules after a reboot

Put your rules in a script, such as `/usr/local/sbin/cdnf-firewall.sh`, that you can run many times, and run it from systemd after Docker:

```bash
cat > /etc/systemd/system/cdnfoundry-firewall.service <<'UNIT'
[Unit]
Description=CDNFoundry internal listener firewall
After=docker.service network-online.target
Wants=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/cdnf-firewall.sh

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now cdnfoundry-firewall.service
```

## Secrets and certificates

Create these on a protected administration machine, not on the hosts that serve traffic. Keep an encrypted copy off the hosts: a lost `APP_KEY` or CA key cannot be recreated.

| Secret | How to make it | Who holds it |
| --- | --- | --- |
| `APP_KEY` | `echo base64:$(openssl rand -base64 32)` | Control, application, and standby nodes |
| `EDGE_ARTIFACT_SIGNING_KEY` | `openssl rand -hex 32`. Never the value of `APP_KEY`: the first migration refuses that | Control, application, standby |
| Database, Valkey, PowerDNS, ClickHouse, Grafana passwords and `LOG_AUTH_TOKEN` | `openssl rand -hex 32` for each, all different | The hosts that run or use that service |
| `PDNS_API_KEY` of each DNS host, `EDGE_STATUS_TOKEN` of each edge host | `openssl rand -hex 32` on the host | That host |
| Metrics token file | `openssl rand -hex 32` | Control and monitoring hosts. Owner `root:82`, mode `0640` |
| Edge proxy secret file | `printf 'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "%s";\n' "$(openssl rand -hex 32)"` | Control and application nodes. `root:82`, `0640` |
| Valkey configuration file | one line `requirepass <REDIS_PASSWORD>` | Control nodes. `root:1000`, `0640` |
| Edge recovery key, one per edge host | `openssl rand -hex 32`, 64 characters | The edge host, in `/dev/shm`, and your secret store |
| Enrollment token, one per edge or hub | The control plane prints it once | That host, until it has enrolled |

`pdns-primary` and `pdns-auth` start through a wrapper that refuses a missing or development value and exits with code 78.

Certificates are private PKI that you create, plus public certificates that the gateways and CDNFoundry obtain by themselves:

| Certificate | Signed by | Name in it | Used by |
| --- | --- | --- | --- |
| Edge identity CA | itself | any | Signs agent and hub identities after enrollment. Its key is on the control node (`root:82`, `0640`) |
| Edge server CA | itself | any | Signs the private server certificates below. Its key stays offline |
| edge-control server | server CA | the host name in `EDGE_CONTROL_URL` | Control node |
| Edge runtime | server CA | a name you own for the node | Each edge host, key in `/dev/shm` |
| Object store node | server CA | the node's address | Each object store node |
| Usage database | server CA | the usage node's address | Usage node |
| Panel, telemetry, Grafana | public ACME (automatic) | the operator host names | Gateway. To use your own, see [management certificates](optional-features.md#own-certificates) |

The commands to create the CAs and server certificates are in [the small installation](small-installation.md#create-secrets). Add `-addext 'subjectAltName=IP:192.0.2.21'` instead of `DNS:` when the client connects by address. [Certificates](../certificates.md) explains renewal and rotation.

## The environment file

Every host has one `.env.prod` next to `compose.prod.yml`, mode `0600`. Start from `.env.prod.example` and change only what the host needs:

- Compose checks every required value in the file, also for services the host does not start. The placeholder values of the template are enough for those. They are never used.
- A file path only has to exist on a host that starts the service that mounts it.
- Every value of the file has an entry in the [configuration reference](../../reference/configuration.md). `CDNF_*_IMAGE` must be the `@sha256` references of the verified release manifest, never tags.
- `DB_CA_FILE` and `USAGE_DB_CA_FILE` name the CA of a remote PostgreSQL. When you have none, point both at the server CA file: the containers only need a file there.
- Keep a JSON value on one line. A value that contains `$` must be quoted with single quotes.
- After a change, recreate the service: `docker compose --env-file .env.prod -f compose.prod.yml --profile PROFILE up -d SERVICE`. A restart does not read the file again.

### The `EDGE_ANYCAST_*` values {#anycast-values}

Every `.env.prod` must contain these, also on hosts that never use anycast. A copy of `.env.prod.example` has them. A file you wrote yourself, or kept from an older release, must add them:

```ini
EDGE_ANYCAST_HEALTH=false
EDGE_ANYCAST_ADDRESSES=
EDGE_ANYCAST_STORE_LAG_SECONDS=60
EDGE_ANYCAST_HOLD_SECONDS=30
EDGE_ANYCAST_DISK_MIN_FREE_PERCENT=5
EDGE_ANYCAST_UPLINK_MBPS=0
EDGE_ANYCAST_UPLINK_SATURATED_PERCENT=95
EDGE_ANYCAST_UPLINK_SOURCE=/dev/null
```

These values leave the [anycast health signal](optional-features.md#anycast) off. Without them, `config` stops, because Compose mounts the file that `EDGE_ANYCAST_UPLINK_SOURCE` names.

The address lists (`MANAGEMENT_NETWORKS`, `*_ALLOWLIST`) are different: gateways read them from files. After you change one, run `./scripts/write-allowlists.sh .env.prod` and then `docker compose --env-file .env.prod -f compose.prod.yml kill -s USR1 caddy telemetry-gateway`.

Check the file before you start anything:

```bash
docker compose --env-file .env.prod -f compose.prod.yml config --quiet
```

It prints nothing and exits `0`. It does not check files, certificates, or the network. The template itself always passes, and CI runs this:

```sh test
docker compose --env-file .env.prod.example -f compose.prod.yml config --quiet
```

`config` without `--quiet` prints every secret. Do not save that output.
