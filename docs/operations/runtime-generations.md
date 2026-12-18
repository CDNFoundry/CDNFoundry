---
title: Atomic edge runtime generations
description: Durable publication, validation, recovery, retention, and rollback of edge runtime configuration.
---

# Atomic edge runtime generations

This page explains how an edge agent stores and switches the configuration its gateway and cells serve, and what you do if that storage breaks. You do not need to act in normal operation.

The edge agent publishes the gateway and every cell runtime (an OpenResty cell is one bounded web-serving process group on the edge) as one immutable generation. The control plane (Laravel) still owns desired state and signed artifacts. This local layout is derived and can be rebuilt.

## On-disk format

`EDGE_RUNTIME_DIR` must be on one local Linux filesystem that supports atomic rename, symbolic links, and directory `fsync`. The layout is:

```text
runtime/
  generations/
    <revision>-<random-id>/
      manifest.json
      summary.json
      gateway.json
      cell-01.json ... cell-32.json, cell-01.stamp ... cell-32.stamp
  current -> generations/<active-generation>
  previous -> generations/<rollback-generation>
agent state (EDGE_STATE_DIR)/
  state/
    meta.json                 the applied sequence
    domains/<domain-id>.json  one verified artifact payload per domain
```

A generation holds only compiled runtime: one file per cell (up to 32 cells), the gateway map, and a small summary. The desired state the agent keeps for restart and recovery is not inside it. That state is one file per domain.

A change to one domain rewrites that domain's file and the runtime file of the one cell that serves it. Every other domain file is untouched. Every other cell file is carried over from the previous generation as a hardlink, not rewritten.

Each cell file has a matching `.stamp` file. The stamp is the cell's content identity: a SHA-256 of what the cell serves. The cell file carries it as its `generation_id`, with the sequence at which the content last changed.

A cell polls only its few-byte stamp. It decodes its state, which can be tens of megabytes, only when the stamp changes. An idle cell, or a cell whose content did not change, costs almost no CPU however many domains it serves. A cell that finds no stamp loads the file on every tick.

The agent writes the encrypted recovery snapshot at most once a minute. After a restore it catches up from its stored sequence. A restored state can be older than the last change by at most the time since the last snapshot.

Readers use only paths below `current`. The manifest records:

- the schema version, generation ID, revision, and UTC creation time;
- the exact expected file list;
- the byte size and SHA-256 of every file;
- an aggregate SHA-256 over the ordered file metadata.

A missing, extra, symlinked, corrupt, or digest-mismatched file makes the generation invalid. Nobody edits a published generation directory.

## Activation steps

<div class="steps">

1. The agent downloads and verifies signed control-plane artifacts and compiles
   every gateway, pool, and cell file in a same-filesystem candidate directory.
2. It validates bounds and schemas, creates the manifest, rereads and verifies
   the complete candidate, synchronizes every file, and synchronizes child
   directories.
3. It renames the candidate to its immutable generation name and synchronizes
   `generations/`.
4. It atomically replaces `previous`, then `current`, using relative symlinks
   and synchronizes the runtime root after each replacement.
5. Gateway and cell readers load through `current`, retain their last valid
   in-memory configuration on any read or validation error, and report the
   loaded generation and revision.
6. The agent acknowledges success only after durable publication and pointer
   replacement. Heartbeat readiness remains false if the gateway reports a different
   generation, or a cell reports an identity other than the stamp of its file in
   the current generation.

</div>

Publishing the active revision again changes nothing. The agent rejects a lower revision. Publication keeps five recent generations plus the active and rollback generations. Cleanup never removes either protected target.

## Crash and power-loss guarantee

For a process crash, container restart, host reboot, or power loss at any
durable boundary, `current` resolves to either the prior complete generation or
the new complete generation. It never names the candidate directory and cannot
expose a mix of gateway and cell files. A generation renamed into
`generations/` but not selected is harmless and becomes a retained or prunable
generation. On startup the agent removes abandoned `.candidate-*` directories,
verifies `current`, and falls back atomically to verified `previous` when the
active target is missing or invalid.

This guarantee assumes the runtime directory is not placed on NFS or another
filesystem that does not provide Linux local-filesystem rename and `fsync`
semantics. Hardware that falsely reports completed flushes is outside the
software guarantee.

## Rollback and operator recovery

Normal rollback verifies every manifest entry and digest, then swaps the
complete `current` and `previous` generation pointers. It never reconstructs
files individually. Repeating a completed activation is safe.

If automatic recovery cannot find a valid pointer, follow these steps.

<div class="steps">

1. Stop the edge agent but leave gateway and cells running on their in-memory
   last-valid state.
2. Inspect `generations/*/manifest.json`; do not edit a published generation.
3. Run the edge-agent generation verification test or restore the runtime
   volume from a known-good host backup.
