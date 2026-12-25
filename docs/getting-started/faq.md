---
title: Frequently asked questions
description: Answers to the questions operators ask before and after they install CDNFoundry.
---

# Frequently asked questions

## First questions

### How do I run several edge hosts in one location, and how are visitors split between them?

Add each server as its own edge host, with its own public address. DNS gives each
visitor one address: a host in the visitor's country, else on the continent, else
any. A hash of the visitor's network picks among them, so the same network keeps
getting the same host. The split is not exactly equal.

Example, two hosts in Singapore:

```sh
./scripts/cdnfoundry-fleet add-node --node sin-2 --role edge --region asia --location singapore \
  --public-ipv4 192.0.2.80 --public-ipv6 2001:db8::80
./scripts/cdnfoundry-fleet node add --node sin-2 --country SG --continent AS
```

Expect `{"added": "sin-2", "role": "edge"}`. See
[Add a PoP](../operations/node-changes.md) and
[pool endpoints](../operations/pool-service-endpoints.md).

### How do they share one file? Is an object store used?

By default they do not share: each host keeps its own copy. With
[one cache per PoP](../operations/peer-cache.md) on, one host of the location
keeps each file and the others ask it over a private path. With three
hosts, your origin is asked for `photo.jpg` once instead of three times.

Hosts in different locations can share fetches too: with a
[regional cache tier](../operations/cache-tier.md), a few chosen hosts fetch for
all locations of their region.

No object store is used for this. The optional
[object store](../operations/object-store.md) keeps the platform's own list of
changes (and, if you choose it, copies of DNS zones), never your visitors' files.

### Do all edge hosts connect to each other? By tunnel or public address, and on which port?

No. There is no network that joins all of them. Only the hosts of one location
that share a cache connect to each other for files, and, if you turn it on, every
edge host connects to the hosts of the regional cache tier.

| Connection | Address and port |
| --- | --- |
| Shared cache, only between hosts of one location that has it on | A private address or the tunnel, never the public address: TCP `18601` to `18608`, encrypted with a certificate on both sides |
| [Regional cache tier](../operations/cache-tier.md), only when it is on | The public address of a tier host: TCP `18611` to `18618`, encrypted with a certificate on both sides |
| Health checks: each edge host tests the others | The others' public service addresses, TCP `80` and `443` |
| Configuration | Each host connects out to control, TCP `8443`. With a hub, to the hub on TCP `8443` |

For example, `sin-1` asks `sin-2` for a shared file on `10.10.0.12`, TCP `18601`.
With the [private network](../operations/node-connections.md) on, you enter no
address: Fleet uses a private network that both hosts prove, and otherwise a
WireGuard tunnel over their public addresses (UDP `51830` or the next free port).
Without it, you record each host's private address yourself. A host in another
location is never asked for the shared cache of a PoP. If the path stops working, each host
fetches from your origin itself. See
[One cache per PoP](../operations/peer-cache.md) and
[Services and ports](../reference/services-and-ports.md).

### What is a hub for, and do I need one?

A hub is a relay: it fetches the list of changes once and serves it to the edge
hosts near it, so 100 hosts in Europe do not all ask a control server far away.
It serves no visitors and holds no certificate keys. Edge agents still use
control's per-host files to serve, unless a host is set to follow the list.

You do not need one for a small fleet. Without a hub every host reads control
directly, and if a hub stops they go back to that. See
[Regional hubs](../architecture/regional-hubs.md).

### Why more than one control database?

One is a supported setup: if it stops, websites and DNS keep serving, but you
cannot change anything, and a lost disk means restoring a backup. A second copy
shortens that. For example, `control-1` in Frankfurt dies and you promote
`control-2`, or [automatic failover](../operations/database-failover.md) does it
with a standby and a third server that only votes. You choose one of the two
ways: [standby you promote](../operations/control-plane-high-availability.md) or
automatic failover.

### What must I do by hand, and what does Fleet do?

Fleet installs the services on your servers, deploys releases, creates internal
certificates and keys, enrolls edge hosts, and, with a guided install, sets up the
DNS primary and the platform identity. By hand you:

