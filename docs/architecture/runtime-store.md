---
title: The runtime store
description: A memory-mapped store on each edge host that cells read on demand, so a cell no longer loads every hostname into every worker.
---

# The runtime store

The runtime store is an optional, memory-mapped database on each edge host. The edge agent writes every cell's hostnames, certificates, and IP lists into it. OpenResty cells read the one record a request needs, when it needs it. It is off by default. With it off, every cell loads its whole JSON runtime file exactly as before.

**The problem it solves:** a host that serves 10,000 hostnames keeps a copy of all
of them in the memory of every worker process, even if visitors ask for only a
few. With the store, a worker reads the record of `www.example.com` when the
first request for it arrives.

**When it fails:** a cell keeps the last state that was good. A cell that never
had one answers `421` for every hostname and stays up.

**Who needs it:** hosts whose cells carry thousands of hostnames or run short of
memory. With a few hundred hostnames, leave it off. It is also required before
[host network mode](../operations/edge-host-network.md).

## What it changes

Without the store, each worker of a cell decodes the whole runtime file into memory. One worker spends about 1.2 CPU-seconds and 112 MiB on 10,000 hostnames, and the 64 MiB file limit holds about 10,900 TLS hostnames per cell. With the store, a worker holds only the records it recently served, so a cell can carry many more hostnames. The records stay in the operating system page cache, which every worker and cell on the host shares.

The control plane, the signed artifacts, and the [atomic runtime generations](../operations/runtime-generations.md) do not change. The store is derived data: the agent rebuilds it from its verified state at every activation.

## Layout

