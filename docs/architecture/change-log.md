---
title: The change log
description: One ordered, signed log of immutable objects that the control plane writes beside the per-edge artifacts.
---

# The change log

The change log is one ordered list of changes to the objects that edges serve. The control plane writes each changed object once. It does not write a copy for each edge. Signed segments of the log, and the objects they name, are kept in PostgreSQL. When you turn on the optional [object store](../operations/object-store.md) (one service, a cluster of nodes, or an external S3-compatible service), they are stored there too.

**The problem it solves:** you change one setting that 10,000 domains share.
Writing one file for every domain and edge host is a very large amount of work
and traffic. In the log the change is one entry.

**When it fails:** a segment that was not written is written again, and nothing
already published changes. Visitors see no difference, because by default edge
hosts serve from their per-host files.

**Who needs it:** nothing has to be turned on for the log to be written. It
matters when you run [regional hubs](regional-hubs.md) or let hosts apply the
log. Small fleets can ignore it.

This page describes what the control plane writes. Edge agents verify the log through [regional hubs](regional-hubs.md). An agent whose store is [filled from the log](#how-an-agent-applies-the-log) also applies it. Delivery still uses the per-edge artifacts, and by default so does acknowledgement. The log is written in parallel so it can be proven first.

## What the control plane writes

When a domain revision is compiled, the same database transaction that marks the revision compiled also appends to the log. A change that touches nothing appends nothing.

| Object kind | Key | Holds |
| --- | --- | --- |
| `domain` | The domain name | The domain's own settings, hostnames and origins, request rules, security, TLS mode, and the names of the shared objects it uses. It has no revision number and nothing that belongs to one edge |
| `platform_defaults` | `proxy` | The platform proxy defaults and the public header settings |
| `pool` | The pool name | The pool's kind, profiles, and capabilities |
| `cache_profile` | The profile name | The cache profile's values |
| `compression_profile` | The profile name | The compression profile's values |
| `waf_profile` | The profile name | The managed WAF profile's values |
| `waf_ruleset` | `managed` | The pinned ruleset version |
| `certificate` | The certificate ID | The public certificate and chain, expiry, and names. Private keys are never in the log |

A domain record names a shared object by kind and key. It does not copy it, and it does not hold its digest. A certificate is named by its identifier, a text value, in `tls.certificate` and in each item of `tls.certificates`. A reader resolves the name to the latest entry of that kind and key, and the log puts that entry before the domain record that needs it. Because the record holds no digest of a shared object, changing a platform default is one `platform_defaults` entry, however many domains inherit it.

A domain with no proxied records appends a **tombstone** for its `domain` object, once. A domain that was never proxied appends none.

## Entries and objects

Each entry has:

| Field | Meaning |
| --- | --- |
| `sequence` | A number from one PostgreSQL sequence, `change_log_sequence`. It only grows. It is not always contiguous: a transaction that is rolled back leaves a gap |
| `kind`, `key` | The object this entry changes |
| `digest` | The SHA-256 of the object's canonical JSON. Empty for a tombstone |
| `previous_digest` | The digest this object had before, so one object's history is a chain |
| `tombstone` | True when the object was removed |

An object is stored once under its digest, so two entries that carry the same content share one stored body. `change_log_heads` holds the latest entry of each kind and key, which is how an unchanged object is recognised.

Appending takes a PostgreSQL advisory lock for the length of the transaction. One writer appends at a time, so the order of sequence numbers is the order of commits and a publisher never skips an entry that commits later. The append is the last step of the compile transaction, so the lock is held briefly. Database triggers refuse to update an object or an entry, and check constraints require a valid digest and a tombstone with no digest.

An object larger than 2 MiB is refused, and the compile fails with the revision not marked compiled.

## Segments

A publisher job cuts the pending entries into **segments** of at most 1,000 entries and does not wait for a full segment. Each segment is a JSON document with its first and last sequence, the digest of the segment before it, and its entries. The document holds no clock, so cutting the same entries again gives the same bytes.

A segment is signed once with the platform artifact signing key (`EDGE_ARTIFACT_SIGNING_KEY`, the same key as the per-edge artifacts, with the same [rotation](../operations/signing-key-rotation.md)). The signature covers the segment digest, its sequence range, and the previous segment digest:

```text
change-log-segment|<digest>|<first sequence>|<last sequence>|<previous digest>
```

Because each segment names the one before it, a reader can prove that it holds a log with no segment missing or replaced.

## Object store layout

| Path | Content |
| --- | --- |
| `objects/<first two hex>/<digest>` | One object body, named by its digest |
| `snapshot.json` | The newest [full snapshot](#full-snapshots): `{"digest", "signature", "document"}`. Its parts are under `objects/` |
| `segments/<first sequence>-<last sequence>.json` | `{"digest", "signature", "document"}`, the sequence numbers padded to 16 digits |
| `head.json` | `{"last_sequence", "digest", "segment"}`, the last published segment |

The publisher writes the objects first, then the segment, then `head.json`. A segment is marked published in PostgreSQL only after all three succeeded.

## Writing every domain again

A change to a value never needs a platform-wide recompile. A platform setting is one shared object, so it is one entry, and a domain's own change compiles that domain. Every domain has to be written again only when the **record format** changes: a domain record or a shared object gains, loses, or renames a field. The format is the number `AppendDomainChangeLogEntries::RECORD_FORMAT`. A release that changes the shape of an object raises it by two, because the format counts one higher while [placement is published](#placement-in-the-log). A log that was never written (an installation that upgrades with domains already in it) counts as an older format too.

The scheduler runs `cdnf:change-log:recompile` every five minutes. It starts a recompile only when the newest completed run wrote an older format, and it does nothing otherwise. You can also run it by hand. See [the command](../operations/cli-commands.md).

A recompile is a plan kept in PostgreSQL, not a loop in memory:

- One run row, and one row for each chunk of domain ids. The plan cuts the domains in id order into chunks of the **Recompile chunk (domains)** setting, 1,000 by default and 500 to 2,000 at most. Deleted domains are not counted. A domain created after the plan is compiled by its own reconcile, which writes the current format.
- One job for each chunk, `CompileChangeLogChunk`, on its own `change_log_recompile` queue. It reads the domains of its range with their records and certificates, compiles each with the same code the per-domain reconcile uses, and appends their objects. Encoding, hashing and storing the object bodies need no lock and happen first. The entries and heads are then written with multi-row statements of at most 1,000 rows, 250 domains at a time, and the single writer lock is held for one such batch, never for the whole chunk, so a customer's change waits for a short append.
- The recompile does not touch placement, per-edge artifacts, or a domain's revision. It compiles each domain at the placement it already has. A domain with proxied records and no placement yet is skipped and counted: its own reconcile writes it when it is placed.

It is safe to run again at any point:

- **Idempotent.** An object that already is the latest of its kind and key appends nothing, so a chunk that runs twice appends nothing the second time. A second recompile at the same format appends no entries.
- **Obsolete work is skipped.** Under the writer lock, a domain whose revision is no longer the one the chunk compiled is dropped from the batch and counted as skipped. Its own reconcile wrote newer entries.
- **One bad domain stays alone.** A domain that cannot be compiled, or whose object is over the object limit, is counted as rejected and keeps the log it had. The rest of the chunk is written and the run still completes.
- **The last valid state stays.** A chunk that fails writes nothing. After its tries (3, with a short backoff) it is marked failed, the run is marked failed once no chunk is left waiting, and the earlier chunks stay in the log. The scheduler does not plan another run for a failed run. Run `cdnf:change-log:recompile --retry-failed` after you fix the cause.
- **Resumable.** If the workers or the queue are lost, a chunk that has not moved for 15 minutes is dispatched again by the next scheduled run, and a chunk whose job is still queued is not queued twice.

The recompile never queues ahead of a customer's change. Customer compiles run on the `edge` lane, the recompile on `change_log_recompile`, and no other supervisor reads that queue. Its Horizon supervisor keeps one worker while the queue is empty, because Horizon needs at least one. When chunks wait it adds one worker every few seconds, up to 4 in production in each Horizon container (1 in local), at a lower priority, so you add workers by adding Horizon containers. The only shared resource is the writer lock, which a chunk takes for one batch of 250 domains at a time. The status page does not count this queue's depth as degraded, because a large recompile queues one job for each chunk on purpose; the lane is degraded only when a chunk has waited more than an hour.

## The publisher

`PublishChangeLogSegments` runs on the `edge` queue. It is unique until it starts, so many changes in a short time share one run, and a change that commits while it runs queues the next. Compiling a domain dispatches it after the commit, and the scheduler dispatches it every minute as a safety net. With the [object store](../operations/object-store.md) off (the default), it still cuts and signs segments and marks them published, but uploads nothing, and the control plane serves the log from PostgreSQL. With the store on, it writes the objects, the segment, and the head to the store as described here.

A run writes at most 20 segments and then queues itself again if more are pending. On the first write to a new store it creates the bucket if the store reports it missing.

A failed write changes nothing that was published. The head still names the last published segment, the pending segment keeps the digest it was cut with, and the next run writes that same segment before it cuts another. The job is retried with a short backoff, and the segment row records the attempt count and the last error.

If the store was lost or replaced, run `php artisan cdnf:change-log:republish` on the control node. It marks every segment and snapshot unpublished and queues the publisher, which writes every segment and object again in order, and the snapshot job, which writes each kept snapshot with every object it lists. PostgreSQL holds all of them, so the store is rebuilt, not restored. See [the object store](../operations/object-store.md).

## Full snapshots

This is optional and off by default. Turn on **Write full snapshots** in [Platform settings](../reference/platform-settings.md#change-log).

**The problem it solves:** a new host reads the log from its first segment. After
a year that is many changes to domains that have long changed again. A snapshot
says what the log amounts to now. For example, a new host in Singapore loads
the snapshot written at 06:00 and then reads only what changed since 06:00.

**When it fails:** a snapshot that cannot be written, verified, or loaded changes
nothing. The reader keeps what it has and reads the segments as before.

**Who needs it:** fleets that add hosts often, have hosts that are away for long,
or want [retention](#retention). Small fleets can leave it off.

A snapshot lists every live object as it was at the last sequence of a published segment: its kind, key, digest, and the sequence of its entry. Removed objects are not listed. The list is cut into parts of at most 5,000 objects. Each part is an ordinary object named by its digest, so hubs and the object store hold it like any other. The platform signs the list of parts once, with the artifact signing key:

```text
change-log-snapshot|<digest>|<sequence>|<digest of the segment that ends there>
```

The scheduler runs `cdnf:change-log:snapshot` every five minutes. A snapshot is due when none exists, when the log moved and 6 hours passed, or after 10,000 entries. One unique job writes it, on the `change_log_recompile` queue. The newest 2 are kept. After a signing key rotation the newest one is signed again.

A reader takes the snapshot when it holds nothing yet, when it is more than 100,000 sequence numbers behind, or when the segments it needs were removed. It never takes one that is not ahead of it. An agent that applies the log builds the snapshot in a second store beside the one it uses, and swaps it in only when every part was checked and applied. A restart during that swap keeps the previous store. A record that fails validation is refused and reported, as in a segment. A hub that finds the segments before its position removed starts from the snapshot's position, and relays the signed list to its readers.

A reader of an earlier release does not ask for snapshots and reads the segments.

## Retention

This is optional and off by default. Turn on **Remove old change log entries** as well as full snapshots, after every edge agent and hub runs a release that loads snapshots. A host of an earlier release that meets removed segments stops following the log and serves from its per-host files.

The scheduler runs `cdnf:change-log:prune` every hour. It removes nothing until 2 snapshots are published. It never removes anything newer than the older of them, or newer than the position of a host heard from in the last 7 days. Below that line it removes:

- segments, except the newest one;
- entries that have at least 3 newer revisions of the same object, so the last 3 revisions of each object stay;
- object bodies that no entry and no latest entry names, once they are an hour old.

For example, `www.example.com` changed eight times. After a run, its 3 newest revisions remain. Each statement removes at most 1,000 rows and one job runs at most 200 of them, then queues itself again. A run that stops part way is finished by the next.

A host that was away for more than 7 days loads a snapshot when it returns.

## How an agent applies the log

This is optional and off by default. See [Turn on the store filled from the log](../operations/runtime-generations.md#fill-the-store-from-the-change-log) for the switch.

An agent that follows the log (it has `EDGE_HUBS`) and has `EDGE_STORE_FROM_CHANGE_LOG=true` applies each segment after it has verified it:

<div class="steps">

1. The agent checks the signature and the chain, as it always does. It then checks that the segment directly follows the last segment it applied. A segment that does not is refused, the applied sequence stays, and the agent tries again later (30 seconds, doubling to 5 minutes).
2. It reads each entry and fetches the objects it needs from the same source, then from the other sources. It checks every object against its digest. It needs every shared object (platform defaults, pools, profiles, rule set), the domains it serves, and the certificates that those domains name. A domain it does not serve is recorded by its digest only, with no body.
3. It validates each record. A domain record is rebuilt into the snapshot that the per-edge artifact carries, and compiled with the same strict checks that an artifact passes. A shared object is checked for its shape and its key. A record that fails is **rejected**: that object keeps its previous record, the rejection is logged as `change_log_entry_rejected` and reported in the heartbeat, and every other entry of the segment still applies.
4. It writes the segment in one LMDB write transaction in its own state directory (`change-log-state` beside the position file): the latest digest of every object, the bodies it holds, and the applied position. A failure before the commit leaves the previous state. A tombstone removes the domain.
5. It builds the host records of the domains it serves from what it holds and compares them with the artifact-built records. Where the log carries a change that no artifact has delivered yet, such as a platform setting, the log's records are used for the next runtime generation, and the cells serve them. Where the artifact is the newer one, the artifact is used until the log catches up.

</div>

A change to a shared object (a platform default, a pool, a profile, a certificate renewal) is one entry. The agent updates every hostname that names it when it builds its records, with no domain record and no artifact for any of them.

### Which one wins

Both paths run on every activation in this increment. For each domain the agent decides, from what changed since its last decision:

| Outcome | Meaning | What serves |
| --- | --- | --- |
| `equal` | The log-built and artifact-built records are the same | Either |
| `artifact_ahead` | The artifact changed and the log has not caught up | The artifact |
| `log_ahead` | The log changed and the artifact did not | The log |
| `missing` | The agent holds no body for the domain yet | The artifact |
| `invalid` | The log record cannot be rebuilt or compiled | The artifact. Counted as a difference |

A difference that stays `artifact_ahead` for 30 seconds while the log is fully applied is reported as a **difference**, because both builders were given the same change and disagree. The agent logs `change_log_shadow_difference` once for each such domain and reports the count and up to five samples in the heartbeat. After a restart the agent has no memory of earlier decisions, so the first comparison treats the artifact as the newer one.

The agent takes the placement of a domain (its cells, its revision, and the country of the public header) from the artifact, unless placement is published to the log.

## Placement in the log

This is optional and off by default. Turn on **Publish placement to the change log** in [Platform settings](../reference/platform-settings.md), after every edge agent runs a release that knows it. Saving the setting queues a global reconcile, which writes two more kinds of object:

| Object kind | Key | Holds |
| --- | --- | --- |
| `edge_location` | The host's identifier | Its country, whether it serves (enabled, not drained, identity valid), and the cells each pool has on it |
| `placement` | The domain name | The domain's revision, its pools, and an explicit list of cells for each host where the plan differs from the computed one |

Every `pool` object also carries the number of cells that serve one domain on a host.

A host computes its own cells. It ranks the cells of the domain's pool by the SHA-256 of `<domain>:<cell>`, highest first, and takes as many as the pool asks for. The control plane ranks the same way when it places a new domain, so a new domain needs no override. A domain keeps the cell it already has, so domains placed before the setting was on, and domains whose first cell was full, carry an override for that host. A host that is not serving computes no cells. A host fetches only its own location.

With placement published, the revision decides which source serves a domain:

| The log's placement | What serves |
| --- | --- |
| A newer revision than the artifact | The log, at the computed cells |
| The same revision | The artifact's cells. If the host computes other cells, that is reported as a difference |
| An older revision | The artifact, until the log catches up |
| Cells on this host and no artifact at all | The log. The heartbeat counts these domains as `log_only` |

### Acknowledgement by sequence

The heartbeat reports `change_log_served_sequence`: the last sequence the agent had applied when it built the runtime that its cells serve. It is 0 while the log does not hold the host's location. The heartbeat also lists what the host withheld up to that sequence, at most 20 objects: entries it refused, and domains it still serves from an older artifact because the log record is missing or invalid. `refused_more` says that there are others. The agent keeps its refusals with the applied position, so a restart does not forget them.

An edge's page in the admin panel shows the served sequence and how many published entries follow it. See [the page of one edge](../handbook/admin/infrastructure.md#the-page-of-one-edge).

With **Acknowledge by change log sequence** also on, a host has a domain revision when its served sequence is at or past the `placement` entry of that revision, and nothing it withheld could affect the domain. Another domain's withheld record does not matter. A refused shared object does, and so does `refused_more`. In every other case, the host is judged by its artifact as before. The [promotion quorum](../guides/edges.md#promotion-by-quorum) is unchanged.

Code path: `ComputedPlacement`, `AppendEdgeLocationEntries`, and `PromoteReadyEdgePlacements` in the control plane; `change_log_placement.go` and `change_log_shadow.go` in the agent.

## The purge log

Purges have their own log, beside the change log. It is off by default. An edge follows it only when its agent has `EDGE_PURGE_MARKERS` on; see [Purge on the log](../operations/runtime-generations.md#purge-on-the-log). Every other edge receives one purge task for each purge, as before.

With the **Purge log** setting on and at least one edge following, a purge is written once, in `cache_purges`, and no task is created for a following edge. The log is that table, ordered by the purge sequence. The control plane cuts a batch when a reader asks: the purges after the reader's position, at most 1,000 and 2 MiB, signed with the artifact signing key. The signature covers the position asked for, the first and last sequence, the count, the floor, and the SHA-256 of the entries. A batch therefore proves that it holds every purge between the position asked for and its last sequence.

A reader reads from its first hub, then its second, then the control plane. A hub long polls the control plane, verifies each batch, and keeps the newest 64 MiB in memory. It serves a batch as it was signed to any reader whose position falls inside it, answers `404` when it does not hold that part, and answers `503` when it has not heard from the control region for 60 seconds. A batch that fails verification changes nothing on the edge, and the agent asks the next source.

The agent writes each batch into the [runtime store](runtime-store.md) in one transaction: a marker for each purged URL, the new cache epoch of each fully purged domain, and the applied position. The cell reads the marker for the key it looks up, so a purged object is not found again. A store that was lost, for example after a host restart of a memory-backed store, has no position, so the agent reads the log from the beginning. Until it has caught up, the cells cache nothing from that store.

The control plane keeps log rows as long as **Finished cache purge retention (days)**. A reader whose position is older than a removed row is given a **floor**: every object cached before that sequence is treated as purged. This costs cache misses and never serves a purged object. The same happens when a store holds more than 4,000,000 URL markers: the oldest quarter is replaced by a floor. A marker older than the longest cache lifetime plus the longest stale window, 367 days, is pruned.

## What is not done yet

- **The artifacts still run beside the log.** Delivery, and by default acknowledgement and cell placement, use the per-edge artifacts. The log is applied and compared, and used where only it carries a change.
- **An activation still walks every domain.** The agent [compiles and encodes only what changed](runtime-store.md#only-what-changed-with-the-change-log), but it composes the cells from all domains and compares them with the store, so that part still grows with the number of domains.
- **Placement still has database rows.** The control plane plans a row for each domain on each host and derives the overrides from it. Those rows and the per-edge artifacts are retired together.
- **Size is not bounded.** Retention keeps 3 revisions of each object. The 50 GB bound is part of the scale acceptance below.
- **Certificates are not sealed.** The log carries public certificate material only.
- **The scale acceptance is open.** The test with 1,000,000 generated domains and 330 simulated hosts needs hardware this repository does not have. Local qualification shows a segment published and verified within one second of the commit on one stack.

## Related pages

- [Data model](data-model.md) for the tables
- [The object store](../operations/object-store.md) for the service, its limits, and recovery
- [Components](components.md)
