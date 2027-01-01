---
title: Regional hubs
description: A hub is the edge agent in relay mode. It caches the signed change log near the hosts that read it and takes load off the control region.
---

# Regional hubs

A regional hub is a host that runs the edge agent binary in relay mode. It reads the [change log](change-log.md) from the control plane once, verifies it, keeps a bounded copy on disk, and serves that copy to the edge hosts of its region over mutual TLS. Hubs are optional. Without one, every agent reads the control region directly, as before.

A hub is a cache, not a source of truth. It holds no signing key, runs no cell, serves no domain traffic, and holds no domain secret. Everything it stores is immutable, signed content that the reader verifies again.

**An example:** you have 40 edge hosts in Europe and control runs far away. Without
a hub each host asks control for the list of changes. With two hubs in Europe,
the hubs ask control, and the 40 hosts ask the hubs.

**Who needs it:** fleets with many edge hosts in a region far from control. With a
few hosts, leave hubs out. If a hub stops, hosts read from the next one or from
control, and visitors see no change ([details](#failure-behavior)).

## How the log reaches a host

```mermaid steps
sequenceDiagram
    accTitle: How the change log reaches an edge host
    accDescr: The control plane signs log segments. A hub long-polls the control plane, verifies each segment, and caches it. An edge agent asks its first hub, then the second hub, then the control region, and verifies every segment itself before recording the sequence in its heartbeat.
    box Control region
      participant C as Control plane
    end
    box Region
      participant H as Hub
    end
    box PoP host
      participant A as Edge agent
    end
    C->>C: Cut and sign a segment of the log
    H->>C: Ask for segments after the last verified one
    C-->>H: Wait up to 20 seconds, then 304 or the new segments
    H->>H: Verify digest, signature, and the chain to the previous segment
    H->>C: Fetch the objects the segment names, check each digest
    A->>H: Ask for segments after the last one verified
    H-->>A: Signed segments and objects
    A->>A: Verify every segment again, whichever source answered
    A-->>C: Heartbeat with the verified sequence
```

Code path: `core/app/Jobs/PublishChangeLogSegments.php` and `core/app/Http/Controllers/ChangeLogDeliveryController.php` (the control plane side), `edge-agent/hub.go` (the hub), and `edge-agent/change_log_follow.go` and `edge-agent/change_log_source.go` (the agent: source order, fallback, and backoff).

1. The control plane cuts and signs segments of the log. It serves them from PostgreSQL, or from the [object store](../operations/object-store.md) when that is on.
2. Each hub asks the control plane for segments after the last one it verified. When none are new, the control plane holds the request for up to 20 seconds and answers `304`. This is a long poll. A new segment ends the wait at once.
3. The hub checks each segment: the digest of the signed document, the signature against the platform public key, and the chain to the segment before it. A segment that fails any check is refused and is never cached.
4. The hub fetches the objects the segment names and checks each against its digest. It does this in the background, a few at a time. An object nobody has asked for yet is read through from the control plane when an agent asks for it.
5. An agent asks its first hub for segments after the last one it verified. If that hub does not answer, it asks the second hub, then the control region. It verifies every segment itself, whichever source answered.

The agent records the last sequence it verified and reports it in its heartbeat. By default the agent does not apply the log to serving: the per-edge artifacts keep serving exactly as before, and the verified sequence is evidence that the log reaches the host. A node can opt in to [applying the log](change-log.md#how-an-agent-applies-the-log) with `EDGE_STORE_FROM_CHANGE_LOG=true`; it then also reports the last sequence it applied. An agent that follows the log also reports where it read from, a hub's edge ID or `control`, so the admin panel can show which edges read from which hub; see [Infrastructure screens](../handbook/admin/infrastructure.md#hubs).

A hub also relays the [purge log](change-log.md#the-purge-log). It keeps the newest 64 MiB of batches in memory only, so a restarted hub starts at the end of the log, and a host that is behind reads the older part from its next source.

A hub also relays the signed [full snapshot](change-log.md#full-snapshots) when the platform writes one, and checks its signature first. It asks the control plane for it at most every 30 seconds and serves the last one it verified while the control region cannot be reached. When retention has removed the segments after a hub's position, the hub starts again from the snapshot's position.

## Why a hub reads through the control plane

A hub does not read the object store. It uses the same authorized edge endpoints as an agent, with its own edge identity. That keeps the object store private to the control region, keeps one place where access is decided, and lets the log be served from PostgreSQL when the store is off. The control plane serves about as many hub connections as there are hubs, not one per host.

## Trust

| Link | Protection |
| --- | --- |
| Hub to control plane | The hub's edge identity certificate, over the edge-control listener |
| Agent to hub | Mutual TLS, version 1.3, or 1.2 with forward secrecy and authenticated encryption when the network between them does not let 1.3 through. The hub accepts only certificates the edge identity authority signed, and refuses the certificate of a [DNS node](../operations/dns-nodes.md). The agent accepts only the certificate of the hub it was configured with: it must come from the same authority and carry the hub's edge ID as its common name |
| Content | A signature by the platform key over each segment, and a digest for each object. A hub or a network path cannot change either without being refused |

A hub certificate is an ordinary edge identity certificate, so a hub renews it the same way an agent does. The authority issues client-authentication certificates only, so agents check the hub's certificate for that usage and for the hub's edge ID, not as a general web server certificate. A hub does not look up revocation: it admits any unexpired certificate from the authority, and revoking an edge takes effect at the control plane. The content a hub serves is signed, so this admits no forged data. A DNS node only pulls zones: the control plane marks its certificate, and a hub answers it `403`. Upgrade hubs with the control plane so that they know the mark.

## The hub list

An agent is given an ordered list of at most two hubs. Fleet puts the hubs of the agent's region first. An agent with no list does not follow the log.

## Failure behavior

| Event | Effect |
| --- | --- |
| A hub stops | Agents skip it and read from the second hub, then the control region. Delivery slows by at most one connection attempt per agent, and a failed hub is not tried again for 30 seconds, doubling to 5 minutes |
| Both hubs of a region stop | Agents read from the control region. Latency rises, and nothing is lost |
| The control region is unreachable | Hubs keep serving what they verified. An object not yet cached answers `503` |
| A hub's disk is full | The cache evicts the least recently used file within its byte bound. The newest segment stays |
| A segment fails verification | The reader refuses it, records it, sets that source aside, and tries the next source. The verified position does not move |
| A hub's cache is altered on disk | The next agent that reads the altered segment refuses it and takes the log from another source |

## Bounds

See [Limits](../reference/limits.md#regional-hubs) for the cache size, the index, the waiting readers, and the request sizes.

## Not done yet

- **Agents apply the log only when a node opts in.** By default they verify and record it, and serving follows the per-edge artifacts. See [the change log](change-log.md#how-an-agent-applies-the-log).
- **The scale acceptance is open.** The test with 330 simulated hosts, the commit-to-applied latency, and the control-region egress need hardware this repository does not have. Local qualification shows delivery through a hub, fallback, and refusal of a tampered segment.

## Related pages

- [The change log](change-log.md)
- [Run a regional hub](../operations/regional-hubs.md)
- [The object store](../operations/object-store.md)