- provide Linux servers you can reach over SSH;
- create the management DNS names at an outside DNS provider;
- set nameservers and glue at your registrar, and ask each domain owner to do the same for their domain;
- open the ports in your provider's firewall;
- keep the Fleet vault and its password safe, and test a restore;
- create users, assign domains, and test the public path.

For example, after a guided install you still add the two nameserver glue records
at your registrar; `dig +trace www.example.com` shows the CDN address when the
delegation works. See [Choose a path](../deployment/index.md#choose-a-path) and
[verify and hand over](../deployment/verify-and-handoff.md).

### My origin is down: since when?

Open the record's row menu and choose **Origin health**. It shows **Down for** with
the start time, or **Failing for** when only some regions fail, and the last 10
down times. For example, **Down for** 12 minutes means every fresh check has failed
since then. Times are as exact as the scheduled check interval. The API returns
`failing_since` from `GET /api/domains/{domain}/dns/records/{record}/origin/health`.
See [How long an origin has been down](../guides/proxy-and-origins.md#how-long-an-origin-has-been-down).

### Can one wrong click take every site offline?

Not by itself. If you drain the last edge host that serves a pool, the panel
refuses, says how many domains depend on it, and asks you to type its name. See
[what protects the platform from a mistake](../operations/safeguards.md).

### I cannot sign in as administrator any more. What now?

Recover the account on the control host. For example, after a lost phone:

```sh
docker compose --env-file .env.prod -f compose.prod.yml exec core \
  php artisan cdnf:admin:recover admin@example.com --reset-two-factor
```

Use `--password` for a forgotten password. Every API token of that account is
revoked. See [Account protection](../guides/account-protection.md).

### Do I need a ClickHouse cluster?

Not to start. One ClickHouse server is the normal setup, and if it stops,
websites and DNS keep serving while analytics say the data is unavailable. A
cluster keeps a second copy of request logs and traffic history. See
[Telemetry through hubs and a ClickHouse cluster](../operations/clickhouse-cluster.md).

## Trying and installing

### Do I need many servers to try it?

No. One control host and one PoP are enough to serve a domain. Use the
[quick start](index.md). A production setup needs more, see the
[production guide](../deployment/production-quick-start.md).

## How it behaves

### Does customer traffic pass through Laravel?

No. DNS answers come from DNSdist and PowerDNS. HTTP traffic goes to the edge
gateway and OpenResty cells. Laravel only stores what you want and sends it out.

### What happens if the control plane goes down?

DNS and edges keep serving the last valid state they hold. You cannot make
changes until control returns. For a standby control node, see
[high availability](../operations/control-plane-high-availability.md).

### Why did my change not show up straight away?

Changes are applied in the background. The panel and the API return an
operation. Watch the operation, then test the public path. See
[Revisions and operations](../concepts/revisions-and-operations.md).

### Which TLS validation does it use?

DNS-01 only. It issues a certificate when a hostname first becomes proxied. A
domain that is DNS-only gets no certificate.

### Can one hostname have two origins?

Yes. It can have a backup origin, or, where the administrator offers them, origin
pools that share requests by weight and location. See
[Origin pools](../guides/proxy-and-origins.md#origin-pools).

### Can I point an origin at a private address?

No. Loopback, link-local, metadata, multicast, and platform addresses are
rejected, and the name is checked again before each connection.

### Does it stop a large DDoS attack?

No. It limits requests per client, domain, and cell. It does not remove
traffic that fills your uplink. Use your network provider for that.

### Where is my data kept?

On your servers. PostgreSQL holds desired state and ClickHouse holds telemetry.
The platform does not send customer traffic or telemetry to an outside service.

## Support and security

### Can I get paid support?

Yes. The CDNFoundry team offers paid support for teams that run CDNFoundry in production. Email
<cdnfoundry@gmail.com> to talk about your setup. Community help is available through
[GitHub issues](https://github.com/CDNFoundry/CDNFoundry/issues).

### How do I report a security problem?

Follow [Report a vulnerability](../security/reporting.md).