The store is one [LMDB](https://www.symas.com/lmdb) environment per host (`data.mdb` and `lock.mdb`) with these databases:

| Database | Key | Value |
| --- | --- | --- |
| `hosts` | hostname | The compiled host record: domain, settings, cache, security, WAF, rules, TLS reference, origin. Shared by every cell that serves the hostname |
| `certs` | certificate ID | Certificate, chain, and private key |
| `lists` | domain ID | The IP lists of the domain |
| `index:<cell>` | hostname | The digest of the host record. The names a cell serves are exactly the keys of its index |
| `meta` | `store`, `cell:<cell>` | The identity of the store, and for each cell the content identity, sequence, and host count it should be serving |
| `purge_urls` | MD5 of the cache key | With [purge markers](change-log.md#the-purge-log) on: the purge sequence and time of the newest purge of that URL |
| `purge_epochs` | domain name | The cache epoch of the newest full purge |
| `meta` | `purge_state`, `purge_count` | Whether the log has been read once, the applied purge sequence, the floor, and the number of URL markers |

Every record starts with a 16-byte digest of its kind, key, and body. A cell checks the digest on every read, so a record moved under another key, a torn page, or a flipped bit is refused instead of served. A cell checks the digest in the index against the record as well.

The purge records are not digested. They only ever add a number to a cache key, so a wrong one costs a cache miss.

A cell reads only the keys of its own index. A hostname that is not in its index is unknown to that cell, even when another cell serves it.

## How an activation writes it

<div class="steps">

1. The agent compiles the runtime as before and validates every record (size, schema, one record per hostname).
2. It opens the environment and starts one write transaction. It writes only the records whose digest changed, deletes the records no cell serves any more, and updates the cell indexes and meta entries.
3. It commits. LMDB makes the commit atomic: a reader sees all of the new records or none of them. A failure before the commit aborts the transaction, and the previous records stay.
4. Only then does the agent publish the runtime generation. Each cell file in it is a small pointer (schema version 2) that names the store, the cell, the store identity, and the content identity.

</div>

A change to one domain writes that domain's record and its index entries, not the whole store. The agent still compiles the whole runtime on each activation, unless the store is filled from the change log. With `EDGE_STORE_FROM_CHANGE_LOG=true` it also applies the [change log](change-log.md#how-an-agent-applies-the-log) segment by segment and builds the records of a change that only the log carries; the activation then writes those records the same way.

### Only what changed, with the change log

With `EDGE_STORE_FROM_CHANGE_LOG=true`, the agent and the cells also skip work for everything that did not change. This matters on a host with many domains, where one change would otherwise cost seconds.

For example, on a host with 10,000 domains a customer changes one origin. The agent compiles and encodes that one domain, takes the other 9,999 from what it kept, writes the changed records, and the cells that serve the domain read only the changed record again.

- The agent keeps the compiled form and the store records of every domain in memory. A domain is compiled again when its document, the private key of one of its certificates, or the control plane's origin policy changes. After an agent restart the first activation compiles everything.
- The agent still walks every hostname to compose the cells and compare them with the store, so the time still grows with the number of domains, only much more slowly.
- A cell's identity is made from the digests of its records, so cells reload their pointer once when this mode is turned on or off.
- The pointer file says `keep_unchanged`. A worker then keeps a decoded record whose digest is still the one in the store, instead of reading and decoding it again on its next use.

Measured on one test machine, with 2 CPU cores for the agent, 1 pool and 8 cells, and synthetic domains of one hostname and one certificate each:

| Domains | One changed domain, compiling everything | One changed domain, compiling only changes | Agent memory kept |
| --- | --- | --- | --- |
| 10,000 | 6.2 to 7.8 s | 1.0 to 1.2 s | about 250 MiB, against 12 MiB |

The first activation costs the same in both modes, about 45 s for 10,000 domains. The memory grows with the number of domains, at about 25 KiB a domain, so plan it for an edge host that serves many. Larger counts were not measured: a run with 20,000 domains did not fit in the 1 GiB test container and swapped.

If something fails, the outcome is the same as without this mode: a domain that does not compile refuses the activation and the previous generation keeps serving.

## How a cell reads it

1. A worker reads the pointer file when its stamp changes, as it reads a runtime file today. It opens the store read-only, reads the cell's meta entry, and checks that the store identity and the content identity match the pointer.
2. `state.hosts`, `state.certificates`, and `state.ip_lists` become lookups into the store. A request opens a short read transaction, copies one record, and closes it. A reader never blocks the agent's write transaction.
3. The worker keeps decoded records in bounded least-recently-used caches: `EDGE_STORE_CACHE_ENTRIES` host records (default 4,096) and 512 certificate records. When the pointer names new content, every cached record is treated as stale and is read again on its next use. With `keep_unchanged` in the pointer, a record whose digest did not change is kept.
4. Certificate selection (`select_certificate`) reads the host record and its certificate through the same lookups. Each worker also keeps the parsed certificate and key objects it has used, least recently used and within 8 MiB (about 500 certificates). An entry is used only while the certificate, chain, and key in the record are exactly the ones it was parsed from, so a renewed certificate is parsed again on its next handshake, and a removed or expired one is refused. This applies with the store on or off.
5. With purge markers in the store, each cacheable lookup also reads the URL marker, the domain's epoch, and the floor in one short transaction, and puts them into the cache key. While the log has not been read once, or the read fails, the request is neither served from nor stored in the cache, with the reason `purge_state_unavailable`.

## Failure behavior

The store never replaces a valid state with a worse one.

| Situation | What the cell does |
| --- | --- |
| The store is missing, cannot be opened, or is not a valid LMDB file | The pointer file is refused. A cell that never had a valid state serves no hostname (`421`) and stays up. A cell that had one keeps serving it. The warning `runtime store unavailable` is logged every second |
| The store is older than the pointer file (a restored or replaced store) | The pointer file is refused with `runtime store is older than the cell file`, and the cell keeps its last valid state |
| The store is ahead of the pointer file | Accepted. The agent commits the store before it publishes the generation, so this is the normal short window of an activation |
| The store was replaced by a new one (its identity differs) | The worker opens the new environment once. If the identity still differs, the file is refused |
| A record fails its digest or does not decode | The record is refused and an error is logged (rate limited, and counted in the `capacity:store_errors` counter). The worker serves the record it last verified for that name, or none. It never serves another name's record |
| The agent cannot write (full map, failed validation, an injected fault) | The transaction aborts, the generation is not published, and cells keep the previous state |
| An older cell image meets a pointer file | It refuses the schema version 2 file and keeps its last valid state, so a mixed-version upgrade never serves an empty cell as healthy |

## Turn it on and off

See [Turn the runtime store on](../operations/runtime-generations.md#the-runtime-store).

## Watch it

A host with the store reports it with every heartbeat, and each of its cells reports how many records it refused since it started. The control plane exports these as metrics, one series per host or cell and none per domain. A host without the store, or with an agent that does not report it yet, has no series.

| Metric | Meaning | Alert |
| --- | --- | --- |
| `cdnfoundry_edge_store_used_ratio` | Size of the data file divided by the map size or the volume size, whichever is smaller | `EdgeStoreNearlyFull` above 0.8 |
| `cdnfoundry_edge_store_write_failed` | 1 when the last write was refused | `EdgeStoreWriteFailing` |
| `cdnfoundry_edge_store_write_failures_total` | Writes refused since the agent started | none |
| `cdnfoundry_cell_store_errors_total` | Records a cell refused, or times it could not read the store | `CellStoreRecordsRefused` |

The [runbooks](../operations/runbooks.md#runtime-store-writes-failing) say what to do for each alert.

## Libraries and licences

| Component | Used for | Licence |
| --- | --- | --- |
| LMDB 0.9.35 (`lmdb` package of the Alpine base image) | The store format. The agent links it through cgo, and OpenResty calls it through LuaJIT FFI | OpenLDAP Public License (OSI approved, free) |
| `resty.lrucache`, `resty.sha256` (part of the OpenResty image) | The per-worker cache and the record digest | BSD-2-Clause |

The agent has no new Go module: its cgo wrapper is about 200 lines in `edge-agent/store_lmdb.go` over the system library. The OpenResty image has no new native module either. `lua-resty-lmdb` and the Go bindings `bmatsuo/lmdb-go` and `PowerDNS/lmdb-go` were considered. `lua-resty-lmdb` needs a custom OpenResty build and keeps one environment per nginx configuration. A Go binding adds a module to patch and vendors another copy of LMDB, which could differ from the version the cells read. Using the one system library on both sides keeps the file format identical by construction and adds nothing to the dependency list. The image sets are in [Software supply-chain verification](../operations/software-supply-chain.md).
