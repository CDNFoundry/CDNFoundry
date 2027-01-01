---
title: Troubleshoot by symptom
description: Start from what you see, such as a domain that does not resolve, and follow the checks in order to the fix.
---

# Troubleshoot by symptom

Find what you see below. Do the checks in order and stop at the first one that
fails. Each symptom ends with the fix and a link to the full page.

::: warning Repair desired state, not derived state
Do not edit PowerDNS rows, generated edge files, or agent state to make a
symptom go away. Fix the setting in the panel or API and let the change
activate. See [Troubleshooting](index.md).
:::

## The domain does not resolve

1. Ask the authoritative server directly: `dig @<your DNS host> example.com SOA`.
   If it answers, the zone is published and the problem is delegation.
2. Compare the nameservers shown for the domain with the public NS answer from
   two resolvers. They must match.
3. Open the domain's DNS deployment and its operation. If it is pending or
   failed, read the error.
4. If DNSdist answers SERVFAIL, check that PowerDNS is healthy and its
   migration ran.

**Fix:** correct the delegation at your registrar, or fix the error the
deployment shows and reconcile that one domain.
Details: [DNS troubleshooting](dns.md).

## The certificate is not issued

1. The domain must be active and nameserver-verified, and must have a proxied
   hostname. A DNS-only domain never gets a certificate.
2. Check that ACME is enabled and that the order budget is not used up.
3. Open the latest order and its challenge. Query the TXT record through your
   public authoritative DNS.
4. Only when DNS is correct, check access to the CA and the host clock.

**Fix:** fix DNS first, then let the order retry. Do not delete the active
certificate. Details: [TLS and cache](tls-and-cache.md).

## A PoP is not syncing

1. Look at the edge's heartbeat. A stale heartbeat means the agent cannot reach
   the control plane.
2. Check the agent container, the client certificate expiry, and edge-control
   reachability on port 8443.
3. Read the agent log for the stable rejection reason. Common ones are a bad
   signature, an expired delivery, or an incompatible version.
4. Check that the agent's runtime directory is writable and has space.

**Fix:** repair the cause the log names. The PoP keeps serving its last good
state in the meantime. Do not reset sequences or delete agent state.
Details: [Edge and origin](edge-and-origin.md).

## The cache is not hit

