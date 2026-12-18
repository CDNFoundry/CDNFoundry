---
title: The change log
description: One ordered, signed log of immutable objects that the control plane writes beside the per-edge artifacts.
---

# The change log

The change log is one ordered list of changes to the objects that edges serve. The control plane writes each changed object once. It does not write a copy for each edge. A signed segment of the log, and the objects it names, are stored in a private object store: one service, a cluster of nodes, or an external S3-compatible service.

This page describes what the control plane writes today. Edge agents do not read the log yet: delivery to edges still uses the per-edge artifacts, which are unchanged. The log is written in parallel so it can be proven first.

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

A domain record names a shared object by kind and key. It does not copy it, and it does not hold its digest. A reader resolves the name to the latest entry of that kind and key, and the log puts that entry before the domain record that needs it. Because the record holds no digest of a shared object, changing a platform default is one `platform_defaults` entry, however many domains inherit it.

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
| `segments/<first sequence>-<last sequence>.json` | `{"digest", "signature", "document"}`, the sequence numbers padded to 16 digits |
| `head.json` | `{"last_sequence", "digest", "segment"}`, the last published segment |

The publisher writes the objects first, then the segment, then `head.json`. A segment is marked published in PostgreSQL only after all three succeeded.

## The publisher

`PublishChangeLogSegments` runs on the `edge` queue. It is unique until it starts, so many changes in a short time share one run, and a change that commits while it runs queues the next. Compiling a domain dispatches it after the commit, and the scheduler dispatches it every minute as a safety net. With the [object store](../operations/object-store.md) off (the default), it still cuts and signs segments and marks them published, but uploads nothing, and the control plane serves the log from PostgreSQL. With the store on, it writes the objects, the segment, and the head to the store as described here.

A run writes at most 20 segments and then queues itself again if more are pending. On the first write to a new store it creates the bucket if the store reports it missing.

A failed write changes nothing that was published. The head still names the last published segment, the pending segment keeps the digest it was cut with, and the next run writes that same segment before it cuts another. The job is retried with a short backoff, and the segment row records the attempt count and the last error.

If the store was lost or replaced, run `php artisan cdnf:change-log:republish` on the control node. It marks every segment unpublished and queues the publisher, which writes every segment and object again in order. PostgreSQL holds all of them, so the store is rebuilt, not restored. See [the object store](../operations/object-store.md).

## What is not done yet

- **Edge agents do not apply the log.** Delivery and acknowledgement still use per-edge artifacts. The log is the input to the later work that replaces them.
- **Placement overrides are not log objects.** Quarantine and dedicated cells and hosts still follow the per-edge placement.
- **No full snapshots.** A snapshot every 6 hours for new or recovering hosts is not written.
- **No retention.** Objects and segments are kept. Keeping 3 revisions and the 50 GB bound are part of the scale acceptance below.
- **Certificates are not sealed.** The log carries public certificate material only.
- **The scale acceptance is open.** The test with 1,000,000 generated domains and 330 simulated hosts needs hardware this repository does not have. Local qualification shows a segment published and verified within one second of the commit on one stack.

## Related pages

- [Data model](data-model.md) for the tables
- [The object store](../operations/object-store.md) for the service, its limits, and recovery
- [Components](components.md)
