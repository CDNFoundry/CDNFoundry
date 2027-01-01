---
title: Security modernization and optional post-quantum plan
description: What the code does today, what should improve, in which order, and how each step is tested and rolled back.
---

# Security modernization and optional post-quantum plan

**Status: built for 2.15.0, except FEAT-40 (needs staging), FEAT-41 (waits for PHP) and step two of FEAT-31 (needs numbers).** The
[record](../records/completed-items-2-15.md) says what was built, measured and changed. Each "Today" below describes 2.12.0. This page was written from a review of the code, the shipped configuration and handshakes measured on a real cell on
31 December 2026.

**The short version.** The base is good, so most of this plan is small, compatible hardening. Post-quantum key exchange does
not have to be adopted: cells already negotiate it with every client and origin that supports it, because the TLS library
does so by default. What is missing is a way to see it, to switch it off, and to fall back when an old origin cannot cope.

## Rules for every item

1. TLS 1.2 and TLS 1.3 both stay supported, for visitors, origins and internal links. Nothing becomes TLS 1.3 only.
2. Compatibility is never bought by skipping certificate validation or by accepting a weaker protocol than today.
3. An upgrade keeps every stored setting, certificate, API field and origin choice. A stricter default applies to new objects only.
4. A cipher, protocol or default is removed only after measurements show who still uses it.
5. Post-quantum support is never required from a visitor, an origin, a certificate authority or another service.
6. Only algorithms in the stable TLS library that already ships are used. No extra crypto provider, fork or service.
7. One change at a time, on one edge first, with a way back that needs no new release.

## What the review measured

Post-quantum means safe against a future quantum computer. The hybrid group `X25519MLKEM768` combines today's X25519 with
ML-KEM-768: an attacker has to break both. It protects traffic that somebody records now to decrypt later.

| Question | Result |
| --- | --- |
| Which TLS library serves visitors? | OpenSSL 3.5.10 in the cell image, with no key exchange or cipher directive, so the library defaults decide |
| Does a cell negotiate the hybrid group with a visitor? | Yes, `X25519MLKEM768` with TLS 1.3, when the client offers it |
| Do clients without it still work? | Yes. X25519, P-256 and P-384 work, and TLS 1.2 works. TLS 1.1 is refused |
| What does a cell offer to an origin? | `X25519MLKEM768` first, then X25519, P-256, X448, P-384 and P-521 |
| What does it cost on the wire? | Client side about 1,600 bytes instead of about 400; server hello and certificate 2,454 bytes instead of 1,388 |
| Do the Go services offer it? | Yes, first in the list. `GODEBUG=tlsmlkem=0` removes it |
| Can an operator see or change any of this? | No. Logs hold the TLS version and the cipher, not the group, and no setting exists |
| Would a control work in the shipped image? | Yes. `ssl_conf_command Groups` removed the hybrid group for visitors, `proxy_ssl_conf_command Groups` removed it towards an origin, and `$ssl_curve` reported the group that was used |

These are laboratory handshakes on one machine. They say nothing yet about real client networks.

**Why the size matters.** A client hello of 1,600 bytes no longer fits in one packet. Some old origins, load balancers and
filtering devices drop or misread a hello that arrives in two parts. Networks with deep packet inspection are the most
likely place. Towards visitors, the browser decides what it sends, and no setting on a cell changes that. Towards an origin, the
cell sends the large hello, and nothing falls back when it fails. That side is ours to fix.

## Already good, leave as it is

| Area | What exists |
| --- | --- |
| Visitor TLS | TLS 1.2 and 1.3 only, session tickets off, early data off, HTTP/3 optional with address validation |
| Gateway | Reassembles a client hello that is split over records and packets, with fixed limits |
| Edge to control | Mutual TLS, each edge has its own identity, artifacts are signed with Ed25519 and checked before use |
| Stored secrets | Certificate keys are encrypted, sealed per edge, and rotate with `APP_PREVIOUS_KEYS`; Fleet's vault uses AES-256-GCM with scrypt; backups are encrypted |
| Remote databases | `verify-full` by default |
| Containers | Every production service drops all capabilities and forbids new privileges; the Docker socket sits behind an allowlist |
| Supply chain | Images pinned by digest, actions pinned by commit, signed images and manifests, SBOM, provenance, vulnerability scans, a daily patch pipeline |
| DNS | DNSdist is the only public endpoint, PowerDNS is private, no recursion |
| WAF and application | Managed rules with Observe first, upload scanning, virtual patches, request rules. No new engine is needed |
| Audit | A keyed chain over audit entries with an alert when it breaks |