1. Request the same URL twice and read the `cdnf-cache-status` header (the prefix is the platform's public header prefix).
2. Check that caching is enabled for the domain and that development mode has
   not expired.
3. Check the request: method, `Authorization`, and bypass cookies.
4. Check the response: status, `Set-Cookie`, `Cache-Control`, `Vary`, and size.
5. Check the query-string setting. A changing query string is a new key.

**Fix:** change the cache setting, or change what the origin sends. Details:
[TLS and cache](tls-and-cache.md#expected-response-is-not-cached).

## Every PoP still fetches from the origin with a cache tier on

1. Run `scripts/cdnfoundry-fleet cache-tier status`. The region of the PoPs must be under `regions`, not under `regions_without_tier`.
2. Check that `apply-config` ran on every edge host. A cell without its files says `serving without the cache tier` in its log when it starts.
3. From a PoP, check that the tier host accepts a connection on TCP `18611`. A firewall in front of the host must admit it too.
4. Check that the domain is on the same cell number on both hosts. A cell asks only the cell with its own number.
5. Check that the request can be cached at all: see [The cache is not hit](#the-cache-is-not-hit).

**Fix:** add a tier host to the region, deploy, or open the port. Details: [Regional cache tier](../operations/cache-tier.md#when-the-tier-does-not-answer).

## HTTPS shows the wrong certificate

1. Confirm the name you request matches a hostname on the domain.
2. Check the domain's TLS mode and that a certificate is active.
3. Check that each PoP reports the latest revision.

**Fix:** activate or upload a certificate that covers the name, then wait for
the revision to reach the PoPs.
Details: [TLS and cache](tls-and-cache.md#https-serves-the-bootstrap-certificate).

## The origin test fails or the site returns an error

1. Read the stable result of the origin test. It tells DNS, unsafe address,
   connect timeout, TLS, status, and response timeout apart.
2. Check the SNI and `Host` header values separately.
3. Remember that an origin that resolves to a blocked address is rejected on
   purpose.
4. For a TLS failure, open **Origin health** in the record's row menu and read **Certificate**. It tells an
   expired certificate, a wrong name, and an unknown authority apart.

**Fix:** correct the origin address or its TLS settings, then test again. What to do for each certificate problem:
[Verify the origin certificate](../guides/proxy-and-origins.md#verify-the-origin-certificate).
Details: [Edge and origin](edge-and-origin.md#origin-test-fails).

## Visitors behind one network cannot open any HTTPS site {#old-firewall}

An old firewall can drop the first message of a connection when it is longer than one packet. The post-quantum key exchange makes it
longer. The same visitors then also fail on other large sites.

1. Set the key exchange of one edge to classic, as in [Turn it off or on](../operations/key-exchange.md#turn-it-off-or-on).
2. Ask a visitor to try again at that edge.
3. If it helps, keep the setting until that network updates its firewall. If not, set `inherit` again: the cause is another one.

Origins with the same trouble need nothing: the edges [fall back by themselves](../operations/key-exchange.md#origins-that-fail).

## An upload is refused

The site answers `403`, `415` or `503` to a file upload on a domain that uses upload scanning.

1. Open the domain's security logs and read the reason: `upload_blocked`, `upload_unsupported` or
   `upload_scan_unavailable`.
2. For `503`, check **Upload scanner** on the edge in the Admin panel.
3. For `415`, check whether the client compresses the request or sends one file in several parts.

**Fix:** switch the domain to Observe while you find out why, or change the path's settings.
Details: [Upload scanning](../guides/upload-scanning.md#refusals).

## A normal request is recorded as a virtual patch match

1. Open the domain's **Security events** and find the reason **Virtual patch matched, logged**. The rule is the CVE. In this release the
   request was not refused: patches only log.
2. If you do not run the software named for that CVE on the [patch list](../reference/virtual-patches.md), or your software is
   already updated, open the **Virtual patches** sheet, tick that CVE under **Turn off patches**, and choose **Save**.
3. Report the match to whoever runs your platform, with the CVE, the method, and the path. A patch that matches normal requests
   should be removed from the next release.
4. If you see a refusal (status 403) and no patch match, look at **Security events** for the reason: it comes from another
   control, such as a firewall rule or the managed WAF.

## A real visitor is challenged or blocked as a listed network

1. Open the domain's **Security events** and find *Listed network blocked* or *Listed network challenged*. The rule is
   `spamhaus_drop`.
2. An administrator searches the visitor's address on **Investigate**. **Public threat lists** shows the network that matched.
3. To let this visitor in now, add a firewall rule with the visitor's address and the action **Allow**. Your own rules come first.
4. To stop refusing anyone, set **Listed networks** on the domain to **Log**.
5. The owner of the network can ask Spamhaus to remove it. The platform reads the list once a day.

## A search or AI crawler is challenged or blocked

1. Open the domain and read the **Verified crawlers** row on the **Protection** card. The crawler's group must be on. If there is
   no such row, an administrator turns on **Verify crawlers** under **Platform settings**.
2. Check that the crawler is [offered](../guides/security.md#verified-crawlers). Google's crawler is not.
3. An administrator reads **Address lists** under **Platform settings → Verified crawlers**. A list that says **not read yet** has
   no address to match. **Last try refused** names why; the control node needs outbound HTTPS to the operator.
4. Check the visitor's address. The lists hold IPv4 networks only, so a visit over IPv6 is not verified. A new address may not be
   on the list the platform holds.
5. Find the request on the **Security events** tab. A block by your firewall rules, the WAF, or a rate limit applies to a verified
   crawler too. Change that rule, or add an `allow` rule for an [IP list](../guides/security.md#ip-lists).

## Fleet waits at Show the plan

After you choose **Show the plan for vX**, Fleet may need to download Cosign to verify
the release signature. Fleet web and `upgrade --plan-only` show no download progress.
The checkout on the machine running Fleet determines which verifier it needs. You can
see this wait on your first upgrade from 2.7.0 using a 2.8.1 or newer checkout.

On macOS or Linux, leave the plan running. In a second terminal on the same machine,
run this command twice a few seconds apart:

```sh
ls -lh "${XDG_CACHE_HOME:-$HOME/.cache}/cdnfoundry-fleet/" | grep cosign
```

If the `.partial` file grows, let the download finish. Restarting the process discards
that progress. Fleet checks the file against its pinned SHA-256, renames it, and continues
preparing the plan. Later runs reuse the verified file. If Fleet prints an error, follow
[Fleet cannot verify a release](#fleet-cannot-verify-a-release).

If the transfer stalls and you use `python3 scripts/fleet-web.py` on macOS, stop the
waiting preview with Ctrl+C in the terminal that launched it. From the same checkout,
run this to retry with a progress meter using Fleet's Python environment:

```sh
PYTHONPATH=scripts "$HOME/.config/cdnfoundry-fleet/venv/bin/python" - <<'PY'
import subprocess
from cdnfoundry_fleet.release_trust import cosign_binary

def download(url, target):
    subprocess.run([
        "curl", "--fail", "--location", "--proto", "=https",
        "--progress-bar", "--retry", "2", "--connect-timeout", "20",
        "--speed-limit", "1024", "--speed-time", "90",
        "--output", str(target), url,
    ], check=True)

print("Verified and cached:", cosign_binary("checkout release", download=download))
PY
```

When you see `Verified and cached`, run `python3 scripts/fleet-web.py` and choose
**Show the plan for vX** again. You can review the plan before applying the upgrade.

## A Fleet command says No module named {#fleet-no-module}

`./scripts/cdnfoundry-fleet` stops with `ModuleNotFoundError: No module named 'cryptography'`. Nothing has changed on any
host. Your system Python lacks a library that Fleet needs. Fleet web still works, because it installs its libraries in its
own Python environment.

**Fix:** on macOS or Linux, run the command with that Python, from the checkout:

```sh
~/.config/cdnfoundry-fleet/venv/bin/python ./scripts/cdnfoundry-fleet upgrade --plan-only
```

The same start works for every Fleet command. If the file does not exist, run `python3 scripts/fleet-web.py` once, stop it
with Ctrl+C, and try again.

## Fleet cannot pull an image

An upgrade stops at `HOST:prepull` with `could not pull REPOSITORY@sha256:DIGEST`. No host has changed. The end of the
message gives the reason:

- **`403 Forbidden`:** the registry refuses this host. If the same image pulls on another machine, follow
  [Airgap upgrade](../deployment/upgrade.md#airgap-upgrade).
- **A timeout or `connection refused`:** the host cannot reach the registry or its name server. Fix the network or DNS,
  then [run the upgrade again](../deployment/upgrade.md#rerun). If the host must stay offline, use the airgap upgrade.

## Fleet cannot verify a release

`upgrade`, `set-release`, or a Fleet web action stops with `Fleet cannot check the CI signature of release vX.Y.Z on
this machine`. Fleet checks the signature with a cosign build it downloads once; Docker is not needed.

1. Read the cause after the colon. `could not be downloaded` means the Fleet machine cannot reach `github.com`.
   `does not match its pinned SHA-256` means the download was changed on the way; Fleet did not run it.
   `has no build for` names a system and processor that cosign does not ship for.
   `trusted root ... is missing or altered` means the checkout's `sigstore_trusted_root.json` was changed or removed.
   `could not load its trust material` means cosign could not read the trusted root. A Fleet checkout from 2.8.3 or
   earlier instead reports `does not verify ... tuf refresh failed ... 403`: it fetches the root from
   `tuf-repo-cdn.sigstore.dev`, which some networks block. The release is not at fault.
2. Run `curl -sI https://github.com` on the Fleet machine. It must answer.

**Fix:** allow HTTPS from the Fleet machine to `github.com`, restore the checkout with `git checkout -- scripts/`,
check out `v2.8.4` or later in the Fleet checkout (it ships the trusted root), or run Fleet on a supported machine, then retry. The
`--accept-unverified-release` option does not apply: it covers only releases that lack proofs, and this release has
them. Details: [Security patches](../operations/security-patches.md#verifier-unavailable).

## The panel shows the base release after a security patch

After an upgrade to a security patch such as 2.8.6, **Release** on the Overview and the version at the bottom of the
menu still show the base release, such as 2.8.5. Edges show the patch number.

1. Open **Infrastructure → Edges** and then an edge. **Agent version** shows the patch number, so the patch is
   installed.
2. Compare the patch with the release that fixed the display. Security patches of 2.8.6 and earlier report the base
   release. Their images and fixes are the patch; only the number shown is old.

**Fix:** none is needed for serving or security. The panels show the patch number from the next release on. Details:
[Security patches](../operations/security-patches.md#patch-content).

## Backups fail with a read-only file system

The `backup.create` and `backup.prune` operations fail in **Operations**, and their error says
`unable to open cache: mkdir /home/www-data/.cache: read-only file system`.

1. Open **Operations** with **Unresolved failures** on and open the failed backup.
2. Check the release: 2.8.6 ships restic 0.20, which stops when it cannot write its cache. 2.8.5 and earlier only
   warned.

**Fix:** upgrade to a release that keeps the restic cache in `storage/restic-cache`. Then take a backup again with
`POST /api/admin/backups` or `php artisan cdnf:backups:create --wait`, and acknowledge the old failures. Details: [Backup and recovery](../operations/backup-and-recovery.md).

## Backups fail because the repository is locked

The `backup.create` and `backup.prune` operations fail in **Operations** every night, and their error says
`unable to create lock in backend: repository is already locked exclusively by PID ...`, with a lock created hours or
days ago.

1. Open **Operations** with **Unresolved failures** on and open the failed backup.
2. Compare the lock's creation time with the last backup or prune that stopped without finishing, for example one the
   out-of-memory killer ended. A killed restic run leaves its exclusive lock in the repository.

**Fix:** from 2.11.0 on, a backup or prune that finds the repository locked runs `restic unlock` once and tries again.
`restic unlock` removes only stale locks, so a run that is still working keeps its lock and the new run still fails.
On an earlier release, run `restic unlock` once in the core container, with the same repository settings the
application uses, then take a backup again with `php artisan cdnf:backups:create --wait` and acknowledge the old
failures. Details: [Backup and recovery](../operations/backup-and-recovery.md).

## The first migration stops at the signing key {#signing-key-shared}

`php artisan migrate` ends with *EDGE_ARTIFACT_SIGNING_KEY is not set*, *has the same value as APP_KEY*, or *still has the
value of the template*. This happens only on a new production installation.

**Fix:** set `EDGE_ARTIFACT_SIGNING_KEY` in `.env.prod` to the output of `openssl rand -hex 32` and run the migration again.
An installation that already has edges is never stopped here. It shows the component **Artifact Signing Key** as degraded;
follow [Leave a key shared with `APP_KEY`](../operations/signing-key-rotation.md#shared-key).

## Fleet refuses an object store change

`object-store add`, `remove`, `replace`, `configure-object-store`, `update-node` or `remove-node` stops with a message
about masters, copies, or nodes. Fleet refuses before it contacts any host, so nothing changed.

1. `is a Raft master`: the node is one of the three masters of the distributed [object store](../operations/object-store.md).
   Removing, disabling or re-roling it would risk the master quorum.
2. `needs at least 3 enabled object-store nodes`, `needs 3 serving nodes`, or `at least 2 object-store nodes that are not
   draining`: the store keeps two copies of every volume and must still place both after one node fails.
3. `already serves requests`: the node is already in the balancer. Add a new node with `add-node --role object-store`
   (a distributed store holds it out of the balancer until `object-store add` activates it).
4. `is already a master` or `cannot replace itself`: choose a new node that is not a master, and a different node.
5. `No master answered`, `Timed out after 600s waiting for ... to join the cluster`, or `still under-replicated`:
   the change started and a step failed. Fleet restored the previous inventory and activated it again; the message says
   so. Read the cause after the colon, fix it (host reachable, firewall allowlist applied, disk free), then run the
   change again. If the message says the rollback did not finish, run `object-store rollback` once the cause is fixed.

**Fix:** follow the procedure in [The object store](../operations/object-store.md#add-a-node): add the replacement or
extra node first, then remove or replace the old one.

## Fleet refuses a node change

`node add`, `remove`, `change-role`, or `plan` prints `Refused:` and a reason, and exits with code 3. Fleet refuses before it changes any host, so nothing changed.

1. `is the last PoP`: add and activate another PoP first, so traffic has somewhere to go.
2. `leaves 1 DNS node(s)`: the platform needs two DNS nodes so `ns1` and `ns2` answer from different hosts. Add a DNS node first.
3. `answers for ns1` or `ns2`: the glue at your registrar points at this node. Move the name, see [Move ns1 or ns2](../operations/node-changes.md#move-ns1-or-ns2).
4. `answered for a platform nameserver until recently`: resolvers may still hold its glue address. Wait the time the message shows.
5. `point(s) at` the node, naming a nameserver and `platform` or `pair N`: a nameserver or a customer nameserver pair under **System DNS identity** uses the node's address. Move that name to another DNS node in the admin panel and at the registrar, wait for the glue TTL, then remove the node. `could not read the nameserver addresses` means the control node did not answer: fix that first.
   - `anycast address`: the node is one of the DNS nodes that serve an anycast nameserver address, and fewer than two others would remain. Add a DNS node, record it with `node nameservers --address <address> --nodes ...`, or take the address out of the System DNS identity and run `node nameservers --address <address> --forget`.
   - `Fleet has no record that ... is one of the DNS nodes that serve it`: the control plane marks the node's own address Anycast, but Fleet was never told which nodes serve it. Record them with `node nameservers --address <address> --nodes ...`. See [Anycast nameserver addresses](../operations/node-changes.md#shared-nameserver-addresses).
6. `The last node change (...) is running` or `failed`: run `node rollback`, then the change again.
7. `is a role change Fleet makes in place`: only `edge`, `dns`, and `dns-edge` change in place. Add a new node with the new role, then remove the old one.
8. `is the last control node`, or `A second control node is a standby`: use the [control commands](../operations/set-up-control-plane-ha.md).
9. `is the monitoring host` or `is the logs host`: [move monitoring](../operations/node-changes.md#move-the-monitoring-host) to another host first. `holds the usage database`: move usage to another database first.
10. `would be used by edges before it holds the change log`: add the hub with `add-node --draining`.
11. `No enabled control node`: the control plane must publish DNS for a PoP. Enable the control node first.
12. `has no private address`, `is not a private address`, or `have the same private address`: turn the [private network](../operations/node-connections.md) on with `network apply`, or set each node's own address with `update-node --private-address`.
13. With a two-node control plane, `control status` lists `application_pending`: a promotion could not move those nodes, and the gateway leaves them out. When they answer, run `cdnfoundry-fleet control follow`.
14. `does not answer its health check, so ... stays`: repair the control node's `web` and `core` first, then remove the application node.
15. `is already behind the gateway`: the node is added already.

If a step failed after the change started, the message says that Fleet restored the previous inventory. Read the cause after the colon, fix it, and run the change again. `node rollback` finishes a rollback that did not complete.

**Fix:** follow [Add, remove, or re-role a node](../operations/node-changes.md).

## A monitoring move waits or is refused {#monitoring-move}

`monitoring move` prints `waiting` and ends, or `monitoring plan --change move` prints `Refused:`.

1. `point grafana... and telemetry... at`: change the two DNS records, wait for their TTL, and run the same command again. With names that are not public, add `--dns-ready`.
2. `a certificate for telemetry...`: the new host cannot serve the name yet. Check that both names point at it and that TCP 80 and 443 reach it, or store your own certificate with `management-tls`. Then run the same command again.
3. `could not be rendered`: the reason follows. `externally reachable control PostgreSQL endpoint` means the new host needs `GRAFANA_POSTGRES_HOST`, see [Set up a dedicated monitoring host](../deployment/production-fleet.md#set-up-a-dedicated-monitoring-host).
4. `is a monitoring member` or `a member of the ClickHouse cluster`: take that member out first.
5. `A rollout in waves is held`: finish it with `rollout resume`, or return its hosts with `rollout rollback`.
6. `No SSH login is saved`: run `node-ssh`. For a monitoring host that is dead, add `--failed`.
7. `The last monitoring change (move ...) is waiting`, `running`, or `failed`: run that move again, or `monitoring rollback`.

Nothing has stopped while a move waits: the old host still serves.

**Fix:** follow [Move the monitoring host](../operations/node-changes.md#move-the-monitoring-host).

## A link between two nodes is down {#private-link-down}

For the [private network](../operations/node-connections.md). `network status`, `doctor`, and `topology review` name the pair.

1. Run `cdnfoundry-fleet network status`. The message says which side failed and why.
2. `no recent handshake`: allow the tunnel's UDP port between the two public addresses in the provider's firewall.
3. `the tunnel interface is down`: on that host, run `systemctl restart cdnfoundry-network`.
4. A private path that stopped answering: run `network apply`. A pair without a private path moves to the tunnel.
5. `The private network cannot be set up`: the reason follows. A tunnel range in use needs `--range4` or `--range6`; two hosts behind one NAT need a private network between them.
6. `does not carry traffic`: nothing changed. Open the UDP port named in the message and run `network apply` again.

**Fix:** see [How nodes connect](../operations/node-connections.md#when-a-link-is-down).

## The control database does not accept writes with failover on

For [automatic database failover](../operations/database-failover.md).

1. Run `cdnfoundry-fleet database status`. It shows the primary, the standby, and whether etcd is healthy.
2. No primary and etcd unhealthy: two of the three etcd members (control node, standby, witness) must be running and must reach each other on their private addresses.
3. No primary and etcd healthy: the standby was not synchronous when the primary was lost, so it is not promoted. Bring the old primary back. Do not force a promotion, it loses committed changes.
4. `protected` is `false` but writes work: the standby is down or still copying. Repair it, or replace it with `database replace`.
5. An unfinished change blocks the next one: after a failed `database enable`, run `cdnfoundry-fleet database rollback`. After a failed `database disable` or `rollback`, run it again: it resumes where it stopped.

## A rollout in waves halted {#rollout-halted}

**What you see:** `upgrade --waves` ends with `"halted": true`, or **Upgrade** in Fleet web shows **Rollout in waves** with a
reason, and the other hosts still run the old release.

**Why:** a step failed on one host, or the hosts of one wave passed the error rate, latency, or lag limit. Fleet stopped on
purpose so that no later host changes. The reason names the wave and the host or the number.

**What to do:**

1. Run `cdnfoundry-fleet rollout status` and read the reason.
2. "the health reading failed" means Prometheus on the monitoring host did not answer. Check it with `doctor`, then resume.
3. A limit that you judge too strict can be changed with `configure-rollout` before you resume.
4. Run `rollout resume` to continue, or `rollout rollback` to return the hosts the rollout changed.

While a rollout is held, `upgrade` to another release, `apply-config`, and a whole-fleet `rollback` are refused. See
[Roll a release out in waves](../operations/fleet-waves.md).

## Some clients are cut off, or the packet filter is not attached

This applies only to a host with the [packet filter](../operations/fleet-engine.md#packet-filter).

1. Run `cdnfoundry-fleet packet-filter status NODE`. `"attached": false` with a `reason` means the host runs without the filter; see [the alert runbook](../operations/runbooks.md#packet-filter-not-attached).
2. When clients lose DNS answers or new connections, read `ipv4/dropped/syn_rate`, `udp_rate` and the IPv6 counters in the status. A rising count means a source is above its rate: often many users behind one address, or a monitoring system.
3. Raise the rate with `cdnfoundry-fleet packet-filter enable NODE --udp-per-second 50000` (or `--syn-per-second`), or add your own network to the management networks.
4. To rule the filter out, run `cdnfoundry-fleet packet-filter disable NODE`. It detaches at once.

## A change does not show up

For a redirect, rewrite, header, or cache-rule change, also check the domain's
**Rules** tab. Narrow exceptions must precede broader matches. Security checks,
the domain HTTPS redirect, and maintenance can end a request before those rules
run. A permanent redirect can remain in the browser after the edge rule is
removed; check with `curl` without following redirects. See
[Request rule verification](../guides/request-rules.md#check-the-deployed-result).

1. Open the operation returned when you saved. A `202` only means the work was
   queued.
2. Compare the desired revision with the revision each target reports.
3. Check the Horizon queue and failed jobs.

**Fix:** reconcile the smallest affected scope, for one domain rather than all.
Details: [Revisions and operations](../concepts/revisions-and-operations.md).

## OpenTelemetry destination

| What you see | Cause | What to do |
| --- | --- | --- |
| Failing, `HTTP 401` or `HTTP 403` | The receiver refuses the header | Delete the destination and add it again with the right value. Each attempt drops one batch |
| Failing, `HTTP 404` | Wrong address | Give the base OTLP/HTTP address; the platform adds `/v1/logs` |
| Failing, `HTTP 415` or `HTTP 400` | The receiver does not take OTLP JSON | Use a receiver that does, for example an OpenTelemetry Collector |
| Failing with a connection error | No HTTPS, an untrusted certificate, or a private address | Use a public certificate and address |
| Rows rejected | The receiver took only part of a batch | The last error under **Failures** gives its reason |

## Visitors do not reach the origin pool you expect

1. Check that **Offer origin pools (LB)** is on and that the record's **Load balancing**
   has a **Default pool**. Without one the record uses its own origin.
2. The pool is chosen by the visitor's country as the edge's GeoIP data sees it. An
   unknown location uses the default pool.
3. An origin that fails its health check or recent requests is left out. Request the
   health path yourself with the origin's Host header: it must answer 2xx or 3xx
   within 3 seconds.
4. An answer from the cache does not reach any origin.
5. Request logs filtered by **Origin used** = pool show the requests a pool served.

## A page, tab, or button is missing

Many screens appear only when their feature is on, so two people can see
different menus. Check the condition before you suspect a fault:

| Missing | Shown when |
| --- | --- |
| A tab at the end of a tab row | The screen is wide enough for it. Otherwise it is in the **More** menu at the end of the row |
| **Request logs** in either panel | **Platform settings → Request logs** is on |
| **Investigate** in either panel | **Platform settings → Investigate** is on |
| **Look up** on an Investigate report | Outside domain lookups are on, and the report is about a domain or a URL |
| **Block**, **Challenge**, or **Add to IP list** on Investigate | The searched value can be used in a rule: an address, network or AS number, or a URL of a domain you manage. **Add to IP list** takes only an address or network |
| The **Internet** group in the admin menu | **Platform settings → Internet Intelligence** is on |
| **Look up** on **Look up and measure**, and **Read routing now** on a network or an AS number | **Read public routing and registry data** is on. See [No edge measures](../guides/internet-intelligence.md#no-edge-measures) when **Measure** gives no result |
| **Public threat lists** on an Investigate report | A list that covers the searched kind of value is on |
| **Origin pools (LB)** tab on a domain | **Platform settings → Origin pools (LB)** is on, or the domain still has a pool |
| **Load balancing** on a proxied record | The domain has a pool and pools are offered, or the record still uses pools |
| **Verified crawlers** row on a domain's **Protection** card | **Platform settings → Verified crawlers** is on. A domain keeps its choice while the setting is off |
| **False crawlers** field in the **Verified crawlers** sheet | An offered operator says its address list is complete. DuckDuckGo does today |
| **Address lists** on **Platform settings** | **Verify crawlers** is on and saved |
| **Listed networks** row on a domain's **Protection** card | **Spamhaus DROP** and **Let domains act on listed networks** are on under **Platform settings → Public threat lists**. A domain keeps its choice while they are off |
| **Matched in the last 7 days** in the **Listed networks** sheet | The domain has a saved choice |
| **Key exchange** in a record's or a pool's origin | The origin's scheme is HTTPS |
| **Key exchange** in **Origin health** | The last test reached the server only with the classic key exchange |
| **Origin shield** in a domain's **Cache settings** | The operator runs a [regional cache tier](../operations/cache-tier.md), or the domain already chose a region |
| **Virtual patches** row on a domain's **Protection** card | **Platform settings → Virtual patches** is on. A domain keeps its choice while the setting is off |
| **Notifications** in the domain panel | Domain-user channels are on under **Platform settings → Notifications** |
| **Assistant**, or **Ask assistant** on a domain | **Assistant settings** enables the assistant, passes its connection test, and allows your role. It is also hidden while an administrator is logged in as you |
| **Live operational logs** in the admin panel | A Grafana Explore address is set |
| **Rollout in waves** at the top of **Upgrade** in Fleet web | A rollout in waves is held after a halt |
| **Topology** under **Infrastructure** in the admin panel | You are an administrator. A domain user never sees it, and opening `/admin/topology` returns 403 |
| **Theme** button in Fleet web | The menu is fully shown. On a phone it is at the end of the menu strip that runs along the top |
| **First-run setup** in the admin panel | The install is untouched (one user, no domains, no edges, no recorded change) and setup was never finished or skipped |
| **Earlier values** on **Platform settings**, **System DNS identity**, a service pool, or a platform ruleset | Something there has been changed since the upgrade that added it, within the last 90 days |
| **Freeze changes** on **Platform settings** | Changes are not frozen. While they are, **Lift freeze** is shown instead, and a banner appears on every page of both panels |
| **Confirm** on a **Confirm it is you** message | You are in the admin panel and **Ask again before dangerous actions** is on, or you are lifting a freeze |
| **Enforce** on a platform rule | The rule is enabled, has not ended, and its **Mode** is **Shadow** |
| Every tab except **DNS records** and **History** on a domain | The domain's nameservers are verified |
| Rows in the **Paths** tab, and in the path and user agent security tabs, of Analytics | Exactly one domain is selected. With several domains the card asks you to select one |
| **Log push** tab | Domain-user log push is on, or the domain already has a destination |
| **OpenTelemetry (OTLP)** as a destination type | Domain-user log push and **Domain users can add OpenTelemetry destinations** are both on |
| **Scripts** tab | Client-side security is set up on the domain |
| **Users** tab | You are an administrator |
| **Request rows** row, or its **Edit** button, on a domain's **Delivery** card | The button: you are an administrator and the domain is verified. A domain user sees the row only while the domain keeps a sample |
| **Edges reading from this hub** tab and **Hub report** on an edge page | The row is a hub. A PoP shows **Live edge status**, **Cells**, and **Pool endpoints** instead |
| **Hub is behind the change log** or **No edge reads from this hub** under **Needs attention** | The edge is a hub, and the condition holds: more than two minutes behind a published segment, or no PoP of its region (its Fleet region, or its continent when it has none) names it as its source |
| **Move service pool** or **Quarantine domain** | You are an administrator and the domain has a proxied record |
| **Show the plan for vX.Y.Z** on the Fleet web **Security** page | A check found a security patch of the running release and it passed every check |
| **Next node** on the Fleet web **Topology** page | A rule finds a gap that one more node closes. A design that passes every rule has no next node |
| **Anycast nameserver addresses** on the Fleet web **Topology** page | You recorded an anycast address with `node nameservers --address` |
| The customer pair rule on **Topology** | You pressed **Read the nameserver pairs** and the control plane answered |
| **Turn on automatic security patches** on the Fleet web **Security** page | Fleet signs releases with its own key: you have not pinned your own release key |
| **Resume** on the Fleet web **Security** page | Automatic security patches are on and paused after a failed install |

**Fix:** turn the feature on in the setting named, as an administrator. The
[Admin handbook](../handbook/admin/index.md#find-your-way-around) and the
[Domain User handbook](../handbook/domain-user/index.md#find-your-way-around)
list every screen with its condition.

## A Grafana graph is tinted red

The red band is an annotation, not data: the **Critical alerts** switch shades
the time a critical alert was firing, and **Emergency mode** shades the time
emergency mode was on. Open **Now** to see which alert, or turn the switch off
under the dashboard's variables to read the lines plainly. See
[Refresh and annotations](../handbook/grafana.md#refresh-and-annotations).
