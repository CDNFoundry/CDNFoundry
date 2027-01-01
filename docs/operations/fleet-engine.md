---
title: Fleet engine, vault, and local web
description: How Fleet stores its state, reaches nodes over SSH with one key, upgrades from signed release manifests, and serves its local web page.
---

# Fleet engine, vault, and local web

Fleet is the tool that manages your servers. It handles hosts, roles, containers, releases, certificates, backups,
and control-plane high availability (HA). Domains, DNS records, pools, TLS, WAF, and users stay in the admin and
domain panels and in PostgreSQL. Fleet never edits them.

Fleet has a command line (`cdnfoundry-fleet`) and a local web page. Both run the same engine
(`scripts/cdnfoundry_fleet/engine.py`). Neither has logic of its own. Use whichever you prefer. This page explains
what the engine does. For every command and option, see the [Fleet CLI reference](../reference/fleet-cli.md).

For example, you want a new edge host in Singapore. Without Fleet you install Docker, copy the right secrets and certificates, and start the services by hand. With Fleet you add the host to the plan and run one install. Fleet gives that host only what its role needs.

**When an action fails:** Fleet stops and keeps a journal. Fix the cause and run the same command again, and it resumes. If you lose your workstation, the hosts keep serving, and you restore the vault from its backup.

**Who needs it:** everyone who uses the guided or bundle install. If you install [by hand with Compose](../deployment/manual-compose.md), you do these jobs yourself.

## The vault

Fleet keeps all its state in one SQLite file called the vault. The default path is
`~/.config/cdnfoundry-fleet/fleet.db`. The `--vault` option changes it.

Fleet encrypts every file in the vault with AES-256-GCM. The files are state, secrets, PKI, HA material, the SSH
key, pinned host keys, and release manifests. The encryption key comes from your passphrase through scrypt. The
passphrase needs at least 12 characters. Nobody can recover the vault without it.

Give the passphrase in one of three ways: answer the prompt, set `CDNF_FLEET_PASSPHRASE`, or set
`CDNF_FLEET_PASSPHRASE_FILE` to a file path.

Each command works in four steps. It unlocks the vault into a private temporary directory, runs, seals the
changes, and deletes the directory. A command that fails validation seals nothing. An action that fails on a node
does seal, so its journal survives. Run the same command again and it resumes.

`--state-dir` replaces the vault with a plain directory. It is for tests and development only. It stores secrets
unencrypted.

### Backing up the vault

Run `cdnfoundry-fleet vault-backup`. Fleet copies the vault, which is already encrypted, to the same off-host
restic repository that the control backups use. It tags the copy `fleet-vault` and runs `restic check`. On a new
workstation, restore it like this:

```sh
cdnfoundry-fleet vault-restore --repository s3:https://storage.example/bucket/cdnfoundry-control \
  --password-file restic-password
```

You need three things that live outside the fleet: the repository URL, the restic password, and the vault
passphrase. The command refuses to overwrite an existing vault. Add `--snapshot ID` to restore a specific backup.
If you lose the workstation, you do not lose control of the fleet. The fleet also keeps serving while the
workstation is off.

## One SSH key for the whole fleet

Fleet creates one Ed25519 key pair when you create the fleet. The private half stays inside the vault. Print the
public half and add it to `/root/.ssh/authorized_keys` on every host **before** you add that host:

```sh
cdnfoundry-fleet public-key
```

The command prints one public key line. The local web shows the same line on the **Nodes** page. There is no
per-node key and no private key to paste anywhere.

Fleet uses key authentication only. It pins each host key the first time it connects and refuses a node whose key
later changes. Uploads stream a tar archive to a temporary directory on the node and move it into place, so a
dropped connection never leaves a half-written bundle.

To record how Fleet reaches a node and pin its host key, run:

```sh
cdnfoundry-fleet node-ssh --node pop-1 --host 203.0.113.30 --ssh-port 22 --ssh-user root
```

## Reaching nodes as a non-root user

Fleet manages nodes as root. If the SSH user is not root (for example `node-ssh --ssh-user deploy`), Fleet runs
every remote command through `sudo -n`. That user needs passwordless sudo. Fleet never asks for or stores a
password.

## Adding a node

Add the node to the plan, record how to reach it, then bootstrap it. You can do the same on the **Nodes** page of
the local web. Replace the example values with your own:

```sh
cdnfoundry-fleet add-node --node pop-1 --role edge --region eu --location fra \
  --public-ipv4 203.0.113.30
cdnfoundry-fleet node-ssh --node pop-1 --host 203.0.113.30
cdnfoundry-fleet bootstrap --node pop-1 --country DE --continent EU
```

`bootstrap` needs a release first. Run `set-release`: Fleet builds it for the release you chose at setup, verifies the tag signer and the CI-signed release manifest, takes the image digests from that manifest, and signs it with its own key ([How Fleet verifies a release](security-patches.md#fleet-verification)). The checkout must be on the release tag. Pass `--manifest release.json` only if you sign releases yourself.
Bootstrap shows a plan and asks for confirmation. Then it does these steps in order:

1. Pins the host key.
2. Raises the host's network settings where they are lower than CDNFoundry needs, and writes them to
   `/etc/sysctl.d/90-cdnfoundry-network.conf` so they survive a reboot: accept queues
   (`net.core.somaxconn`, `net.ipv4.tcp_max_syn_backlog` 65535), `net.core.netdev_max_backlog` 16384,
   socket buffers (`net.core.rmem_max` and `wmem_max` 16 MiB, `net.core.rmem_default` 1 MiB, which
   DNS uses), SYN cookies, `net.netfilter.nf_conntrack_max` 524288, and the `fq` queue with BBR
   congestion control when the kernel offers BBR. A value you set higher stays as it is. Settings the
   kernel does not offer are listed and skipped. Check them with `sysctl net.core.somaxconn` and
   `cat /etc/sysctl.d/90-cdnfoundry-network.conf`.
3. Detects the host distribution from `/etc/os-release` and installs Docker Engine, the Compose plugin,
   Python 3, OpenSSL, CA certificates, tar, curl, bash, socket inspection, locking, and firewall commands.
   Recipes cover Debian/Ubuntu, Fedora/RHEL-family hosts, Alpine, Arch, and openSUSE/SLES, using apt,
   dnf/yum, apk, pacman, or zypper. The host must use systemd or OpenRC. Unknown distributions or service
   managers stop with an explicit error when automatic preparation is needed; hosts whose dependencies
   and Docker daemon already work are left ready without reconfiguration. There is no universal Linux
   compatibility guarantee. Arch hosts
   need current package databases; Fleet does not perform a whole-system upgrade.
   Docker's signed package repository supplies the Compose plugin on Debian/Ubuntu and RPM hosts when needed.
   Docker and Compose must pass their own runtime checks before Fleet transfers a release.
   For a wildcard DNS bind, Fleet disables only systemd-resolved's local stub listener, retaining its
   upstream resolver through `/run/systemd/resolve/resolv.conf`. It checks name resolution and restores
   the old settings on failure. It does not stop an unrelated DNS server or overwrite a resolver managed
   by another tool: those conflicts stop bootstrap with the occupied addresses.
4. Pre-pulls the release images and checks their digests.
5. Enrolls a PoP (a point of presence, one edge site) and issues its in-memory key material.
6. Uploads the bundle and validates it on the node.
7. Starts the bundle with its own `start.sh`.
8. Runs the health gate.

Package checks ran on the supported distributions. Distribution and service-activation coverage beyond those is not qualified yet.

When Fleet enrolls a PoP, it runs `cdnf:edges:enroll` on the control node. That command creates the edge, joins
every cell slot to the default `shared` pool, and creates the PoP's service endpoint from its public addresses. It
then hands the node its edge ID and a one-time bootstrap token. The country and continent codes place the PoP in
Geo-DNS. Fleet also sends the node's region, so the admin panel can match each hub with the PoPs of its region.

Edge and DNS-edge hosts keep a listener certificate and key, a state encryption key, and (DNS-edge only) the node
key in `/dev/shm/cdnfoundry`. Private keys are owned by UID 10101 with mode 0400; certificates use mode 0444.
Fleet issues them from its own PKI and stores them in the vault. Every deploy also streams an archive directly
into `systemd-creds encrypt --with-key=host`. Only the encrypted credential is stored on the host, at
`/etc/credstore.encrypted/cdnfoundry-edge-material`. This requires systemd with encrypted credential support
(`systemd-creds`, version 250 or later); provisioning fails if it is unavailable. Fleet disables host swap.

Fleet installs `cdnfoundry-edge-material.service` and a Docker dependency. On each boot the oneshot service
decrypts the credential into memory and restores the files before Docker may start. It does not need the
control plane or the Fleet workstation to be online. Empty directories created by failed Docker mounts are
removed; nonempty directories and symbolic links are rejected. A failed restore blocks Docker startup.
Provisioning also restores the material immediately without restarting Docker or unrelated containers.

The encrypted credential is bound to the host's systemd credential key in `/var/lib/systemd/credential.secret`.
It prevents plaintext key files on disk; it does not protect against root access or theft of both the host key
and credential. The Fleet vault remains the external recovery source: replacing a host or losing its credential
key requires Fleet provisioning from that vault. Never generate a replacement edge state encryption key to
recover existing encrypted state. Older installations need a Fleet deploy to install this boot integration.
For a failed boot, inspect `journalctl -u cdnfoundry-edge-material.service -u docker.service`, then use
Fleet recovery below. Do not delete edge state volumes.

### Recover after a host reboot

Update the Fleet checkout on the workstation holding your existing vault, then run:

```sh
python3 scripts/cdnfoundry-fleet recover
```

Use `--vault /path/to/fleet.db` if the vault is not at the default location. To recover one node, add
`--node pop-1`; repeat `--node` to select several. The default is every enabled host in startup order.
The command checks the installed release against the vault, installs edge boot recovery from the existing
vault material, enables and starts Docker on each selected host, and starts only stopped long-running
containers belonging to the installed Compose release. It never pulls images, uploads a bundle, runs
migrations, or starts one-time migration containers. Each host must pass the normal health gate before
recovery proceeds to the next host. A failure stops the command; rerunning it is safe.

Control, DNS, monitoring, edge, and combined DNS-edge hosts all use this command. Hosts without edge
roles retain their persistent secret files and need no edge credential. An edge with missing vault
material fails before any hosts are changed; restore the vault backup rather than creating another key.
The command does not reboot hosts. Qualify a maintenance reboot one host at a time, keeping another PoP
available, and check both container health and fresh edge heartbeats after each reboot.

If a host binds DNS to a wildcard address and `systemd-resolved` already listens on port 53, bootstrap stops before
it starts anything and names the fix:

```sh
cdnfoundry-fleet update-node --node pop-1 --bind-ipv4 203.0.113.30 --bind-ipv6 2001:db8::30
```

Leave out `--bind-ipv6` if the node has no IPv6 address.

## Removing a node

`remove-node` takes the host out of the plan only. It does not stop containers, delete data, or change the host. Fleet then stops managing it, and the next `render` leaves it out of every allowlist and monitoring target. To retire a host, remove it from the plan, then stop its services and delete `/opt/cdnfoundry` and its Docker volumes yourself. For a standby control node, use `control remove-standby`, which also removes it from the edges' address list. To retire a monitoring host, first [move monitoring](node-changes.md#move-the-monitoring-host) to another host, then remove the node.

## Adding a standby control node

Run `cdnfoundry-fleet control add-standby HOST`. It needs only the host address. Fleet then names the node, pins
its host key, installs the prerequisites, reads each node's private replication address, and takes the control
hostname's certificate from the active node's Caddy. It also copies the shared secrets from the vault and runs the
documented sequence. See [Control plane high availability](control-plane-high-availability.md).

## Signed release manifests

A release manifest is a signed file that names exactly what a release contains. Fleet deploys only releases that
a manifest describes. It never changes an image or a config file on a host outside a release.

CI publishes and scans the images but does not sign a manifest. A signer builds and signs one with
`scripts/cdnfoundry-release-manifest`, using an Ed25519 key that stays outside CI, and the digests come
from the published release evidence. The manifest lists:

- every image digest;
- the sha256 of every static config that the production services mount;
- the environment image references CI built;
- the qualification profile (`full` or `security-fast-lane`);
- whether the release holds an irreversible migration;
- which images and configs belong to each role;
- the known vulnerabilities from the Trivy scan.

By default Fleet builds this manifest itself from your checkout and signs it with a key
it keeps in the vault, after it has verified the release tag and the CI-signed release manifest
([How Fleet verifies a release](security-patches.md#fleet-verification)). If you sign releases yourself, pin your public key once:

```sh
cdnfoundry-fleet trust-release-key --key-file release-signing.pub
```

Fleet then accepts only manifests signed with that key and refuses a manifest in any of these cases:

- it is unsigned, or its signature does not verify;
- it did not pass CI;
- it pins an image by tag instead of by digest;
- it describes a different checkout than the one Fleet renders from (a config checksum or image digest differs).

After pulling images, Fleet also refuses an image whose digest differs from the manifest.

## Upgrades

```sh
cdnfoundry-fleet upgrade --manifest release.json
```

The command prints the release diff (images, configs, migrations, nodes affected) and the plan. It asks for
confirmation and then applies the plan. Nodes whose images and configs do not change are not restarted. Add
`--plan-only` to see the plan and change nothing. The upgrade follows these rules:

<div class="steps">

1. Order: DNS hosts, then combined DNS and edge hosts, then PoPs, then the usage database host, then the object-store nodes, then control (a standby
   first, then a planned switchover, then the old active node), then monitoring. The first node of the first changed role is the canary. Nodes go one at a time.
2. Pre-pull fetches every new image and verifies its digest before anything restarts.
3. The new bundle is uploaded next to the active one and validated on the node. Validation refuses a host whose
   `/opt/cdnfoundry` holds files that belong to no release (a `compose.*.yml` overlay or a `hotfix` directory), because a
   swap or rollback starts the services from the bundle alone and would silently drop them. Ship the change in a release.
   Then the bundle is checked by: the bundle's `validate.sh` and the
   service's own validator (`nginx -t`, `dnsdist --check-config`, `caddy validate`, `promtool check config`,
   `amtool check-config`, `vector validate`). A config that fails is never activated.
4. Activation updates the node's files in place and runs `start.sh`. Compose recreates a container only when its own
   configuration changes, so a service that reads a changed file at start would keep the old one. After `start.sh`, Fleet
   therefore reloads or restarts each running service that reads a file changed since the host's last recorded bundle, as the
   [impact map](#what-apply-config-runs) names it (for example a new Vector pipeline restarts Vector, new alert rules reload
   Prometheus). A host with no recorded bundle runs `start.sh` alone. Only a bundle that passed its health gate becomes the rollback
   target. The gate waits a bounded time and checks that every long-running service is running and healthy, DNS answers
   over UDP and TCP (any reply proves serving; a PoP without zones answers REFUSED), ports 80 and 443 accept connections,
   all on the node's bind addresses over IPv4 and IPv6, control answers `/api/health` on its own hostname, and the administrator panel answers its login page to the control host's own
   address (a bare 403 there means the management-network check refuses everyone). If activation or the gate fails, that node returns to its previous bundle and the roll stops.
   When the manifest forbids mixed versions, nodes that already upgraded return too.
5. Progress is journaled per step. If the SSH connection drops, run the same command again and it continues after the
   last finished step.

</div>

### PoPs leave DNS during their restart {#pops-leave-dns}

A PoP that restarts refuses connections for about half a minute. So that no visitor meets that, an upgrade takes one PoP
out of DNS, waits, restarts it, and puts it back. For example, with PoPs in Frankfurt and Singapore: Frankfurt leaves DNS,
visitors move to Singapore, Frankfurt restarts and passes its health gate, DNS answers with Frankfurt again, and only then
Singapore starts.

The plan shows two extra steps for each PoP:

- **drain**, after the new bundle passed validation. The control plane stops publishing the PoP, and Fleet waits for the
  default DNS TTL plus 30 seconds (330 seconds with the default TTL of 300). The PoP keeps serving meanwhile.
- **undrain**, after the health gate. Fleet waits until DNS publishes the PoP again.

What to expect in special cases:

| Case | What Fleet does |
| --- | --- |
| The PoP is the only one that DNS publishes for its pool | It restarts in place, and the log says that visitors can see refused connections |
| An operator drained the PoP before the upgrade | It stays drained afterwards |
| The PoP takes part in an anycast pool | Fleet does not move BGP routes. Withdraw the route at your network for the restart |
| The restart or the gate fails | The host returns to its previous bundle and then to DNS. A host that cannot be restored stays out of DNS, and Fleet does not restart a PoP that would leave the pool empty |
| DNS does not publish the PoP again in 15 minutes | The host keeps the new release, and the run stops at `undrain`. Run the upgrade again to repeat only that step |

To restart PoPs faster while DNS still publishes them, add `--no-drain` to one upgrade, or set it for all of them with
`cdnfoundry-fleet configure-rollout --no-drain`. `apply-config` and `rollback` do not drain: a rollback must remove a bad
release quickly. An update of the upload scanner alone does not drain either, because the PoP keeps answering.

`cdnfoundry-fleet apply-config` does the same for a changed configuration at the same release, and can
[run it in waves](fleet-waves.md#deploy-a-configuration-change-in-waves).
`cdnfoundry-fleet rollback [--node N]` returns nodes to the previous bundle. Without `--node` it rolls back the
whole fleet. A rollback restarts the previous bundle and then runs the same health gate on it; a node that restarts but
fails the gate is reported as failed, not rolled back. A rollback never reverses a database migration. If a release holds an irreversible migration, you
cannot roll it back. Restore from backup instead.

For a fleet of many hosts, `cdnfoundry-fleet upgrade --waves` changes the hosts in waves, with bounded parallelism and an
automatic halt on a failure or a limit. See [Roll a release out in waves](fleet-waves.md).

Major versions of PostgreSQL, ClickHouse, and Valkey are not part of an ordinary upgrade; follow the guided upgrade
procedures for them.

## Checks and security status

`cdnfoundry-fleet doctor` connects to every node. On the **Overview** page of the local web, the button **Run check of the whole stack** does the same. The check reports:

- the host is reachable;
- the containers are healthy;
- the node certificate is valid for at least 30 more days;
- the running release equals the manifest;
- from the control node, every component and queue that the Laravel health page shows. These are PostgreSQL, the
  queue backend, workers, the scheduler, ClickHouse, Vector, HA and replication, edges and their sync, listeners,
  cells, pools, DNS deployments, TLS, purges, MMDB, usage, and backups.

On the monitoring host, the check also confirms that Prometheus reports the `Watchdog` alert. Add `--json` for
machine-readable output.

## Parallel preparation

`deploy`, `bootstrap`, and `upgrade` prepare every host at once: SSH pinning, prerequisites, and image pulls run on all
hosts side by side (up to 6 hosts, and up to 4 images at a time on each host), before the first host is uploaded to,
validated, or restarted. Each host still runs its own steps in order, and each pulled image is checked against its
pinned digest. Nothing in this phase changes what a host serves, so a failed pull needs no rollback; one failure stops
new steps, lets the running ones finish, and keeps the journal so the same command resumes. Uploads, validation,
activation, and the health gate stay one host at a time, in start order. `deploy` runs this phase for every pending host
before it installs the first one. Output of long host commands (activation, which runs `start.sh`) is streamed to the
log line by line, and a step with no output for 30 seconds is reported with its running time.

A rerun follows the same order. While any host still lacks its images, even one, no other host changes. A host that
passed its health gate and was not rolled back stays finished, so a rerun after a later failure does not upgrade it
again. If the plan (target release and steps) or any file of a rendered bundle changed since the failed run, every step runs again.

`cdnfoundry-fleet management-networks [--networks "CIDR ..."]` shows or sets the networks allowed to reach the administrator panel, the
administrator API, Horizon, and Grafana. Every other client gets a bare `403` there; the customer panel, the customer API, and the status page stay open. The fleet's own node addresses are added to
the list automatically, `0.0.0.0/0` and `::/0` are refused, and `--networks ""` removes the restriction. A change reaches
the hosts with the next `apply-config`.

Every node bundle also holds `firewall.sh`. `start.sh` runs it before any container starts. It puts a default-deny rule in
front of the exporter, DNSdist statistics, gateway metrics, and PowerDNS transfer ports and admits only the fleet's node
addresses; on a systemd host it installs `cdnfoundry-firewall.service` so the rules survive a reboot.

## Inventory, live watch, and progress

`cdnfoundry-fleet inventory` prints the hardware and system of every host as last read (processor, memory, disk,
kernel, Docker, platform) with the findings that need attention. `--refresh` reads the hosts over SSH first and records
the result in the vault; `--node` limits it to some hosts and `--json` prints it for scripts. The read is one
read-only command per host.

`cdnfoundry-fleet watch` is a live table of every host: state, load per core, memory, disk, and containers, read
every `--interval` seconds (at least 5). `--once` prints one reading and exits non-zero when a host is unreachable;
`--json` prints one JSON line per reading.

Long commands (`deploy`, `bootstrap`, `upgrade`, `apply-config`, `rollback`, `inventory --refresh`) show a progress bar
and the current step on a terminal, and one plain line per step when the output is piped or in CI. The first Ctrl+C
asks Fleet to stop before the next step, so no command is cut half way on a host and the same command resumes from the
journal; a second Ctrl+C interrupts at once.

`cdnfoundry-fleet security` lists the known vulnerabilities in the running release. Each finding has exactly one
status:

- fixed in an available release (pass a newer manifest with `--available-manifest`);
- classified until a date in `supply-chain/trivy-classifications.yaml`;
- no fix upstream yet;
- fixed upstream, but no release carries the fix yet.

Fleet flags an expired classification.

## Packet filter {#packet-filter}

The packet filter is a small XDP program that drops unwanted packets on a public interface of an edge or DNS host before the kernel does any work for them. It is off on every host until you turn it on, host by host. It does not add capacity to the network link: see [its limits](security-limitations.md#packet-filter).

What it drops:

- **Malformed packets:** IP, TCP or UDP headers that are truncated or claim more than the packet holds, a TCP packet with no flag or with `SYN` together with `FIN` or `RST`, destination port 0, and a multicast or broadcast source.
- **New TCP connections above a rate:** by default 1,000 `SYN` packets per second from one IPv4 address or one IPv6 `/64`.
- **UDP above a rate:** by default 10,000 packets per second from one IPv4 address or one IPv6 `/64`. This includes DNS queries and the DNS answers the host itself receives.

A source may briefly send two seconds of its rate at once. Each rate table holds the 65,536 most recent sources.

It never filters the addresses of the fleet's own hosts or the [management networks](../security/hardening.md), and it never limits established TCP connections or ICMP. Everything it passes reaches the kernel, DNSdist and the edge gateway unchanged. It attaches only to the interfaces of the host's default routes, never to loopback or a container bridge.

**You need** an installed edge or DNS host with Linux 5.9 or later, and a release that includes the filter. The program and its loader are part of the edge gateway image, which the signed release manifest pins.

1. Put every network you administer hosts from in the management networks (`cdnfoundry-fleet management-networks`), and run `apply-config` if anything is waiting to be deployed.
2. Turn it on for one host:

   ```sh
   cdnfoundry-fleet packet-filter enable pop-1
   ```

   Change a rate with `--syn-per-second` or `--udp-per-second` (10 to 10,000,000), and name interfaces with `--interface` when the default routes are not the public ones. Run the same command again to change a running filter, or to attach one that detached itself. The loader restarts, so the host is unfiltered for a few seconds.
3. Read the result. `"attached": true` means the program runs. `checks` lists the public services that answered before and still answer now.

`enable` first asks the host's public addresses for a DNS answer or a TCP connection on ports 80 and 443, deploys the filter, asks again, and keeps it only if nothing that answered before has stopped. It fails if the kernel or the driver refuses the program, if a check fails, or if the deployment fails. A first attach that fails is removed. A failed change puts the previous settings back and checks them the same way; if that also fails, the message says so and gives the `disable` command.

Every attach and every change starts unconfirmed. A filter that Fleet does not confirm detaches by itself after three minutes, so a lost connection cannot leave it in place.

The program runs in the network driver where the driver supports XDP. Attaching it there can reset the link for a moment with some drivers, so enable one host at a time. Otherwise it runs in the kernel's generic mode, which protects less and costs more CPU; `enable` and the status say so.

See what it does on every host that has it, or on one host:

```sh
cdnfoundry-fleet packet-filter status
cdnfoundry-fleet packet-filter status pop-1
```

The counters are `cdnf_packet_filter_packets_total` (labels `family`, `result`, `reason`), `cdnf_packet_filter_attached` and `cdnf_packet_filter_generic_mode`. They reach Prometheus with the host's node metrics when monitoring is on. The [`PacketFilterNotAttached`](runbooks.md#packet-filter-not-attached) alert fires when a host that should have the filter does not.

Detach it at once:

```sh
cdnfoundry-fleet packet-filter disable pop-1
```

The filter also goes away whenever its loader stops, for any reason: the kernel removes the program with the process that attached it. After a reboot Docker starts the loader again, and a confirmed filter attaches without a new confirmation. Disable the filter before you return a host to a release that does not include it.

## Origin probe policy reconciliation

`cdnfoundry-fleet reconcile-origin-probe` asks the active control plane whether
the edges need the origin check worker, and compares the answer with each
installed edge's recorded worker profile. The control plane needs it while
scheduled origin monitoring, manual origin tests or
[Internet Intelligence](../guides/internet-intelligence.md) is on. Fleet starts
the worker and waits for its health check when it is needed and the Fleet
setting allows it. It stops the running worker when it is not needed or Fleet
does not allow it. Repeating the command after
the recorded profile matches has no host side effects.

A new fleet allows the worker from the start. A fleet made before 2.12.0 keeps its stored setting, off unless you
changed it; allow it with `configure-origin-probe --mode enabled`.

Every deploy asks the same question. When the control plane does not answer for a minute, the deploy goes on and
leaves the workers as they are, so you can always repair a broken control node. `reconcile-origin-probe` refuses
instead.

Schedule the command on the Fleet operator host, for example once a minute with
a systemd timer. Use the existing Fleet user's vault, pinned SSH access and a
passphrase file supplied through `CDNF_FLEET_PASSPHRASE_FILE`. Run from the
checkout that matches the installed release. Observe failures through the
scheduler's service log. An unreadable policy leaves the current bundle in
place. If an edge has other pending configuration changes or has no recorded
service hashes, review and apply its configuration explicitly before relying on
scheduled reconciliation.

## Service-level impact of a configuration change

`apply-config` prints the node plan, then the **service-level impact**: one row per host and service with the
minimum safe action for what changed. The ladder, narrowest first, is none, firewall, atomic file update, live
reload, targeted restart, targeted recreation, worker reconciliation, and
node-wide activation.

| Changed input | Action named in the plan |
| --- | --- |
| `firewall.sh` (an address list) | `firewall`: the rules are rebuilt and swapped; no container is touched |
| Gateway `Caddyfile`, and the address lists under `generated/allowlists/` (management networks, edge, control and log sources) | `caddy` and `telemetry-gateway`: validate, reload on `SIGUSR1`, read the result back from the gateway log |
| Prometheus targets, rules, scrape settings | `prometheus`: validate with `promtool`, reload, read `prometheus_config_last_reload_successful` |
| Grafana dashboards and provisioning | `grafana`: file update, read by its provisioning watcher |
| Grafana library panels and access settings | `grafana-bootstrap`: restart the continuous reconciler and check its health |
| Alertmanager configuration | `alertmanager`: validate with `amtool`, reload, read `alertmanager_config_last_reload_successful` |
| Vector pipeline, log collector pipeline | one targeted restart after `vector validate` |
| Loki, ClickHouse, DNSdist and PowerDNS files, the blackbox exporter | one targeted restart of that service |
| ClickHouse and PowerDNS migrations, Grafana database provisioning | run the one-shot tool with `run --rm --no-deps`, waiting for its exit status |
| Database files | targeted recreation, never as a side effect |
| A service whose Compose configuration hash changed | recreate that service only (`up -d --no-deps`) |
| The origin probe profile changed | reconcile only the optional `origin-probe` worker |
| Documentation, operator scripts, the geo routing record | none |
| Certificates, TLS material, secrets, a file the map does not know, or a host with no recorded baseline | node-wide |

Fleet records what each host last ran after a successful gate: the SHA-256 of every file, of every environment
key, and Compose's own configuration hash of every service. It stores no value, and the plan prints key names only.
The rows are computed by `scripts/cdnfoundry_fleet/impact.py`. A service the host does not run produces no row.

### What `apply-config` runs

Every activation, narrow or full, **updates the files of the node's directory in place**: a file that exists is
rewritten (it keeps its inode), new files are added, files the new bundle does not hold are removed, and the
directory itself is never renamed. A container bind mount follows the inode, so a running container reads the
new file at once; renaming the directory away would leave it reading deleted files. A directory that passed its
health gate is first copied to `/opt/cdnfoundry.previous`, which is what a rollback restores, again in place.

- A host whose change is **only** the firewall rules runs `firewall.sh` (the chains are swapped atomically): no
  `start.sh`, no `docker compose up`, no migration, no container change.
- A host whose change is only documentation or operator scripts updates the files and starts nothing.
- A host whose change is only files and settings that named services read is **activated live**: the firewall step
  if it changed, then the reloads (validate first, then reload, then read the result back), then targeted restarts
  (validated first where the service has a validator), then one `docker compose up -d --no-deps` for the services
  whose configuration hash changed. One-shot migration or database provisioning tools run only when
  their own inputs changed; Fleet waits for their exit status and stops on failure. No unrelated
  container is touched. A migration that has already applied is never undone by file rollback.
- A failed narrow step restores the previous files in place and repeats only the same service action (a reload, a
  restart), then stops; the hosts after it are not touched.

Every other action still activates the changed host as a whole (`start.sh`): a host with no recorded baseline, a
file the map does not know, certificates and secrets, and a change Compose cannot name services for. Before it starts the
services, a full activation (an upgrade, for example) also applies the host's network settings, as bootstrap does.

A full activation then reloads or restarts each running service that has not loaded its current files. The host records what
each service loaded in `<bundle directory>.loaded`, one digest per service, so the check does not depend on what Fleet
rendered last: a service that missed an earlier restart is caught by the next activation. A service with no record is
reloaded or restarted once. A container that `start.sh` just created has already read its files and is only recorded. A
failed activation repeats the same step for the files it put back.

On the first upgrade after this record was introduced, no service has one, so each host reloads or restarts all of these
once: Prometheus and the gateways reload; Vector, the log collector, Loki, Alertmanager, Grafana's bootstrap, the Docker
socket proxy, the blackbox exporter, ClickHouse, DNSdist and PowerDNS restart. Hosts are done one at a time, so keep at
least two DNS nodes. A DNS node stops answering for a few seconds, and analytics is unavailable while ClickHouse restarts.

The address lists are files and not container environment values. An environment value is fixed when a container is
created, so changing it means recreating the container; a file in `generated/allowlists/` is read again when the
gateway reloads, and the control plane reads its management list on every request. A list the gateway cannot parse is
refused by `caddy validate` before the reload, and a failed reload leaves the running configuration serving. The
gateway runs with its admin endpoint off, so it reloads on `SIGUSR1`.

Known limits: a service that reads one file at start and has no reload takes a short restart (Vector, Loki, DNSdist,
PowerDNS, ClickHouse); the file is rewritten in place and not atomically, so a service that polls a file may read a
partly written one (the services above read only after their reload or restart, and Grafana's watcher retries on the
next poll). Validation of a restart-class file runs against the file already in place, so a refused restart is followed
by the in-place restore.

## Backup and restore

`cdnfoundry-fleet backup-now` runs a control backup on the active control node and waits for it to finish.

`cdnfoundry-fleet restore --node N --snapshot ID` shows what it will replace. You must type the phrase
`RESTORE <snapshot>` to continue (pass it with `--confirm`). By default it restores into an empty control node. It
runs `cdnf:backups:restore --snapshot`, which refuses a database that already holds users. To overwrite a live
control node, pass `--overwrite-live` and the preflight `--operation` UUID. See
[Backup and recovery](backup-and-recovery.md).

## Local fleet web

```sh
cdnfoundry-fleet web
```

The command serves the pages on `127.0.0.1:8765` (change the port with `--port`) and asks for the vault
passphrase. It refuses every other bind address. It rejects requests whose `Host` header is not loopback. It
protects forms with a per-process token. The pages use no JavaScript and one stylesheet, which shares its design
tokens with the Filament panels.

| Page | What it does |
| --- | --- |
| Overview | KPIs, the topology with a health color per node, **Needs attention**, and **Run check of the whole stack** |
| Nodes | the fleet public key, the node list, adding a node, and its plan with a live install |
| Security | vulnerabilities in the running release |
| Upgrade | trust a release key, show the diff and plan for a signed manifest, apply with live progress |
| Config | compare and deploy changed bundles |
| Rollback | return the fleet to the previous release, typed confirmation |
| Backups | backup now, vault backup, restore with a typed confirmation |
| HA | standby state and the add, switchover, demote, promote, rejoin, and remove actions |
| Secrets | rotate a fleet secret and deploy it |
| History | every action with its operator and result |

Fleet runs long actions as one job at a time. The job page refreshes itself.

## First-run wizard

This wizard is part of the admin panel, not of Fleet. It is listed here because you meet it right after the first
install.

The admin panel has a **First-run setup** page. It walks through the CDN settings, one step per group. Every
setting shows its default, and each step has a reset. **Keep all defaults** changes nothing.

The page appears only on a fresh install, while the administrator is the only user and nothing has been created or
changed. Creating a user, domain, or edge hides it for good. So does changing any setting, finishing, or skipping.
Every setting stays editable under **Platform settings**.

## Qualification

The Fleet suite (`make fleet-test`) runs the engine over a real SSH connection to a local `sshd` with stub bundles.
It covers a rolling upgrade, resume after a dropped connection, a broken canary that rolls back while the other
nodes stay untouched, a config that the node rejects, and a full rollback. Vault backup and restore run against
real restic. The browser suite for the local web is `tests/browser/run-fleet.sh`. The script
`tests/e2e/fleet_quickstart.py` runs the whole path on disposable hosts, through either the CLI or the web.
