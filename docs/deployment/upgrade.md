---
title: Upgrade and rollback
description: Upgrade a running CDNFoundry fleet to a new release with Fleet or by hand, in a safe order with a backup first, and know when to roll back or restore.
---

# Upgrade and rollback

This page shows how to move a running fleet to a new release, check it, and go back if needed.

For example, you run 2.10.0 and want 2.11.0. Hosts change one at a time, and if the first one fails its health check, the rest stay as they are. Everyone with a running fleet needs this for each release.

**Role:** the operator who holds the Fleet vault, or root on each host.

**You need:** a working fleet, your checkout on the target release tag (`git fetch --tags && git checkout vX.Y.Z`), and a verified off-host backup.

::: danger Compatibility with installations before 2.x
There is no in-place upgrade from 1.x or 0.x. Install a fresh 2.x fleet using the
[production quick start](production-quick-start.md). Do not point 2.x images at
a legacy database or volumes. The [v2.0.0 release notes](../operations/releases/v2.0.0.md)
record the original compatibility boundary. This page covers updates within 2.x.
:::

::: danger Keep durable state
Never remove named volumes. Never regenerate encryption keys or certificate authority keys. Never run a destructive database refresh. Roll images back only when no incompatible migration ran.
:::

## Before the change

1. Pin the current and the target immutable image references. Verify the target [release evidence](../operations/software-supply-chain.md#verify-a-release).
2. Create an encrypted off-host control backup and verify that it restores.
3. Keep copies of `.env.prod`, `APP_KEY`, the artifact signing key, both private certificate authority keys, the listener identities, the Restic password, and any custom TLS material you hold outside CDNFoundry. Recovery needs all of them, not only PostgreSQL.
4. Validate the target Compose file and every generated node bundle.
5. Read the release's migrations. Changes to fields used by both versions must be expand-then-contract. Laravel and PowerDNS migrations are separate and explicit.

**Check:** you can name the backup snapshot and the previous release you would return to.

## Order

The order preserves serving capacity. Running edge and DNS runtimes retain
their last valid configuration when a replacement fails validation. Host or
network loss and expired certificates can still interrupt service; keep enough
healthy targets available while changing one host at a time.

**Fleet** decides the order:

1. **Images on every host.** Pre-pull runs on all hosts that will change, side by
   side, and checks each digest. While any one of them still lacks its images, no
   host is uploaded to or restarted.
2. **One host at a time:** DNS hosts, combined DNS and edge hosts, edges, the
   usage database host, control (a standby first, then a planned switchover, then
   the old active node), then monitoring. The first changed host acts as the
   canary: if it fails its health gate, the roll stops. Each PoP
   [leaves DNS](../operations/fleet-engine.md#pops-leave-dns) before its restart
   and returns after its health gate, which adds about 6 minutes per PoP.

**By hand,** without Fleet, follow the order in
[manual Compose upgrade](manual/maintain.md#upgrade): images on every host first,
then control migrations, then one DNS host or edge at a time.

Afterwards, verify health, readiness, the operations list, and the acceptance
checks below.

<DocTabs :labels="['Fleet CLI', 'Fleet web', 'Manual Compose']">
<template #tab-1>

Show the plan first. It changes nothing.

On first use, Fleet can pause here while it downloads its release verifier.
If the plan takes time to appear, [check the download progress](../troubleshooting/by-symptom.md#fleet-waits-at-show-the-plan).

```sh
./scripts/cdnfoundry-fleet upgrade --plan-only
```

The output lists the profile, whether the release holds an irreversible migration, each image and config that changes, and the steps for each node. Then apply it. Fleet asks you to confirm (or pass `--yes`):

```sh
./scripts/cdnfoundry-fleet upgrade
```

Fleet builds the release from your checkout and the published images, verifies its signature, then pre-pulls, uploads, validates, activates, and health-checks the nodes in the [order above](#order). Nodes whose images and configs do not change are not restarted. If you sign releases yourself, pass `--manifest FILE` (and `--key-file` for a key other than the trusted one).

**Expected result:** every step ends `ok` and Fleet records the new release. If activation or the health gate fails, that node returns to its previous bundle, the roll stops, and the previous release stays on record. Fix the cause and [run it again](#rerun).

</template>
<template #tab-2>

Open **Upgrade** in the local Fleet web page (`cdnfoundry-fleet web`, bound to `127.0.0.1`). Choose **Show the plan for vX**. Follow the page to apply the plan.

**Expected result:** the page shows the new running release.

</template>
<template #tab-3>

Without Fleet, follow the upgrade steps in [manual Compose upgrade](manual/maintain.md#upgrade). In short: set the same `CDNF_RELEASE` on every host, run `config --quiet` and `pull`, run the `migrate` service on control, run `pdns-migrate` where `pdns-db` runs, then replace and verify one host at a time.

</template>
</DocTabs>

For a fleet of many hosts, roll the release out in waves with a halt on a failure or a limit: see [Roll a release out in waves](../operations/fleet-waves.md).

## Run a stopped upgrade again {#rerun}

Run the same command, or apply the same plan in Fleet web. Fleet keeps a journal
of finished steps.

- A failed image pull changes no host. The rerun pulls what is missing, and the
  other hosts still wait until every host has its images.
- A host that passed its health gate and was not rolled back stays finished. It
  is not upgraded again.
- The host that failed runs all its steps again. When the release forbids mixed
  versions, the hosts that were rolled back with it run again too.
- A dropped SSH connection resumes after the last finished step.
- Progress is discarded when the plan or any rendered bundle changed since the
  failed run: another target release, a different set of steps, or changed
  configuration, for example after you edit a node. Every step then runs again.

This is the behavior from 2.4.1. The details are in
[parallel preparation](../operations/fleet-engine.md#parallel-preparation).

## Airgap upgrade {#airgap-upgrade}

Use this when a host cannot download an image, because it has no route to the registry or the registry refuses it. You
download the image on another machine, and Fleet copies it to the hosts as a file.

For example, `control-1` gets `403 Forbidden` from `quay.io`, and the upgrade stops at `control-1:prepull`. No host has
changed, so the sites keep working. You save that one image on your laptop and run the upgrade again with the file.

You do not need this when every host can pull its images.

**You need:**

- The Fleet CLI. Fleet web cannot take an image file.
- A Fleet machine with internet access. Fleet still verifies the release online.
- Docker's containerd image store on the hosts and on the machine that saves the image. It keeps the digest that Fleet
  checks. `docker info` lists `io.containerd.snapshotter.v1` under the storage driver when it is in use.

**1. Save the image.** The error names it, as `could not pull REPOSITORY@sha256:DIGEST`. On a machine that can reach the
registry and has the same CPU type as your hosts, run:

```sh
docker pull REPOSITORY@sha256:DIGEST
docker tag REPOSITORY@sha256:DIGEST REPOSITORY:offline
docker save -o image.tar REPOSITORY:offline
```

Keep `REPOSITORY` exactly as the error shows it, for example `quay.io/coreos/etcd`.

On a machine with another CPU type, such as a Mac with an Apple chip and `amd64` hosts, replace the first command with
these two. The file then holds both types, and each host uses its own:

```sh
docker pull --platform linux/arm64 REPOSITORY@sha256:DIGEST
docker pull --platform linux/amd64 REPOSITORY@sha256:DIGEST
```

Do not add `--platform` to `docker save`. The file then loses the digest that Fleet checks.

**Expected result:** `image.tar` exists. Copy it to the Fleet machine if you saved it somewhere else.

**2. Run the upgrade with the file,** from the checkout on the target release:

```sh
./scripts/cdnfoundry-fleet upgrade --image-archive image.tar
```

Repeat `--image-archive` for each file when hosts lack several images.

**Expected result:** the log shows `loaded image.tar` for each host that changes. Fleet still tries the registry, then
accepts the loaded image because its digest matches. The upgrade continues in the [normal order](#order).

**If it does not work:**

- **It stops at another image.** Save that image too, and pass both files.
- **It stops at the same image.** The digest was lost, or the repository name differs. Check the image store and the
  name, then save the file again.
- **You loaded the image on the host yourself.** That is not enough. Fleet runs `docker pull`, which asks the registry
  even when the image is present, and accepts the local copy only with `--image-archive`.
- **You use a registry mirror.** Docker's `registry-mirrors` setting covers Docker Hub only, not `quay.io` or `ghcr.io`.
- **`No module named 'cryptography'`.** Run Fleet with its own Python. See
  [A Fleet command says No module named](../troubleshooting/by-symptom.md#fleet-no-module).

To update one component this way, see [Hosts without registry access](../operations/security-updates.md#offline).

## Upgrade notes for integrations {#integrations}

Check these if scripts or receivers outside CDNFoundry read its output and you
are coming from a release older than 2.3.0.

- **Log push:** batches are now plain newline-delimited JSON
  (`application/x-ndjson`) with no `Content-Encoding`. A receiver that always
  decompressed the body must stop. The HTTPS signature covers the body as sent.
  S3 object keys now use the domain's hostname. See
  [delivery format](../guides/log-push.md).
- **Usage CSV export:** the columns identify the domain by hostname (`domain`),
  and the file is named `usage-<hostname>.csv`. The JSON export still returns
  `domain_id`. Match on the field your script uses. See
  [usage exports](../guides/analytics.md#usage-rollups).

## From 2.5.0 to 2.5.1 {#from-2-5-0}

- **Edge host resources:** production defaults rise to 1 CPU for each cell, 1 CPU and 1 GiB for the edge agent, and
  2 CPUs and 1 GiB for the edge gateway. Check [hardware requirements](../operations/hardware-requirements.md), or set
  the variables in [configuration](../reference/configuration.md) before the rollout.
- **Database:** three Laravel migrations add a missed row count and late row settings for Log Push, and allow one
  unfinished export per user. Three ClickHouse migrations add the served domain of DNS events, the arrival time of raw
  events and an hourly usage table; run them with telemetry, as in [Order](#order). All only add.
- **Fleet:** upgrade the Fleet checkout first. It restarts or reloads services whose mounted files changed, including
  ClickHouse user grants.
- **Totals:** a range now counts every whole UTC hour it touches, so a total can differ from the one 2.5.0 showed.

## From 2.12.0 to 2.15.0 {#from-2-12-0}

There is no 2.13 or 2.14: go from 2.12.0 to 2.15.0 directly.

- **Fleet:** check out `v2.15.0` in the Fleet checkout first, then upgrade as usual. Each PoP now leaves DNS before it restarts, which adds
  about 6 minutes per PoP. See [PoPs leave DNS](../operations/fleet-engine.md#pops-leave-dns).
- **Database:** three migrations add one setting and a few columns.
- **PostgreSQL 18.7:** it starts on the same data, with no dump or restore. Releases before 18.7 could in rare cases leave a damaged
  search index. If a search in a panel misses an entry that the list shows, rebuild the index, for example
  `REINDEX INDEX CONCURRENTLY domains_name_search_trgm;`.
- **ClickHouse:** one migration adds the key exchange to stored requests and an hourly table for the TLS dashboard. The dashboard fills
  from the upgrade on.
- **Request metrics rise.** Since 2.11.0 Prometheus missed the requests of domains that keep every log row. Request rates in Grafana
  go up after the upgrade although the traffic is the same. Compare them with the usage page, and adjust alert limits you set yourself.
- **Signing key:** if `EDGE_ARTIFACT_SIGNING_KEY` is missing or equals `APP_KEY`, the installation keeps working and shows a warning.
  See [Leave a key shared with `APP_KEY`](../operations/signing-key-rotation.md#shared-key).
- **Origins:** saved origins keep their certificate setting and use both key exchanges, as before. New origins in the panel verify the certificate.
- **Key exchange of one origin:** an edge that still runs 2.12.0 ignores this setting. Upgrade the edges before you depend on it.
- **Encryption between hosts:** nothing changes until you run `cdnfoundry-fleet network apply --encrypt on`.
- **Manual Compose:** services have a read-only root file system and a process limit now. If you mount your own files or add a plugin in
  a service, compare your `compose.override.yml` with [Container filesystems](../reference/services-and-ports.md#container-filesystems).
- **New alerts** run on trial: they are visible in Grafana and notify nobody until you
  [turn them on](../operations/grafana.md#trial-alerts).

## From 2.11.0 to 2.12.0 {#from-2-11-0}

- **DNS-only hosts:** a host with the `dns` role now runs a small agent that sets up its transfer key and zones. The
  upgrade enrolls each `dns` host and starts the agent, so zones added while it had none arrive then. Compare its answer
  for a new domain with another DNS node after the upgrade. See [DNS nodes](../operations/dns-nodes.md#add-a-node).
- **Fleet:** check out `v2.12.0` in the Fleet checkout first, then upgrade as usual.
- **Database:** the migrations add columns, tables and settings, and remove notices that no worker delivered.
- **ClickHouse:** the migrations add search indexes, sorted copies for searches, an hourly table of refused requests and one
  column. The reader account gets access to the new table.
- **ClickHouse disk space:** stored request events grow over the seven days after the upgrade, because each new one is also kept
  in two sorted copies that [Investigate](../guides/investigate.md) searches. In a test with 10 million requests they took 69 %
  more space. The copies are made also while Investigate is off. Check the free space on the ClickHouse host first: when less
  than 15 % is free, the oldest telemetry is dropped. See
  [Telemetry disk budget](../operations/runbooks.md#telemetry-disk-budget).
- **Response times:** days from before the upgrade keep their old form and stay slower to read. A long range over thousands of
  domains gets its full speed once the whole range is newer than the upgrade, for example 30 days later for a 30-day range.
- **Control and edges together:** security event counts after a cell restart, and limits behind trusted proxies, need both
  the control plane and the edge nodes on 2.12.0. A proxied wildcard record waits until every enabled edge can serve it.
- **API tokens limited to domains:** review them. In 2.11.0 such a token could reach the other domains of its owner after
  every domain it was limited to had been deleted.
- **DNS records:** an NS record for the domain itself, a TXT value with a line break, and two redirects that send visitors in
  a circle are now refused when you save them.
- **Webhooks and S3 log push:** a public address must use HTTPS. Change a public destination that still starts with `http://`
  before the upgrade; its deliveries fail afterwards. A private address needs an entry in the origin safety allow-list.
- **Your own proxy in front of the panel:** when you use management networks, it must send `X-Forwarded-For`. A request with
  another forwarding header but no valid client address is refused. See [Hardening](../security/hardening.md).
- **Measurements and manual origin tests:** both need the origin health-check worker, and an upgrade does not start it. When you turn
  on Internet Intelligence, active origin monitoring or manual tests, run `cdnfoundry-fleet configure-origin-probe --mode enabled`
  and then `cdnfoundry-fleet reconcile-origin-probe`. Without Fleet, start the `origin-probe` profile, see
  [Manual Compose](manual/optional-features.md#scanner-and-probe). Without the worker the panel says **No edge can measure** and names these commands.
- **New capabilities:** nothing optional is on after the upgrade, Investigate included. **Settings → Optional features** lists
  each one and where to turn it on.
- **Horizon memory:** the default limit of the Horizon container is now 3 GiB (`HORIZON_MEMORY`). Its idle workers use
  about 2 GiB, so under the old limit of 1.5 GiB part of them went to swap, and a host without swap lost workers. Remove a
  lower `HORIZON_MEMORY` you set yourself.

### Which feature works during the upgrade {#compatibility-2-12-0}

During an upgrade the control plane is new while some edges are still old. For example, you give a record an origin pool, but one
edge still runs 2.11.0. That edge goes on using the record's own origin, and starts to use the pool once it is upgraded. You do not
save anything again.

The first column names the switch in **Platform settings**. Every switch that is new in 2.12.0 is off after the upgrade.

| Feature | After the upgrade | An edge that still runs 2.11.0 | What to do |
| --- | --- | --- | --- |
| Investigate, outside domain lookups | New, off | Not involved | Turn it on when the control host and ClickHouse are upgraded |
| Tor exit relays, Spamhaus DROP, Phishing.Database | New, off | Not involved, the lists are labels in the panel | Turn it on at any time |
| Let domains act on listed networks | New, off | Does not act on the lists | Upgrade the edges first |
| Domain users can add OpenTelemetry destinations | New, off | Not involved | Turn it on when the log pusher is upgraded |
| Internet Intelligence, public routing data | New, off | Is not asked to measure | Upgrade the edges and start the origin check worker |
| Verified crawlers | New, off | Still challenges the crawler | Upgrade the edges first |
| Virtual patches | New, off | Records nothing | Upgrade the edges first |
| Origin pools (LB) | New, off | Uses the record's own origin | Upgrade the edges before you depend on a pool |
| Wildcard records | New, off | A proxied one is refused with the reason while such an edge is enabled | Upgrade every edge, then add it |
| Error pages in the visitor's language | New, off | Shows its page in English | Upgrade the edges first |
| Full snapshots and removal of old change log entries | New, off | Not involved until you turn them on | Turn them on after every edge is upgraded |
| Redirect HTTP to HTTPS | As you set it | Redirects also a hostname that has no certificate yet | Turn it on after every edge is upgraded |
| Every other switch | As you set it | Works as before | Nothing |

::: danger Before you roll an edge back to 2.11.0
Delete each proxied record whose name starts with `*`, or change it to DNS only, and wait until the edges have the change. The
gateway of 2.11.0 does not start while the edge holds such a record, and then the edge serves no domain at all.
:::

After a roll back the domains go on working on the upgraded database. A record with a pool uses its own origin again.

This was run on test containers with traffic: 2.11.0 installed, the control host upgraded, the features turned on with the old edge,
then the edge upgraded, then everything rolled back. A large fleet that runs both releases for days was not tested.

## From 2.10.0 to 2.11.0 {#from-2-10-0}

- **Fleet:** check out `v2.11.0` in the Fleet checkout first, then upgrade as usual. Fleet trusts one new release image,
  `control-db`, which only database failover and connection pooling use.
- **Every node:** upgrade all control and application nodes in one go. A node that still runs 2.10.0 does not enforce a
  freeze, and its audit pruning fails once entries are chained.
- **Database:** the migrations only add columns, tables, indexes and vacuum settings. The panel search indexes need the
  PostgreSQL extension `pg_trgm`. The migration creates it. On a PostgreSQL server you operate, the CDNFoundry database
  user needs the `CREATE` right on its database, or an administrator creates the extension first.
- **ClickHouse:** three migrations add columns and tables and replace some views, and ClickHouse restarts once for a changed user profile.
  Edges keep request records in their buffer during the restart.
- **Edges:** upgrade the control plane and the edge agents to get usage from edges with many domains. An edge that still
  runs 2.10.0 cannot check an IPv4 nameserver address, so change the platform DNS identity after the edges are upgraded.
- **DNS-only hosts:** if a host has the `dns` role and you use the default zone transfers, compare its answer for a newly
  added domain with another DNS node. The role runs no edge agent to set up new zones. Change it to `dns-edge` with
  `node change-role` if the answer is missing.
- **API clients:** a call that would leave nothing serving answers `409` with `last_serving_path` or `last_dns_primary`
  until it sends `confirm_name`. A new platform rule that blocks or challenges starts in shadow mode, and
  one sent with `enforce` answers `409` with `rule_starts_in_recording` until it names its ruleset. See
  [What protects the platform from a mistake](../operations/safeguards.md).
- **Manual Compose:** add the `EDGE_ANYCAST_*` values, and the other new keys, from `.env.prod.example` to each
  `.env.prod`. Their defaults keep every new part off.
- **New capabilities:** nothing optional is on after the upgrade. Turn each one on from its own page.

## From 2.9.0 to 2.10.0 {#from-2-9-0}

- **Fleet:** check out `v2.10.0` in the Fleet checkout first, then upgrade as usual.
- **Database:** no migration.
- **Configuration:** the Horizon container gets a 1.5 GiB memory limit. Set `HORIZON_MEMORY` only if you run more
  Horizon workers than the defaults.
- **Backups:** after the upgrade, take one backup, check that the next prune succeeds, and acknowledge the backup
  failures of 2.9.0 in **Operations**.

## From 2.8.6 to 2.9.0 {#from-2-8-6}

- **Fleet:** check out `v2.9.0` in the Fleet checkout first, then upgrade as usual. Fleet 2.9.0 renders the new
  variables, all off by default, and trusts the new `lightning-stream` release image.
- **Database:** the migrations add the change log, hub, recompile, certificate authority and key epoch tables and
  columns. They only add tables and columns and remove nothing.
- **Configuration:** Fleet stops rendering `ACME_ORDER_BUDGET_PER_HOUR`, `ACME_RENEW_BEFORE_DAYS`,
  `ACME_CHALLENGE_LIFETIME_MINUTES`, `ACME_DNS_TTL`, `ACME_INITIAL_JITTER_SECONDS`, `TLS_EXPIRY_ALERT_DAYS` and
  `MMDB_STALE_HOURS`. The migration copies their values into Platform settings first.
- **Backups:** after the upgrade, take one backup and acknowledge the backup failures of 2.8.6 in **Operations**.
- **New capabilities:** nothing new is on after the upgrade. Turn each one on from its own page.

## From 2.8.4 to 2.8.5 {#from-2-8-4}

- **Fleet:** check out `v2.8.5` in the Fleet checkout first, then upgrade as usual. Fleet 2.8.5 reads the security
  patch status feed from the `autopatch/status` branch.
- **Images:** the project images are rebuilt, so their services restart during the rollout. No third-party image
  changes.
- **Database and configuration:** nothing changes.

## From 2.8.2 or 2.8.3 to 2.8.4 {#from-2-8-3}

- **Fleet:** check out `v2.8.4` in the Fleet checkout first, then upgrade as usual. Fleet 2.8.4 verifies the release
  with the Sigstore trusted root in the checkout, so the Fleet machine no longer needs to reach
  `tuf-repo-cdn.sigstore.dev`. It still needs HTTPS access to `api.github.com`, `github.com`, and `ghcr.io`.
- **Images:** from 2.8.2, the release pulls new images for valkey, loki, and postgres, as 2.8.3 did. From 2.8.3, no
  image changes. The core image is rebuilt with the updated PHP dependencies and sqlite-libs, so the control services restart.
- **Database and configuration:** nothing changes.

## From 2.8.1 to 2.8.2 {#from-2-8-1}

- **Fleet:** check out `v2.8.2` in the Fleet checkout first, then upgrade as usual.
- **Images:** the release pulls new images for Grafana, PowerDNS, caddy, and the helper containers. Their services
  restart during the rollout.
- **Database and configuration:** nothing changes.

## From 2.8.0 to 2.8.1 {#from-2-8-0}

- **Fleet:** check out `v2.8.1` in the Fleet checkout first, then upgrade as usual. Fleet 2.8.1 verifies the release
  with a pinned cosign build that it downloads once, so the Fleet machine needs no Docker. It needs HTTPS access to
  `api.github.com`, `github.com`, `tuf-repo-cdn.sigstore.dev`, and `ghcr.io`. See
  [Security patches](../operations/security-patches.md#fleet-verification).
- **Fleet web:** **Security patches** is now part of the **Security** page.
- **Edges:** the edge **Cells** table shows **Cache size** after each edge runs 2.8.1; until then it reads
  *Not reported*. **Edge Capacity is degraded** clears once the control node runs 2.8.1.
- **Database:** no migration.

## From 2.7.0 to 2.8.0 {#from-2-7-0}

- **Fleet:** upgrade the Fleet checkout first, then roll out the release as usual. Fleet now verifies the release tag
  signer and the CI-signed release manifest, so the Fleet machine needs Docker (to run the pinned cosign image) and HTTPS
  access to `api.github.com` and `ghcr.io`. The first verified release pins `security/allowed_signers` in the vault.
- **Database:** one control database migration adds the `security_patch_runs` table for the patch reports Fleet sends.
  It only adds.
- **Security patches:** nothing to do. Automatic installs stay off until you turn them on; see
  [Fleet web: Security patches](../operations/fleet-web.md#security-patches).

## From 2.6.3 to 2.7.0 {#from-2-6-3}

- **Fleet:** upgrade the Fleet checkout first, then roll out the release as usual.
- **Database:** one control database migration adds the **Account limits** settings group with its defaults: 100
  domains and 20 unverified claims per domain user, 10,000 DNS records and 1,000 proxied records per domain, 1,000
  firewall rules per domain, 50 request rules per type, and 120 API writes to one domain each minute. It only adds.
- **Behavior:** the limits refuse only growth. A user or domain already over a cap keeps what it has, but cannot add
  more until it is under the cap or an administrator raises it in **Platform settings**, under Account limits.
  Administrators are not held to the domains per user cap. Over a cap the API answers `409 account_limit_reached`,
  and over the write rate `429`.
- **API:** a path ID that cannot be a record ID now answers `404 not_found` where it used to answer `500`, and several
  malformed bodies answer `422`. No endpoint or field changes.
- **Assistant:** it answers in English.

## From 2.6.2 to 2.6.3 {#from-2-6-2}

- **Fleet:** upgrade the Fleet checkout first, then roll out the release as usual.
- **Database:** one control database migration adds `disk_minimum_free_percent` (15) to the telemetry settings. A
  ClickHouse migration drops the system log tables that `system-logs.xml` turns off and the copies ClickHouse renamed
  during earlier upgrades. Nothing reads them; on a fleet that ran older releases this frees disk space.
- **ClickHouse accounts:** the control-plane writer (`cdnf_zones`) gains read access to disk space and part sizes, and
  may drop partitions of the telemetry tables and of ClickHouse's own logs. No password changes.
- **Behavior:** when free space on the ClickHouse disk is under the minimum, the oldest telemetry is dropped. Check
  free space on the ClickHouse host before the upgrade: a disk already under 15 percent free loses its oldest telemetry
  within five minutes of the upgrade. Raise or lower the minimum in **Platform settings**, under Telemetry retention
  and privacy. See [Telemetry disk budget](../operations/runbooks.md#telemetry-disk-budget).
- **Usage:** hourly rows built before the upgrade that show `corrected` only because DNS queries were added keep that
  status. New hours become `reconciled` when the counters agree.

## From 2.6.1 to 2.6.2 {#from-2-6-1}

- **Fleet:** upgrade the Fleet checkout first, then roll out the release as usual.
- **Database:** no migration is new.
- **Runtime:** no setting, endpoint or runtime behavior changes. The release exists to publish the 2.6.1 code under a
  signed tag that GitHub verifies; check it with `git tag -v v2.6.2` after `git fetch --tags`.

## From 2.6.0 to 2.6.1 {#from-2-6-0}

- **Fleet:** upgrade the Fleet checkout first, then roll out the release as usual.
- **Database:** no migration is new.
- **API:** no endpoint, field or error code changes. The OpenAPI contract now describes more of each operation, so a
  client generated from it gains summaries, tags and typed fields.

## From 2.5.2 to 2.6.0 {#from-2-5-2}

- **Fleet:** update the Fleet checkout first, from the new address. An existing clone follows the redirect; to set the
  address, run `git remote set-url origin https://github.com/CDNFoundry/CDNFoundry.git`.
- **Images:** the release images come from `ghcr.io/cdnfoundry/cdnfoundry-*`. Every CDNFoundry image reference
  changes, so the upgrade recreates each service that runs one: the control services, the edge cells, agent and gateway,
  and the GeoIP updater on every host. DNSdist, PowerDNS and the other upstream images keep running.
- **Hosts:** each host must reach `ghcr.io` as before. No login is needed; the images are public.
- **Rollback:** rolling back to 2.5.2 or older uses that release's images at their original name, which stay published.
  See [Image registry](../operations/software-supply-chain.md#image-registry).
- **Manual Compose installs:** set the `CDNF_*_IMAGE` values to the new name with the digests of the release manifest.
- **Database:** no migration is new.

## From 2.5.1 to 2.5.2 {#from-2-5-1}

- **Fleet:** upgrade the Fleet checkout first. The fixes to the upgrade itself come from the checkout, not from the images.
- **Restarts:** the first upgrade with 2.5.2 has no record of what each service loaded, so it restarts or reloads every
  service with mounted files once, DNS included. Change one DNS node at a time and keep the other one answering. See
  [Fleet engine](../operations/fleet-engine.md).
- **Host settings:** the upgrade applies the host network settings on every host, edge hosts included.
- **DNSdist:** the image changes to 2.1.4 for a security advisory.
- **Database:** no migration is new.
- **Upload scanner:** a scanner whose signature updater stopped on 2.5.1 starts it again with the new Compose file. The
  update servers can still refuse it during their cool-down period.

## From 2.4 to 2.5 {#from-2-4}

- **Database:** Laravel migrations add upload scanning settings, update requests and upstream release records. One
  ClickHouse migration adds inspection fields to edge events; run it with telemetry, as in [Order](#order). All only add.
- **Nothing turns on by itself.** The upload scanner starts only after you enable it, and no domain scans uploads until
  someone chooses a mode. See [Upload scanning](../guides/upload-scanning.md#prepare).
- **Component updates do not carry over:** a platform upgrade runs the images that release ships, even if a newer WAF or
  scanner image was deployed before it. See [Security updates](../operations/security-updates.md).

## Check it worked

- `/api/health` and `/api/ready` on the control host answer.
- The administrator health page and Horizon show no failed components or queues.
- Every edge reports a fresh heartbeat and an acknowledged runtime generation.
- `dig` against each DNS host returns your zone's SOA record.
- A proxied test domain answers over HTTPS.

## Rollback

Roll back only if the new release ran no incompatible (irreversible) migration.

<DocTabs :labels="['Fleet CLI', 'Fleet web', 'Manual Compose']">
<template #tab-1>

```sh
./scripts/cdnfoundry-fleet rollback
```

Fleet returns the fleet to the previous release and config. Repeat `--node NAME` to roll back only some nodes. If the running release holds an irreversible migration, Fleet refuses and tells you to restore from backup.

</template>
<template #tab-2>

Open **Rollback** and choose **Roll the whole fleet back**. Type `ROLLBACK` to confirm. If the release holds an irreversible migration, the page says to restore from backup instead.

</template>
<template #tab-3>

Set `CDNF_RELEASE` back to the previous value on each host and recreate the services, one host at a time.

</template>
</DocTabs>

If an incompatible migration ran, restore from the verified backup (see [backup and recovery](../operations/backup-and-recovery.md)) or ship a forward fix. Edge hosts keep serving the last valid runtime generation throughout.