4. Replace `current` only with a relative link to a fully verified directory,
   synchronize the runtime filesystem, and restart the agent.
5. Confirm gateway and all assigned cell status responses show the same
   generation ID and revision before restoring public readiness.

</div>

Structured events distinguish activation start/success/failure, candidate
validation failure, recovery, reader mismatch, cleanup, and rollback. They
contain identities and reason codes, never runtime contents, signatures, or TLS
private keys.

## The runtime store

The [runtime store](../architecture/runtime-store.md) is an optional second way to give cells their hostnames. It is off by default. With it on, the agent writes every cell's hostnames, certificates, and IP lists into one memory-mapped store, and each cell file in the generation becomes a small pointer (schema version 2) instead of the whole runtime. A cell then reads one record per hostname when a request needs it, so it is no longer limited to about 10,900 TLS hostnames.

The generation protocol is unchanged. The store sits beside the runtime directory, outside the generations, because LMDB updates it in place:

```text
store/                        EDGE_STORE_DIR, on its own volume
  data.mdb                    records of every cell
  lock.mdb                    reader table (cells need write access to this file)
```

The agent commits the store first, then publishes the generation. A crash between the two leaves the store one activation ahead of `current`, which cells accept. Rollback of `current` is still the pointer swap described above. The store itself is rewritten by the next activation.

### Turn the runtime store on

You need an edge host that runs images of this release. Fleet does not render the setting yet, so set it in the edge host's `.env` (a Fleet bundle that is rendered again replaces that file) and restart the edge services.

<div class="steps">

1. Make sure the edge-agent and edge-runtime images are of the release that has the store. A cell image without it refuses the pointer files and keeps serving its last valid state.
2. Run `update-node --node NAME --extra-env EDGE_RUNTIME_STORE=true`, then deploy the node. Add `--extra-env EDGE_STORE_SIZE=...` for the ceiling of the memory-backed store volume. Plan about 12 GB per 1,000,000 domains (an estimate from the design, not yet measured at that size); the default `2g` is a ceiling and is not reserved.
3. Run `docker compose --env-file .env -f compose.prod.yml up -d` for the edge services. The agent writes the store at its next activation, then publishes the generation. Each cell loads the pointer within a second.
4. Check a cell: its status reports the same `active_generation` as the agent, and its log has no `runtime store unavailable` warning.

</div>

### Turn it off again

Run `update-node --node NAME --extra-env EDGE_RUNTIME_STORE=false` and deploy the node, which recreates the agent. The next activation writes whole cell files again, because the cell identity includes the mode, so no pointer file is reused. Cells reload the whole files. The store volume can stay; it is rebuilt from the agent state the next time the switch is on.

### Settings

| Setting | Where | Meaning |
| --- | --- | --- |
| `EDGE_RUNTIME_STORE` | agent | `true` turns the store on. Default `false` |
| `EDGE_STORE_DIR` | agent | Directory of the store; Compose sets `/var/lib/cdnfoundry/store` |
| `EDGE_STORE_MAP_BYTES` | agent | Largest size the store can grow to; default 64 GiB of address space, not memory. Minimum 64 MiB |
| `EDGE_STORE_SIZE` | Compose | Size ceiling of the memory-backed store volume; default `2g` |
| `EDGE_STORE_ROOT` | cell | Where the cell finds the store; default `/var/lib/cdnfoundry/store` |
| `EDGE_STORE_CACHE_ENTRIES` | cell | Decoded host records one worker keeps; default 4,096 |

With `EDGE_STATE_ENCRYPTION_KEY_FILE` set, the agent refuses to start with the store off tmpfs, because the store holds certificate private keys.

### If a cell does not load the store

| Sign | Cause and fix |
| --- | --- |
| `runtime store unavailable: open: No such file or directory` | The cell does not mount the store volume, or the agent has not written it yet. Check that the cell and the agent share `edge-store-memory` |
| `runtime store unavailable: ...: Permission denied` | The cell cannot write `lock.mdb`. Mount the store volume read-write in the cell |
| `runtime store is older than the cell file` | The store was replaced or restored. The next agent activation writes it again |
| `runtime store identity differs from the cell file` | The store was recreated after the pointer was written. The next activation corrects it |
| `runtime store: ... digest mismatch` in the cell log | A record is damaged. The cell does not serve it. Stop the agent and the cells, empty the store volume, and start them again. The agent rebuilds every record at its next activation, because an unchanged digest is not rewritten |
| `Environment mapsize limit reached` in the agent log | `EDGE_STORE_SIZE` or `EDGE_STORE_MAP_BYTES` is too small. The previous state keeps serving |

Mixed versions are safe in one direction only: a cell image without the store refuses the pointer files. Upgrade the cells before you turn the switch on.