OCSP stapling stays off. DNS over TLS, HTTPS or QUIC is not planned: this platform answers resolvers, not end users.

## Order of work

Priority: **P1** closes a real gap or unblocks others, **P2** is worthwhile hardening, **P3** is an evaluation or defence in depth.

| Phase | Item | Priority | Default |
| --- | --- | --- | --- |
| 1. See and stabilise TLS | [FEAT-28: show what TLS really negotiates](#feat-28) | P1 | On |
| | [FEAT-29: TLS compatibility test matrix](#feat-29) | P1 | Test only |
| | [FIX-3: allow TLS 1.2 on every internal link](#fix-3) | P1 | On |
| | [FEAT-30: verify origin certificates by default](#feat-30) | P1 | New origins only |
| | [FEAT-31: a written cipher and group policy](#feat-31) | P2 | On, same clients as before |
| 2. Harden inside | [FEAT-32: encrypt database and cache traffic between hosts](#feat-32) | P1 | New fleets, then opt in |
| | [FEAT-33: replace the edge identity authority without re-enrolment](#feat-33) | P1 | Operator action |
| | [FIX-4: always use a separate artifact signing key](#fix-4) | P2 | New fleets, then a warning |
| | [FEAT-34: tighter containers](#feat-34) | P2 | On |
| | [FEAT-35: alerts for certificate and identity misuse](#feat-35) | P2 | On |
| | [FEAT-36: guided HSTS](#feat-36) | P2 | Off, per domain |
| | [FEAT-37: check upstream image signatures](#feat-37) | P3 | On in CI |
| 3. Post-quantum control | [FEAT-38: separate switches for hybrid key exchange](#feat-38) | P1 | Automatic, as today |
| | [FEAT-39: fall back for origins that cannot take it](#feat-39) | P1 | On |
| | [FEAT-40: staged rollout and real network check](#feat-40) | P2 | Operator action |
| 4. Longer term | [FEAT-41: hybrid sealing of certificate keys](#feat-41) | P3 | Off |
| | [FEAT-42: DNSSEC evaluation](#feat-42) | P3 | Paper and prototype |
| | [FEAT-43: post-quantum signature evaluation](#feat-43) | P3 | Paper only |

Phase 1 comes first because phase 3 needs its measurements. FEAT-38 may move forward if an operator reports an origin that
fails only through a cell.

An independent review is still outstanding, see its [scope](external-security-review-scope.md). The best moment is after phase 2.

## Phase 1: see and stabilise TLS

### FEAT-28: show what TLS really negotiates {#feat-28}

| | |
| --- | --- |
| Today | `ssl_protocol` and `ssl_cipher` reach ClickHouse. The key exchange group does not, and nothing is recorded about the handshake with an origin |
| Change | Record `$ssl_curve` as one more low-cardinality value. Count origin handshakes by version, group and result. Show the shares in the TLS posture dashboard |
| Files | `docker/nginx/edge-runtime.conf`, `docker/openresty/request_counts.lua`, `docker/vector/vector.yaml`, a ClickHouse migration, `docker/grafana/dashboards_security.py` |
| Benefit | Every later decision rests on real use instead of a guess |
| Risk | One more dimension makes counters larger. Limit it to a fixed list plus `other`, and measure the row count |
| Tests | A real cell with a hybrid, an X25519, a P-256 and a TLS 1.2 client: each is counted under the right group. Telemetry being down does not stop serving |
| Done when | The dashboard answers "how many requests used TLS 1.2" and "how many used the hybrid group", per domain and per edge |
| Migration and rollback | Add the column first. Older edges leave it empty, shown as "not reported". Rolling back leaves an unused column |

### FEAT-29: TLS compatibility test matrix {#feat-29}

| | |
| --- | --- |
| Today | TLS scripts cover certificates, hostname matching and limits. No test pins which clients and origins must keep working |
| Change | One e2e script that runs a fixed list of clients and origins through a real gateway and cell. Clients: TLS 1.2 with ECDSA and RSA, TLS 1.3 with each classic group, hybrid, hybrid with a small packet size, a hello split over several packets. Origins: TLS 1.2 only, TLS 1.3 only, no hybrid support, a listener that drops a hello above one packet |
| Files | A new script in `tests/e2e`, next to `sni_host_binding.py` and `gateway_ingress.py`; small packets and loss are set inside the test's own network namespace |
| Benefit | A change that would cut off a group of users fails before release |
| Risk | None in production |
| Done when | The current behavior is recorded, including the origin that fails today, and the release gate runs it over IPv4 and IPv6 |
| Migration and rollback | None |

### FIX-3: allow TLS 1.2 on every internal link {#fix-3}

| | |
| --- | --- |
| Today | Visitors, edge control and the agent's calls accept 1.2 and 1.3. The peer cache, the cache tier, the regional hub and the hub's change log source accept only 1.3 |
| Change | Accept TLS 1.2 there too, limited to forward secret suites with authenticated encryption (ECDHE with AES-GCM or ChaCha20). TLS 1.3 stays preferred. Client certificates and name checks do not change |
| Files | `docker/nginx/peer-hop.conf`, `tier-hop.conf`, `peer-server.conf`, `edge-agent/hub.go`, `edge-agent/change_log_source.go` |
| Benefit | Links between sites survive a network device that mishandles TLS 1.3. This is connectivity, not extra strength |
| Risk | A slightly larger protocol surface on private links. Both ends still prove their identity, and no weak suite is offered |
| Tests | Each link with 1.3 on both sides, with one side at 1.2, with a weak suite (refused), and without a client certificate (refused). Mixed old and new edges |
| Done when | No configuration in the repository enforces 1.3 only, and a check in CI keeps it that way |
| Migration and rollback | An old edge keeps using 1.3 with a new one. Roll back by deploying the previous release |

### FEAT-30: verify origin certificates by default {#feat-30}

| | |
| --- | --- |
| Today | `verify_tls` is off unless the user turns it on. Traffic to an HTTPS origin is encrypted, but the cell does not check who answers |
| Change | A new HTTPS origin starts with verification on. The origin test says in plain words why a certificate fails (expired, wrong name, unknown issuer) and offers the fix or a clear opt-out. Existing origins keep their value, with a count of unverified origins and a one-click test |
| Files | `core/app/Support/OriginData.php`, the origin forms and `OriginPoolsRelationManager.php`, origin tests, `docs/guides/proxy-and-origins.md`, OpenAPI |
| Benefit | Stops an impostor between the edge and the origin. The largest practical gain in this plan |
| Risk | A self-signed origin fails when it is added. The form must run the test before saving. An API client that omits the field must not break: keep the old default for the current API version and return a notice |
| Optional? | Yes, per origin. Consider an uploaded private CA per domain as a later step, so a self-signed origin can be verified too |
| Tests | Valid, expired, wrong name and self-signed origins, in the panel and through the API; an update that omits the field keeps the stored value |
| Done when | No origin changes at upgrade, and a new origin with a bad certificate is explained before any visitor sees an error |
| Migration and rollback | No data change. Rolling back restores the old form default; stored values stay |

### FEAT-31: a written cipher and group policy {#feat-31}

| | |
| --- | --- |
| Today | The library default decides. With TLS 1.2 a client can still pick suites without forward secrecy, or CBC suites |
| Change | First, write the order down explicitly: forward secret AEAD suites first, the older ones last, so no client is lost. Then use FEAT-28 to see who still needs the older ones. Remove them only below a share the owner sets, with a notice one release earlier and a Fleet setting to keep them |
| Files | `docker/nginx/edge-runtime.conf`, `docker/nginx/edge-control.conf`, the host rendering in `docker/openresty/host-network.sh`, Fleet settings |
| Benefit | A library update can no longer change the policy silently. Later, recorded traffic cannot be opened with a stolen certificate key |
| Risk | Removing a suite cuts off old devices, and some regions use older devices. That is why ordering and removal are separate |
| Tests | The FEAT-29 matrix before and after gives the same accepted clients in step one. CPU per handshake is measured |
| Done when | Step one: same clients accepted, better suite chosen when both sides support one. Step two: only with recorded numbers |
| Migration and rollback | The Fleet setting restores the previous list, one edge at a time |

## Phase 2: harden inside

### FEAT-32: encrypt database and cache traffic between hosts {#feat-32}

| | |
| --- | --- |
| Today | A remote database uses `verify-full`. The bundled Valkey is reached with a password but without TLS, and the connection pooler uses TLS to PostgreSQL only when offered. Between hosts these depend on the private network or the WireGuard tunnel |
| Change | Fleet issues certificates for the bundled PostgreSQL and Valkey from its own authority. Connections that leave a host use TLS with name checks. Connections inside one host stay as they are |
| Files | `scripts/cdnfoundry_fleet/database_cluster.py`, `render.py`, `compose.prod.yml`, `core/config/database.php`, the node connections page |
| Benefit | A mistake in the private network no longer exposes sessions, queues or data |
| Risk | Expired internal certificates would stop the control plane, so renewal and an alert come first. Slightly more latency per new connection; the pooler hides most of it. TLS 1.2 stays allowed |
| Optional? | Default in a new fleet with more than one control host. Opt in for existing fleets. Not needed over the WireGuard tunnel, and the page says so |
| Tests | Three host install, failover, a standby, certificate renewal under load, a wrong certificate (refused), and the panel's response time before and after |
| Done when | A packet capture between hosts shows no readable command, and failover times do not get worse |
| Migration and rollback | Servers accept both, then clients switch, then plain connections are refused. Each step can be undone alone |

### FEAT-33: replace the edge identity authority without re-enrolment {#feat-33}

| | |
| --- | --- |
| Today | Artifact signing keys rotate in place. The authority behind edge identities does not: replacing it means enrolling every edge again |
| Change | Trust two authorities for a limited time. The control plane announces the next one, signed with the artifact key that edges already trust. Edges renew their identity from it, and the old one is removed when none is left |
| Files | The edge identity code in `core/app`, `edge-agent/main.go`, `docker/nginx/edge-control.conf`, `docs/operations/signing-key-rotation.md` |
| Benefit | A leaked or ageing authority can be replaced during normal work. It is also the path to any future algorithm |
| Risk | An edge that is offline for the whole window has to enrol again. The page must show which edges are still on the old authority |
| Tests | Rotation with edges online, offline, on an older release, and through a hub; an announcement with a wrong signature is refused; roll back halfway |
| Done when | A fleet of mixed versions rotates without a failed request |
| Migration and rollback | Nothing changes until an operator starts a rotation. The old authority stays valid until the last step |

### FIX-4: always use a separate artifact signing key {#fix-4}

| | |
| --- | --- |
| Today | When `EDGE_ARTIFACT_SIGNING_KEY` is empty, `APP_KEY` is used. Fleet installs set it, a manual install can miss it |
| Change | New production installs refuse to start without it. Existing ones that use the fallback keep working and see a warning with the documented rotation steps |
| Files | `core/config/edge.php`, `core/app/Support/ArtifactSigner.php`, the production preflight, the manual installation guide |
| Benefit | One leaked key no longer opens both stored secrets and artifact signing |
| Risk | Changing the key without rotation would make edges refuse updates, so the software never changes it by itself |
| Tests | New install without the key (clear error), an upgrade with the fallback (works and warns), then a rotation away from it |
| Done when | No new installation can share the two keys |
| Migration and rollback | Uses the existing rotation, which has a documented way back |

### FEAT-34: tighter containers {#feat-34}

| | |
| --- | --- |
| Today | Capabilities are dropped everywhere. Many services still have a writable root file system or no process limit: the web server, databases, Valkey, PowerDNS, DNSdist, ClickHouse, Vector and the monitoring services |
| Change | Set a process limit on every service, from a measured peak with room. Then make the root file system read-only with named writable paths. Then start as a non-root user where the image supports it, so `DAC_OVERRIDE` and `SETUID` can go |
| Files | `compose.prod.yml`, `scripts/ci` checks, the node type pages |
| Benefit | A bug in one service has less to write to and cannot exhaust the host |
| Risk | A limit that is too low stops a database under load. A forgotten path stops a restart. Data directories may need a new owner |
| Optional? | Mandatory once a service passes. One service per change, never all at once |
| Tests | For each service: start, load, restart, upgrade from the last release, backup and restore. A CI check lists the services that still have an exception and why |
| Done when | Every service has a process limit, and each remaining writable or root service has a written reason |
| Migration and rollback | Compose only, no data change except ownership, which the previous release must still be able to read |

### FEAT-35: alerts for certificate and identity misuse {#feat-35}

| | |
| --- | --- |
| Today | Alerts exist for handshake failure spikes, expiring certificates and identities, and a broken audit chain |
| Change | Add: an edge identity used from an address the fleet does not know, repeated refused identities, an internal certificate close to its end, an unexpected change in the share of TLS versions, and administrator sign-ins without a second step. Each has a runbook entry |
| Files | `docker/prometheus/security-alerts.yml`, `docs/operations/runbooks.md`, the generated alert reference |
| Benefit | A stolen identity or a network that interferes with TLS is noticed in minutes |
| Risk | Noise. Each alert runs for two weeks without notifying before it may |
| Tests | Rule unit tests, and one real trigger per alert |
| Done when | Every alert has fired once in a test and names one clear action |
| Migration and rollback | Remove the rule |

### FEAT-36: guided HSTS {#feat-36}

| | |
| --- | --- |
| Today | A domain user can add the header by hand with a header rule. HSTS tells browsers to use only HTTPS for a while |
| Change | One setting per domain with safe steps: five minutes, one week, one year. It can be turned on only while the domain has a valid certificate and the HTTPS redirect. Subdomains are a separate choice with a warning, and the preload list is explained but never set |
| Files | Proxy settings in `core/app`, `docker/openresty/runtime.lua`, `docs/guides` |
| Benefit | Closes the first plain HTTP visit without the usual way of locking oneself out |
| Risk | Browsers remember it, so turning it off does not help at once. The first step is therefore short, and turning it off sends `max-age=0` |
| Tests | Each step, off, a missing certificate (refused), an existing header rule wins, plain HTTP never carries the header |
| Done when | A user can turn it on and back off without support |
| Migration and rollback | Off for every existing domain. Existing header rules stay |

### FEAT-37: check upstream image signatures {#feat-37}

| | |
| --- | --- |
| Today | Upstream images are pinned by digest. The digest is not checked against a signature of the publisher |
| Change | When a pinned digest changes, CI checks the publisher's signature where one exists and lists the images that have none |
| Files | `scripts/ci`, `tests/supply_chain`, `docs/operations/software-supply-chain.md` |
| Benefit | A swapped upstream image is caught before it is pinned |
| Risk | Publishers change how they sign. A failure stops the change to a new digest, never a deployment |
| Done when | Each pinned image is marked verified or "not signed by its publisher" |
| Migration and rollback | CI only |

## Phase 3: post-quantum control

### FEAT-38: separate switches for hybrid key exchange {#feat-38}

| | |
| --- | --- |
| Today | On everywhere by library default, with no control |
| Change | Three Fleet settings, for the whole fleet or for one node: visitors, origins, internal links. Each is `auto` (offer hybrid and classic, as today) or `classic`. There is no "hybrid only" value |
| How | Cells: `ssl_conf_command Groups` and `proxy_ssl_conf_command Groups`, written when the cell starts, the way `EDGE_HTTP3` is. Go services: a curve list in the TLS configuration, not an environment variable |
| Files | `docker/openresty/host-network.sh`, `docker/nginx/edge-runtime.conf`, `origin-proxy.conf`, `edge-agent`, `scripts/cdnfoundry_fleet/render.py`, the Fleet settings pages |
| Benefit | An operator can turn off one direction on one site in minutes, without a release and without touching the others |
| Risk | A wrong group name stops a cell from starting, so Fleet accepts only the two values. `classic` gives up protection against later decryption. For visitors it makes only the server's answer smaller: the browser still sends its large hello |
| Performance | About 1 KB more in each direction per full handshake. CPU is to be measured on the benchmark host, not assumed |
| Tests | Each switch alone, all three together, both values through the FEAT-29 matrix, HTTP/3 included, and the negotiated group read back from FEAT-28 instead of from the configuration |
| Done when | The setting and the group seen in telemetry agree for every direction |
| Migration and rollback | An upgrade keeps today's behavior (`auto`). Rolling back is setting `classic`, one host at a time |

### FEAT-39: fall back for origins that cannot take it {#feat-39}

| | |
| --- | --- |
| Today | An origin or a device in front of it that drops the larger hello fails with a gateway error. Nothing retries without the hybrid group |
| Change | When a handshake fails before any request byte was sent, try once more with classic groups inside the same time budget. If that works, remember the origin for a limited time and use classic directly. A domain user sees "Your server does not support the newer key exchange. The connection is still encrypted." An origin can also be set to classic by hand |
| Files | `docker/nginx/origin-proxy.conf` (classic twins of the two HTTPS locations, shared by all domains), `docker/openresty/runtime.lua`, `origin_health.lua`, `OriginData.php` |
| Benefit | Old servers keep working while everything else keeps the better protection |
| Risk | Someone on the path can force the fallback. That gives classic TLS 1.3 or 1.2, which is today's standard, and certificate verification does not change. A certificate error must never cause a retry. The retry counts in the existing retry limits, and the memory is a bounded table |
| Tests | An origin that drops the large hello, one that resets it, one that is really down (no extra delay beyond the budget), one with a bad certificate (no retry), a `POST` (sent once), and a full table |
| Done when | The origin that fails in the FEAT-29 matrix today answers, and a healthy origin sees no extra connection |
| Migration and rollback | A new optional field; older edges ignore it. Off by setting origins to `classic` |

### FEAT-40: staged rollout and real network check {#feat-40}

| | |
| --- | --- |
| Today | Only laboratory handshakes exist |
| Change | Compare `auto` and `classic` on staging: two edges, same traffic, one value each. Check from several networks and countries through the existing Internet measurements, including mobile networks and networks with deep packet inspection. Publish what was tested and what was not |
| Benefit | The default rests on evidence |
| Risk | Measuring from a few networks does not prove all networks. The page must say so |
| Done when | Handshake failures, median and slowest handshake times, and CPU are recorded for both values. `auto` stays the default only if failures do not rise measurably. Otherwise the affected direction becomes `classic` |
| Rollback | FEAT-38 on the affected edges |

## Phase 4: longer term

### FEAT-41: hybrid sealing of certificate keys {#feat-41}

| | |
| --- | --- |
| Today | A certificate key is sealed for one edge with ECDH P-256, HKDF and AES-256-GCM, and travels inside mutual TLS |
| Change | A second `algorithm` value that adds ML-KEM-768 to the existing exchange. Edges announce that they can read it; others keep getting the current one |
| Files | `EdgeKeyEnvelope` in `core/app`, `edge-agent`, the identity renewal of FEAT-33 |
| Benefit | Small. The transport already uses the hybrid group between current releases, and a certificate key lives only months. The value is in depth |
| Risk | PHP needs ML-KEM from its stable OpenSSL extension. If it is not there, wait: no extra library |
| Done when | Mixed fleets work, test vectors match between PHP and Go, and the old value still opens |
| Rollback | Stop announcing it; both values stay readable for one release |

### FEAT-42: DNSSEC evaluation {#feat-42}

| | |
| --- | --- |
| Today | Zones are unsigned, and the documentation says so |
| Change | Decide with a prototype whether signing can work with geographic answers, wildcard records, both ways of distributing zones, and a nameserver change without an outage |
| Benefit | Protects against forged answers for domains whose owner wants it |
| Risk | High. A wrong key or DS record takes a whole domain offline, answers grow, and live signing costs CPU. It would be optional, per zone, and need a new admission |
| Done when | A written recommendation with measured answer sizes and queries per second, signed and unsigned |
| Result | Possible when every node signs. See the [evaluation](../records/dnssec-evaluation.md); it continues as [FEAT-44](../roadmap.md#feat-44) |

### FEAT-43: post-quantum signature evaluation {#feat-43}

| | |
| --- | --- |
| Today | Visitor certificates use ECDSA or RSA. Artifacts, manifests and tags use Ed25519 or Sigstore |
| Change | None now. Look once a year at whether public authorities issue ML-DSA certificates and whether browsers accept them. For artifacts, FEAT-33 and the existing key rotation already give the way to add a second signature |
| Why wait | A signature cannot be broken backwards: a future attacker cannot forge yesterday's handshake. The signatures are also far larger |
| Done when | The yearly note is added here |

**Note of January 2027: nothing to do.** Chrome [has no plan](https://blog.google/security/cultivating-a-robust-and-efficient-quantum-safe-https/?hl=en_GB)
to accept traditional public certificates with post-quantum signatures. It works on a new, smaller form, Merkle Tree Certificates, with first
public ones announced for the first quarter of 2027 and a root program for the third. During that trial every connection still has a normal
certificate behind it. Look next in January 2028, or earlier if a certificate authority this platform uses offers them through ACME.

## Not planned

| Idea | Reason |
| --- | --- |
| TLS 1.3 only, anywhere | Cuts off clients, origins and networks |
| Hybrid only, or post-quantum certificates now | Would require support from others |
| A separate crypto provider, a patched library or a crypto service | Experimental or extra parts in the serving path |
| A secrets manager or service mesh as a requirement | One more service that can stop the control plane. Fleet's vault covers it |
| A second WAF engine | The existing one has room; see the [limitations](../../docs/operations/security-limitations.md) |

## Each phase is finished when

- the FEAT-29 matrix gives the same or a better result than before the phase;
- an upgrade from the latest release and the way back were run with traffic, with old and new edges side by side;
- the user pages explain each new setting with an example, and the limits say what was not tested;
- nothing found during the work that could be exploited is written here. That goes through a
  [private report](../../SECURITY.md).
