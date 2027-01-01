---
title: Fleet web guide
description: Install, check, upgrade, back up, and roll back your hosts from the local Fleet web page, one page at a time.
---

# Fleet web guide

Fleet web is a web page that runs on your own workstation. It does the same jobs
as the Fleet command line: install hosts, check them, upgrade, back up, and roll
back. It never changes domains, DNS records, or users. Those stay in the
[admin and domain panels](../handbook/index.md).

For example, you want to upgrade five servers. You open the page, read the plan, and start it, without signing in to each server. If you prefer a terminal, the [command line](fleet-engine.md) does the same jobs.

**You need:** a browser on the same workstation, and the Fleet vault passphrase.
With no vault yet, the page creates one.

## Open it

```sh
python3 scripts/fleet-web.py      # Windows: py scripts\fleet-web.py
```

This works the same on Windows, macOS, and Linux. The first run creates a private
Python environment under your user directory, installs PyYAML, cryptography, and certifi, and
opens your browser. Any other arguments go to `cdnfoundry-fleet web`, for example
`--port 9000`. Do not run `web.py` directly; it is part of a package.

**Requirements:** Python 3.10 to 3.13 (3.12 or 3.13 recommended), OpenSSH, and this
repository checkout. Fleet needs the checkout for the Compose files and release checks, so
run it from a clone. Docker is not needed on your workstation; it runs on the hosts Fleet
manages. If your default `python3` is newer than 3.13, the script restarts itself with
`python3.13`, `3.12`, `3.11`, or `3.10` when one is on your `PATH`. Otherwise install one
(macOS: `brew install python@3.13`; Windows: `py -3.13 scripts\fleet-web.py`).

**If setup fails with "No matching distribution found":** your Python is too new for the
prebuilt libraries. Delete the Fleet environment folder (`~/.config/cdnfoundry-fleet/venv`
on macOS and Linux, `%APPDATA%\cdnfoundry-fleet\venv` on Windows) and run the script again
with `python3.13`.

If you run `scripts/cdnfoundry-fleet` with no arguments in a terminal, it asks whether to
open Fleet web (recommended) or run the setup wizard in the terminal.

With no vault yet, the page shows **Set up your fleet**: choose the vault passphrase, enter
the operator domain, platform domain, release, the control host, and one line per other
host (`name role ipv4 [region]`). Select **Create fleet** and Fleet creates the vault, plans
the hosts, renders their bundles, and opens the **Nodes** page. With an existing vault, the
page asks for the passphrase. Fleet serves it at `http://127.0.0.1:8765`; use `--port` to
pick another port.

**Expected result:** your browser shows the **Overview** page with a menu on the left.

A field whose meaning is not obvious has a **?** beside its label. Point at it, or move into the field, to read its help.
Press Escape to close the help.

Fleet web listens on `127.0.0.1` only. It refuses any other address and any
request that does not come from your own machine. To use it on a remote
workstation, open an SSH tunnel to that port. Do not publish it.

Only one action runs at a time. If you start a second one, the page says
"Another action is running; wait for it to finish". Fleet web, the command line,
and the automatic security patch timer share one lock. While a command or the
timer runs, the page says "Another Fleet action is running (the Fleet lock is
held); try again when it has finished".

## The pages

The menu has four groups: **Set up**, **Nodes**, **Operate**, and **Security**. The icon button next to the
**CDNFoundry Fleet** name sets the theme. Each click moves from **System** (a monitor) to **Light** (a sun) to **Dark** (a moon),
and hovering shows the current choice. **System** follows your operating system, and the choice you make stays in this browser. On a phone the **Menu** button at the top opens the pages, and every page fits the width: a table shows one card per row.

| Group | Pages |
| --- | --- |
| **Set up** | Overview, Deploy, DNS names, Certificates |
| **Nodes** | Nodes, Inventory, Topology |
| **Operate** | Upgrade, Rollout, Config, Backups, HA, Rollback, History |
| **Security** | Security, Secrets |

Every action that changes a host follows the same three marks, shown above its page: **Plan**, **Confirm**, **Progress**.
The page that lists what will happen is **Confirm**, and the page that follows the steps is **Progress**.

| Page | Use it to |
| --- | --- |
| [Overview](#overview) | See the fleet at a glance and run a health check |
| [Deploy](#deploy) | Follow the road: connect hosts, set the release, review, and confirm |
| [DNS names](#dns-names) | See which names must point to which host, and check them with 1.1.1.1 |
| [Certificates](#certificates) | Use your own certificates, or a local one, for the control, Grafana, and telemetry names |
| [Nodes](#nodes) | List hosts with their live state and hardware, add one, and install it |
| [Inventory](#inventory) | See the processor, memory, disks, kernel, Docker, and containers of every host, and what needs attention |
| [Fleet map](#fleet-map) | See every host by region and role, and which relations are current |
| [Topology](#topology) | See which placement rules the design breaks, the change that fixes each, and the next node to add |
| [Upgrade](#upgrade) | Trust a release key, review a plan, and upgrade |
| [Rollout](#rollout) | Choose one host at a time or waves, and set the limits that halt a rollout |
| [Security](#security) | Check for a security patch of the running release, install it, turn on automatic installs, and see known vulnerabilities |
| [Config](#config) | Set monitoring, central logs, and backups, and deploy changed configuration |
| [Rollback](#rollback) | Return to the previous release |
| [Backups](#backups) | Back up now, back up the vault, and restore |
| [HA](#ha) | Manage the standby control node |
| [Secrets](#secrets) | Rotate a fleet secret |
| [History](#history) | See every action, who ran it, and the result |

## Deploy

Deploy is the road from an empty plan to installed hosts, in two steps. Nothing is
installed until you confirm in step 2. Every page also has a **What is this page?** box.

Deploy lists its steps as **Step 1 of 2, a: Connect your hosts**, **b: DNS names and certificates**, **d: Release**, and
**Step 2: Review and confirm**. A step that is done collapses to its title and its result. The first step still to do is
marked **Next**; open any collapsed step to see it again.

**Step 1: prepare.**

1. **Connect your hosts.** Fleet logs in with one SSH key, never a password. The page shows
   the key and the exact command to run on each host. If your SSH port is not 22, or your
   user is not root, set them in the setup form (`pop-1 dns-edge 203.0.113.10 EU port=2222
   user=ubuntu`), on **Save this login for hosts without one**, or on the host's page. A
   non-root user needs passwordless sudo.
2. Press **Test connections**. Each host shows **Connected**, or the reason it failed and
   what to do: key not accepted, nothing listening on the port, no answer in time, or a
   changed host key.
3. **DNS names and certificates.** Create the names on the [DNS names](#dns-names) page.
   Fleet checks them with 1.1.1.1. Or put your own certificates on the
   [Certificates](#certificates) page.
4. **Release.** Choose **Use release vX**. Fleet installs the release you chose at setup.
   It checks the tag signer and the CI-signed release manifest (see
   [How Fleet verifies a release](security-patches.md#fleet-verification)), takes the image
   digests from that manifest, builds the release description, and signs it with its own key,
   so you paste nothing. If you sign releases yourself, open
   **I sign releases myself** and use your key and manifest instead.
5. For each edge, enter its country and continent codes. They place it in Geo-DNS.

**Step 2: review and confirm.** Press **Review**. If a management name does not yet point to its host in 1.1.1.1 and you gave no certificate, the review says so: Let's Encrypt cannot issue for it, so Fleet generates a **local certificate** for that name when you deploy (the page opens over HTTPS, and your browser warns until you trust the local CA). Fleet lists, host by host and in start
order, what it will do. Type `DEPLOY` and press **Deploy to servers**. Fleet installs the
hosts one after another and stops at the first failure. Before any host is changed, Fleet
connects to **every host at the same time**, installs prerequisites, and pulls the images
(up to 6 hosts at once and 4 images at once per host), so the install no longer waits for one
server to finish downloading before the next starts. The log says which image each host is
pulling and how far along it is. A failed pull changes no host. Fleet opens the action page,
where you [watch every step](#watch-an-action).

**You can leave and come back.** An installation runs in Fleet web, not in your browser tab.
While it runs, every page shows a **Running** bar with a link to the live view, and **Deploy**
shows the installation in progress. If it stops (a host failed, you pressed **Stop after this
step**, or Fleet web was closed), **Deploy** shows **Continue the installation**. Continue
skips every step that is already done and picks up at the first one that is not.

**Expected result:** every host shows **Installed**, and the roadmap on **Overview**
moves on to the health check.

Fleet has installed the hosts, registered the DNS primary, seeded the platform DNS
identity, and enrolled the edges. Do not repeat those steps by hand. It has not
created an administrator, published your management DNS or registrar records, or
proved that traffic works. Create the first administrator on the control host
(`docker compose --env-file .env.prod exec core php artisan cdnf:admin:create` in
`/opt/cdnfoundry`), then follow
[Verify and hand over](../deployment/verify-and-handoff.md).

**If it fails:** the action page shows the failed host and step. Fix the cause and
choose **Continue the installation**.

## Watch an action

Every long action (install, upgrade, config, check, rollback, backup, secret rotation, and
reading hardware) opens one action page.

<Screenshot name="fleet-rolling-upgrade" alt="A rolling upgrade on its action page: the steps of each host from prepull to undrain, ticked with their times, one step running, the progress bar, and the action log." />

- **Tasks.** Every step is listed up front, grouped by host, and ticked as it finishes:
  waiting, running, done, failed, or already done in an earlier run, with the time each
  step took.
- **Progress.** A bar and a count ("7 of 18 steps") follow the tasks. A failed step stays
  marked, and the page says where the action stopped and why.
- **Host output.** While a host starts its services (the **activate** step), every line the
  host prints appears in the log as it happens: database migrations, containers starting,
  health waits. When a step is quiet for 30 seconds, the log says so and how long it has run, so
  a slow start never looks like a hang. A first start pulls up to 19 images and waits up to 5
  minutes for health checks, so several minutes is normal.
- **Log.** The log follows the end while the action runs. Untick **Follow the end** to read
  it, type in **Filter the log** to find a line, and use **Download log** to keep it.
- **Stop.** **Stop after this step** lets the step in progress finish and stops before the
  next one. Nothing is cut half way on a host, and running the action again resumes. It is
  shown only for actions that have steps.
- The tab title shows the progress, so you can follow it from another tab. The page works
  without JavaScript as a page that refreshes itself.

Fleet keeps the latest 20 actions on this page. Every finished action, with its steps and
log tail, stays in [History](#history).

## Overview

<Screenshot name="fleet-overview" alt="The Fleet web Overview page with four counters, the fleet map, a Needs attention box, and a Run check button." />

The page shows four counters: the number of nodes, the release, how many nodes
were healthy at the last check, and the backup mode. Below them is the [fleet map](#fleet-map).
When every step of the road to a running CDN is done, the road collapses to one line.

**Run a check:**

1. Choose **Run check of the whole stack**.
2. Wait for the action page to finish.
3. Return to **Overview**.

**Expected result:** every dot on the map turns green, and **Needs attention**
says "Every check passed." A failed check appears there as a line such as
`pop-singapore-a: <check name>`.

**If it fails:** fix the first line in **Needs attention**, then run the check again.
Before the first check, the box says nothing has been checked in this session.

## DNS names

Fleet lists every name you must create, and the address each must point to. Create them
before the first install: the control node requests its certificates when it starts, and
that fails if the names do not point to it yet.

| Name | Points to | Create it at |
| --- | --- | --- |
| `control.<operator domain>` | the control node | the DNS provider of the operator domain |
| `edge-control.<operator domain>` | the control node | the DNS provider of the operator domain |
| `grafana.<operator domain>` | the monitoring host (the control node when monitoring is on the same host) | the DNS provider of the operator domain |
| `telemetry.<operator domain>` | the monitoring host | the DNS provider of the operator domain |
| `ns1.<platform domain>`, `ns2.<platform domain>` | your DNS hosts | the registrar of the platform domain, as nameserver glue |

Use an `A` record for an IPv4 address and an `AAAA` record for IPv6. Press **Check DNS now**
and Fleet asks the public resolver **1.1.1.1** (the way Let's Encrypt will see your names) and says whether each name points to the right host. It needs UDP port 53 to 1.1.1.1 from your computer.
A new record can take a few minutes to appear. With monitoring disabled, Grafana and
telemetry are not listed.

## Certificates

Caddy on the control node serves the control panel, Grafana, and telemetry names over HTTPS.
By default it asks Let's Encrypt, using the **admin email** you gave in setup. That works
only when 1.1.1.1 sees the names pointing at the host and ports 80 and 443 reach it. If it
cannot, the control panel does not open. You have three ways around that:

| Option | When to use it |
| --- | --- |
| **Automatic** (default) | The names are correct in DNS and the ports are open. |
| **Your own certificate** | You have a certificate (a SAN or wildcard certificate can cover several names). Paste the chain, your certificate first, and the private key without a password. Fleet checks that the key matches, every chosen name is covered, and it has not expired, then keeps the key in the encrypted vault. |
| **Local certificate** | You have nothing yet. Fleet makes its own certificate authority and signs a certificate for the names. Deploy does this by itself for names that are not ready. Download the local CA from the page and trust it in your browser, or replace the certificate later. |

**Use automatic** switches a name back. If hosts are already installed, deploy a change with
**Config**. A control standby serves the same control certificate as the active node.

## Nodes

<Screenshot name="fleet-nodes" alt="The Nodes page with a table of hosts, the Fleet SSH public key, and the Add a node form." />

The table lists each node's name, role, host, IPv4 address, release, and state.
The state is "Not checked" until you run a check.

### Recover after a reboot

After updating the checkout, restart Fleet web. Choose **Recover all enabled hosts** on Nodes,
or open a host and choose **Recover this host**.
The action restores its saved runtime keys, enables Docker at boot, starts stopped containers from
the installed release, and checks their health. Progress and failures appear in the action log.
It uses the same engine as `cdnfoundry-fleet recover` and does not deploy another release.

Your existing vault must contain the edge's original listener and recovery keys. Missing material
stops recovery before any hosts change; restore the vault backup rather than generating another key.
See [boot recovery requirements](fleet-engine.md#recover-after-a-host-reboot), including the systemd
encrypted credential requirement for edge hosts.

### Add and install a node

<div class="steps">

1. Copy the **Fleet SSH public key** shown on the page.
2. On the new host, add that line to `/root/.ssh/authorized_keys`. Do this
   **before** the next step. Fleet signs in with the key only.
3. Under **Add a node**, enter the name (lowercase letters, digits, and
   dashes), the role, the region, the location, the optional provider, the
   public IPv4 address, the SSH port, and the SSH user. An `application` node
   also needs its **Private address**, and it is always held out of service
   until added. A `database` node also needs its **Private address** and its
   **Database member**; its page does not install it, because
   [`database enable`](database-failover.md) does. The
   [Topology](#topology) page compares the region, location, and provider, so
   fill them in. Without a region the node is in `global`, and without a
   location it takes the region.
4. Choose **Add node and show plan**.
5. Read the plan on the node page. It lists every step Fleet will do.
6. For an edge node, enter the two-letter country and continent codes. They place
   the PoP in Geo-DNS.
7. Choose **Install and start this node**.

</div>

**Expected result:** an action page shows each step as it runs, then "Finished".

**If it fails:** the action page names the step that failed. Fleet stops at the failing step. Fix the cause and run the install
again.

### Change a node without interrupting traffic

**Where:** **Nodes**, then a node's name, under **Change without interrupting traffic**. The section is not shown for a
control node: the **HA** page changes those.

<Screenshot name="fleet-node-add" alt="The plan of adding a DNS node that is in the plan and not installed yet, with the Add this node button" />

<Screenshot name="fleet-node-change" alt="The plans of removing an installed edge node and of changing its role, each with its confirmation field" />

Each change shows its plan as numbered steps. When Fleet would refuse the change, the plan is replaced by
"Not possible now:" and the reason, and the button is not shown.

| Shown | When |
| --- | --- |
| **Add to the fleet** and **Add this node** | The node is in the plan and not installed yet, or it is an `application` node still held out of the gateway. Edge roles also ask for the country and continent codes |
| **Remove from the fleet** and **Remove this node** | The node is installed. Edge roles have a **Minimum drain (seconds)** field |
| **Change the role to** a role | The node is installed with `edge`, `dns`, or `dns-edge`, one entry for each role it can change to |
| **Roll back the last change** | The last node change is running or failed |

<div class="steps">

1. Open the node and read the plan of the change.
2. For an add, enter the codes and choose **Add this node**. For a remove or a role change, type the confirmation the
   form asks for (for example `REMOVE edge-tokyo`) and choose the button.
3. Watch the action page. Waits for readiness and for DNS are the longest steps.

</div>

**Expected result:** the action page shows "Finished". After an add or a role change, the node page shows the remove
and role entries. After a remove, the node is gone from **Nodes**.

**If it fails:** Fleet rolls back and the action page names the step and the cause. If the page shows **Roll back the
last change**, type `ROLLBACK` and choose it. The procedures and the order of each change are in
[Add, remove, or re-role a node](node-changes.md).

To add a hub, tick **Hold out of service until added** in the **Add a node** form. Fleet keeps it out of the edges' hub
lists until **Add this node** finishes.

On the page of a control, application, or database node, **Private network** has the **Private address** field. **Save private
address** records it in the plan. Deploy the changes to apply it. See [Application nodes](application-nodes.md) and [Database failover](database-failover.md).

On the page of a control or application node, **Application server** chooses **PHP-FPM (default)** or **Octane (Swoole)**. **Save
application server** records it in the plan, and **Deploy changed configs** applies it. See [Octane mode](octane.md).

## Upgrade

Fleet upgrades to the release your checkout is on. Check out the newer release first
(`git fetch --tags && git checkout vX.Y.Z`); Fleet then does the rest.

<div class="steps">

1. Open **Upgrade**. It shows the running release and the release of your checkout.
2. Choose **Show the plan for vX**. On a new fleet, choose **Use release vX for the
   first install** instead. Fleet looks up the published images and signs the release
   itself. If you sign releases yourself, open **I sign releases myself** and paste your
   key and manifest. If the plan takes time to appear, [check the verifier download](../troubleshooting/by-symptom.md#fleet-waits-at-show-the-plan).
3. Read the page. It shows the release, its profile, whether it holds an
   irreversible migration, each image or config that changes, and the ordered
   plan. Services that do not change are listed as "Unchanged, not restarted".
4. Choose **Upgrade the fleet**.

</div>

**Expected result:** the **Rolling upgrade** action page walks the nodes in order
(DNS hosts, then PoPs, then control, then monitoring), one at a time, and ends
"Finished". Run a check on **Overview** afterwards.

**If it fails:** Fleet stops on the failing node, and that node returns to its
previous bundle. The page says "The plan has expired; show it again" if you wait too long between
steps 3 and 4. Show the plan again.

When the rollout mode is **In waves**, or **Roll out in waves** is checked on the plan page, the plan also shows a
**Waves** table and the action is named **Rollout in waves**. A halted rollout shows under **Rollout in waves** at the top of
**Upgrade**, with the reason, **Resume the rollout**, and **Return the changed hosts** (type `ROLLBACK` to confirm). That
section appears only while a rollout is held. The mode and the limits are set on [Rollout](#rollout).

For the same steps in the command line, see [Upgrade](../deployment/upgrade.md).

## Rollout

**Where:** **Operate → Rollout**.

It shows one form: **Rollout mode** (**One host at a time**, the default, or **In waves**), **Take a PoP out of DNS before its restart** (**Yes**, the default, or **No**; see [PoPs leave DNS](fleet-engine.md#pops-leave-dns)), and the six limits of a rollout in
waves. Point at the **?** beside a field, or move into the field, to see its allowed range. The limits are described in [Roll a release out in waves](fleet-waves.md).

<div class="steps">

1. Choose **Rollout mode**, and change the limits you need.
2. Choose **Save rollout settings**.

</div>

**Expected result:** the page opens again with "Rollout settings saved" and the new values. The next upgrade uses the mode,
unless you check or clear **Roll out in waves** on the plan page.

**If it fails:** a value outside its range is refused with the name of the field, and nothing is saved.

## Security

**Where:** **Operate → Security**. The old `/patches` address opens this page.

<Screenshot name="fleet-security" alt="The Security page with a verified security patch, its fixes table, the five passed checks, the Show the plan button, the Automatic security patches form, and Known vulnerabilities." />

The page has three sections, top to bottom: **Security patch** (the patch of the
running release and the checks Fleet made on it), **Automatic security patches**
(the schedule for unattended installs), and **Known vulnerabilities**. Only the
latest release gets patches; see [Automated security patches](security-patches.md).

### Security patches {#security-patches}

<div class="steps">

1. Open **Security** and choose **Check for a security patch**. Fleet
   reads the release tags and verifies any patch of the running release: the tag
   signer, the CI signature of the release, and that the patch changes only
   dependencies, image digests, and release notes. The check changes nothing.
2. Read the result. A verified patch shows its fixes (advisory, package or image,
   the shipped and fixed version, and severity) and the checks, each marked as
   passed: **Signed by the project**, **Built by CDNFoundry CI**,
   **Only dependencies and image digests change**, **No database change**, and
   **No configuration change**.
3. Choose **Show the plan for vX.Y.Z**. The plan lists the images that change and
   the hosts in order.
4. Choose **Install vX.Y.Z**. Fleet refuses when your checkout has local changes
   or a host is not online. It checks out the patch tag, signs the release, and
   upgrades one host at a time. The first host is the canary.

</div>

**Expected result:** the action page ends "Installed vX.Y.Z", and **Recent runs**
shows the run as *Installed*. The Admin panel shows it under
**Security and access → Security updates → Security patches**.

**If it fails:** a host that fails its health gate is rolled back, Fleet checks
out the previous release again, and the run shows *Rolled back*. Fix the host and
install again.

**Needs attention** appears only when something is wrong:

| Message | What to do |
| --- | --- |
| The daily patch check has not run since a date, or the status feed cannot be read | Nothing in Fleet. The project's patch automation is late or its feed is unreachable; the next run catches up. Fleet still checks every patch itself. |
| Security patches for this release are blocked | The project must publish a newer release that carries the fixes. |
| vX.Y.Z is out | A newer normal release exists. Upgrade on [Upgrade](#upgrade); the running series gets no more patches. |
| Fleet refused vX.Y.Z | The patch failed a check. Do not install it; report it to the project. |
| Automatic security patches are paused | An automatic install failed. Fix the fleet, then choose **Resume**. |

### Automatic security patches

Off by default. When on, a timer runs `patches auto run` once a day at the start
of the maintenance window. It installs only a verified security patch of the
running series, never a normal release, and skips the day when it is outside the
window, another Fleet action holds the lock, or a host is not online. After a
failed install it pauses until you resume it.

<div class="steps">

1. Create a file that holds the vault passphrase and only you can read
   (`chmod 600`).
2. Enter the **Maintenance window** (for example `02:00-04:00`, in this machine's
   local time) and the **Vault passphrase file**.
3. Choose **Turn on automatic security patches**.

</div>

**Expected result:** the section shows **State** *On*, the **Window**, and the
**Timer** *Active*. Where systemd is missing, the message gives a cron line to add
with `crontab -e`. **Turn off** removes the timer.

Automatic installs are unavailable when you pinned your own release key, because
Fleet cannot sign a release by itself then. Install patches with your own signed
manifest on [Upgrade](#upgrade).

### Known vulnerabilities {#known-vulnerabilities}

**Known vulnerabilities** lists the findings in the images of the running release.
Each row has a severity, the finding, the image, and a state.

| State | Meaning |
| --- | --- |
| Fixed | The release already carries the fix |
| Classified | The team recorded why the finding does not apply, with an expiry date |
| No fix | No fix exists yet |
| Fix upstream | A fix exists upstream and the release does not have it yet |
| Expired | A recorded classification ran out and needs a new decision |

The section says the release "has no known vulnerabilities in its scan", or lists
rows. Before the first release is recorded, it says so. A finding with no patch
is fixed by upgrading to a newer release on [Upgrade](#upgrade).

## Network

**Where:** **Nodes**, **Network**. **Who:** whoever runs Fleet web on the workstation.

The forms stand under headings. The page has forms for the [private network](node-connections.md) (show the plan, set it up, check the
links, renew keys, undo, turn off; **Encrypt data between hosts** sets
[encryption](node-connections.md#encrypt-data-between-hosts) for a plan), [host network mode](edge-host-network.md) and HTTP/3 on an edge host, the
[packet filter](fleet-engine.md#packet-filter), one [cache per PoP](peer-cache.md), and the
[regional cache tier](cache-tier.md) (show it, add a host, remove a host). **Post-quantum key exchange** shows and changes the
[key exchange](key-exchange.md) of each direction, for the fleet or one host. Changes that cut open
connections ask you to type a word.

## Databases

**Where:** **Operate**, **Databases**. **Who:** whoever runs Fleet web on the workstation.

The forms stand under six headings: **Automatic failover and pooling**, **Members of the database cluster**,
**A database server you run**, **Return to any minute**, **Restore the whole control database**, and **Put one domain
back**. Under each heading the forms that only show something come first.

The page has forms for [automatic database failover and pooling](database-failover.md) (show the state and
a plan, turn on, turn off, switch over, add, remove or replace a member, undo), for using a
[database server you run](remote-databases.md), and for moving the control database to it. A step that
pauses database writes says so and asks you to type a word. Fleet never starts one by itself.

The same page has forms for [return to any minute](database-recovery.md): show its state and the plan to
turn it on, turn it on or off, take a backup or a restore point, try a restore, show what a restore would
lose, restore and switch, switch to or remove a restored copy, finish or undo a switch that was
[cut off](database-recovery.md#a-switch-that-was-cut-off), publish again, and put one domain back.
Turning it on or off, restoring, switching, finishing, undoing, removing and putting a domain back ask you to type a word.
Store the two repository keys on the **Secrets** page first (`database-recovery-access-key` and
`database-recovery-secret-key`); they are never shown again. **Restore a chosen minute and switch to it**
does not stop to ask after the restore, so use **Show what a restore would lose** first.

## Clusters

**Where:** **Operate**, **Clusters**. **Who:** whoever runs Fleet web on the workstation.

The page has forms for the [object store](object-store.md), the optional [monitoring members](monitoring-cluster.md), and the
[ClickHouse cluster](clickhouse-cluster.md): show the state, show a plan, change, and undo.

**Monitoring: show the plan to move the monitoring host** and **Monitoring: move the monitoring host** do the same as
[`monitoring move`](node-changes.md#move-the-monitoring-host). Read the plan first: history is not copied. The move form
asks you to type `MOVE`. When the job says it is waiting for DNS, change the two records and send the form again. These two
forms have no screenshot yet.

The **Overview** page lists **Next steps** when the nodes a feature needs are in the plan and the feature is
still off, such as database failover once a standby and a witness exist. Each entry links to its form.

## Private network links

While the [private network](node-connections.md) is on, the **Topology** page lists every pair of nodes that talk under **Private network links**, with its path (`private`, `tunnel`, or `entered`), the addresses, the last handshake, and any problem, as the last check found them. Press **Check the links** to read the hosts again. Set the network up and change it on the [Network](#network) page. This section has no screenshot yet.

## Config

Use this when you changed fleet settings and want hosts to match.

Under **Commands**, the page also sets where the change log is stored, how zones reach the DNS nodes, telemetry
through the hubs, and the whole list of management networks, renders or checks the bundles, and applies the origin
check setting.

**Features** sets the same four things as `configure-monitoring`, `configure-logs`, `configure-backups`, and `configure-origin-probe`:

- **Monitoring**: off, on the control node, or on its own host. Its own host needs a host with the monitoring role that can reach the control database over a private network. See [Set up a dedicated monitoring host](../deployment/production-fleet.md#set-up-a-dedicated-monitoring-host).
- **Central logs**: off, or on, with the log host and the endpoint.
- **Backups**: off, the control plane, or every stateful host, with the restic repository, region, and the S3 access key ID and secret access key. The keys are write-only: they go into the Fleet vault, the page never shows them again, and leaving the fields empty keeps the saved keys.
- **Origin health-check worker**: on in a new fleet. It allows one small container beside each edge agent to run scheduled or manual origin checks and the measurements of [Internet Intelligence](../guides/internet-intelligence.md). Fleet reads Platform settings from the installed control node when planning and applying the change. After turning off all three, apply the Fleet configuration to stop existing workers. The worker joins only the egress network and talks to the agent over a local socket.

Saving a feature changes the plan only. Nothing reaches a host until you deploy.

Fleet renders the bundles it would send now, compares each one with the bundle that node last ran
successfully, validates the new files on the node, and swaps them in, one node at a time. When the
[rollout mode](#rollout) is waves, the plan also lists the **Waves**, and the deploy runs
[in waves](fleet-waves.md#deploy-a-configuration-change-in-waves); a halted one is shown at the top of this page, with
**Resume the rollout** and **Return the changed hosts**. A change you
saved earlier, even one saved by another command, is still found here until it is deployed.

Choose **Show the plan** to read the changed hosts and, for each service, the minimum safe action,
the expected availability effect, how it is validated and how it is undone. It changes no host.
Then choose **Deploy the changes**. A host whose change is only the firewall, only documentation and
scripts, or only files and settings that named services read is activated narrowly: the files are
updated in place and only those services are reloaded, restarted or recreated. Every other changed host
is activated as a whole.

**Expected result:** an action page lists the nodes it changed. Nodes with no
change are left alone.

## Rollback

The page shows the running release and the previous one. To roll the whole fleet
back, type `ROLLBACK` in the box and choose **Roll the whole fleet back**.

**If it is blocked:** when the running release holds an irreversible migration,
the page says so and offers no button. Restore from a backup instead, as
described in [Backup and recovery](backup-and-recovery.md).

## Backups

<Screenshot name="fleet-backups" alt="Fleet backup history after a refresh, showing snapshot receipts and restore controls from the disposable test fleet." />

- **Refresh backups** reads the latest 25 backup receipts from the active control node, including backups
  started outside Fleet. The table shows creation time, status, the full snapshot ID, and added bytes.
  A connection failure keeps the previous table visible with an error; it is not reported as an empty history.
- **Back up now** runs a backup of the control node.
- **Back up the Fleet vault to the restic repository** saves your Fleet state.
- **Restore** puts a snapshot onto a control node. Pick the control node, enter the
  snapshot ID, and type `RESTORE` followed by that ID.

A completed backup refreshes the table automatically. After restarting Fleet, use **Refresh backups**
to reload it. The CLI reads the same receipts with `cdnfoundry-fleet backup-list`.

By default, restore only works on an empty control node. To overwrite a live one,
tick **Allow overwriting a live control node** and enter the preflight operation
UUID from the [restore preflight API](backup-and-recovery.md#restore-preflight).

The Overview counter shows "disabled" until you configure backups. See
[Backup and recovery](backup-and-recovery.md).

## HA

With one control node, the page is a road in three steps. Deploy the control node first.

1. **Point the addresses.** Enter the standby's name, public IPv4, SSH user, and SSH port. The user can be root or any user with passwordless sudo. Fleet
   shows the records to set and checks them with 1.1.1.1: `control.<operator domain>`
   and `edge-control.<operator domain>` stay at the **active** node with a TTL of 60
   seconds (so moving them after a failure is quick), and `<standby name>.<operator domain>`
   points at the standby.
2. **Prepare the standby host.** A fixed public IPv4, a private network or VPN between
   the two control nodes (your own, or the [private network](node-connections.md) that Fleet sets up), TCP 5432, 5433, and 6379 open between their private addresses only,
   and the Fleet SSH key on the host.
3. **Deploy the standby.** Type `ADD STANDBY`. Fleet installs the prerequisites, copies the
   secrets and the control certificate, sets up replication, and starts the standby. The step
   is blocked until 1.1.1.1 sees the records; you can choose to continue without correct DNS.

With a standby, the page shows the active and standby nodes and one button for
each action: planned switchover, demote the active node, promote the standby,
rejoin the former active node, remove the standby, and refresh the standby's
control certificate. Each one asks you to type its name in capitals.

Under **Commands**, each of these actions also has a form with its options, such as the SSH user, the wait for the
edges, and, for a new standby, its IPv6 address, region, and certificate files.

See [Control-plane high availability](control-plane-high-availability.md) for when
to use each action.

## Secrets

Pick one of the secrets Fleet can rotate on its own: the metrics token, the
telemetry token, the edge proxy secret, or the log authentication token. Type
`ROTATE` and choose **Rotate and deploy**. Fleet creates the new value and
deploys it to the nodes that use it.

Application keys, the backup password, and the database passwords are not in this
list. Under **Commands**, **Store a secret you have** and **Rotate any supported secret** run `set-secret` and
`rotate-secret`. They change the vault only and refuse what the command line refuses; follow the guided
procedure for the secret you change, then deploy.

The **identity authority** commands replace the authority behind edge, hub, and DNS node identities, one step at a time:
**Trust a next identity authority**, **Issue from the next identity authority**, and **Remove the old identity authority**.
**Show the edge identity authority** says which hosts have not followed. Deploy the changes after each step. See
[Replace the identity authority](identity-authority.md).

## Inventory

**Inventory** shows what each host is made of: processor and cores, memory, system disk,
kernel, Docker version, platform (bare metal or the hypervisor), time sync, global IPv6,
network interfaces and speed, and every container with its status. Press **Read hardware of
every host**; Fleet runs one read-only command per host over SSH and records the result in
the vault. It changes nothing on a host.

**Hosts** shows each host's location and provider next to its role, the labels the [Topology](#topology) page compares.

**Regions and PoPs** lists the enabled hosts by region and PoP, one row per PoP. A rollout in waves uses the PoP to keep
hosts of one site from changing together. Record a host's PoP with `--pop` on `add-node` or `update-node`; a host with no
PoP is its own PoP.

**Needs attention** lists what deserves a look: a disk over 85 % (bad over 95 %), memory over
90 %, swap in use, high load per core, a clock that is not synchronized, Docker not running,
a container that is not running or not healthy, an IPv6 address in the plan that the host
does not have, and hosts that run different kernels, Docker versions, or operating systems.
These are hygiene checks, not hardware requirements of CDNFoundry.

A host's own page adds its full hardware card, trend lines, disks, interfaces, containers
with a **Logs** link, **Check this host**, and **Read hardware again**. The log page shows the
last 300 lines of one container and can follow it every 5 seconds. Values after names such
as token, secret, and password are hidden, and only containers the host reported can be read.

## Design

**Where:** **Nodes**, **Design**. **Who:** whoever runs Fleet web on the workstation.

**Design** proposes a topology and keeps it as places that you fill with servers. It installs, moves, and removes nothing. The full walk-through is [Choose and build a topology](choose-and-build-a-topology.md).

<Screenshot name="fleet-design" alt="The Fleet web Design page with a chosen design: its three stages, and its places by city, some filled by servers and some free." />

1. Answer **Goal**, **Regions and cities**, **Must survive the loss of**, and the traffic questions, then press **Compare designs**.
2. Read the designs side by side: servers of each role, what losing a host or a location does, and what is not covered. Press **Choose** under one. Replacing a design asks you to type `REPLACE`.
3. The stages and the **Places** by location appear. Each place says **Free**, **Assigned**, **Installing**, **In service**, or **Skipped**. **Skip** leaves a free place out and **Take back** restores it.
4. Under **Place a new server**, enter the node name, address, and location, then press **Propose a place**. Choose the **Place** and press **Add to this place**.
5. Install the node with the command shown on its place, or on its node page.

**Expected result:** the node is listed under **Nodes**, and its place reads **Assigned**, then **In service** after the install.

**If it fails:** if Fleet cannot read the server's hardware, it says why; type **CPU cores** and **Memory in GB** instead. If saving the SSH login fails, add the Fleet key to the server, or untick **Read its hardware and save its login over SSH**.

## Topology

**Where:** **Nodes**, **Topology**. **Who:** whoever runs Fleet web on the workstation.

**Topology** starts with the [fleet map](#fleet-map) and then checks the roles, regions, locations, providers, and hardware you recorded against the placement rules in the documentation. It lists each rule the design breaks with the change that fixes it. It changes nothing on a host or in the plan.

<Screenshot name="fleet-topology" alt="The Topology page with one error, the finding that ns1 and ns2 share a location, the next node to add with its commands, the rules that were not checked, and the table of how each role is installed." />

1. Open **Topology**. The numbers at the top count findings, errors, warnings, and rules that were not checked.
2. Read **Findings**. Each card names the problem and its rule, the nodes (each a link to its page), what is wrong, the fix, and a command to run.
3. Read **Next node**. It names the role, region, and location that closes the most gaps, with the `add-node` and `node add` commands. It is shown only while a finding has a node that fixes it.
4. Press **Read the nameserver pairs** to add the customer pair rule. Fleet reads the pairs from the active control node, the same read-only command it runs before a DNS node leaves. Opening the page never does this by itself.
5. Press **Open Inventory to read hardware** to read the hosts, so the hardware rule can run.

**Expected result:** when every rule that ran passes, the findings are replaced by "Every rule that ran passes", and the rules that did not run stay under **Not checked**. **Anycast nameserver addresses** lists each anycast address with its nodes and locations when you recorded any. **How each role is installed** lists the commands for all eight roles.

**If it fails:** a failed **Read the nameserver pairs** keeps the other rules and shows the reason under **Not checked**. See [Review your topology](review-your-topology.md) for each rule and its source.

## Fleet map

**Where:** **Overview** and **Nodes**, **Topology**. **Who:** whoever runs Fleet web on the workstation.

<Screenshot name="fleet-map" alt="The fleet map for a fleet with every role: region rows, role columns, a host with a stale probe, a host that is unreachable, and a counted box for hosts over the bound, with the line legend under the map." />

The map draws every host you recorded. Rows are regions, and columns are roles: **Control** (the standby sits beside it),
**DNS** (the `dns` and `dns-edge` roles), **Hubs**, **Edges**, and **Services** (object store, database, usage, and monitoring). Application nodes are in **Control**.
Each box shows the host name, its role and PoP, and a dot with its health. A line is drawn only for a relation Fleet
already knows from your plan:

| Line | Drawn between | When |
| --- | --- | --- |
| Heartbeat to control | Each edge, DNS, hub, usage, and object store host and the active control node | Always, while both exist |
| Reads the change log from its hub | An edge or DNS-edge host and the first hub of its region | Only when its region has a hub |
| Zone transfer from the primary | Each DNS host and the active control node | Always, while both exist |
| Control replication to the standby | The active control node and the standby | Only with a standby |
| Telemetry to the monitoring host | Every other host and the monitoring host | Only when monitoring runs on its own host |

**Current** means both hosts answered the last probe and the probe is no older
than two probe rounds (at least 90 seconds). **Fleet is working on it** means an action is running a step on one of them.
**Stale** means a probe is older than that, **Failed** means a host was unreachable, and **Not probed** means Fleet has not
probed it yet. The state is also in the line's name, the legend under the map, and the host's details, so nothing depends on
color. No line moves. Fleet never measures traffic, so a line has no volume.

Heartbeat and telemetry lines start hidden, because they join every host to one other and would cover the map. Select a host
to see all of its own lines, or select the box of that kind under the map to show them all. The name of a region is followed
by its number of hosts and how many are unreachable.

1. Select a host, or focus it and press **Enter**. The side panel shows its role, health, version, hardware
   (cores, memory, system disk) when Fleet has read it, region, location, PoP, and every line it has, with a link to its
   node page. Select the host again, select an empty part of the map, or press **Close** or **Escape** to close it.
2. Use **Zoom in**, **Zoom out**, and **Reset view**, or press `+`, `-`, and `0` while the map has focus. Drag the map or press
   the arrow keys to pan. Hold Ctrl and scroll to zoom with the wheel.
3. Press **Full screen**, or press `f` with the map focused. **Escape** leaves full screen.
4. Select or clear a box under the map to show or hide one kind of line. The selected host shows its own lines either way.

**Expected result:** the dots and lines change by themselves every 10 seconds while the tab is visible, with no page reload.
A cell with more than 6 hosts shows the first 6 and one dashed box such as **+5 more edges** that links to **Inventory**.
The map never draws more than 60 hosts.

**If it fails:** a map with every line **Not probed** has not been probed yet. Press **Probe now** on **Overview**.

## Live view

While Fleet web is open it probes every host every 60 seconds with the same read-only
command, so the **Overview**, **Nodes**, and **Inventory** pages show whether each host is
online, has containers that need attention, or is unreachable, with memory and disk gauges.
The [fleet map](#fleet-map) colors each host by that state and its lines by the age of the probe. The numbers
refresh by themselves while the tab is visible, and **Probe now** reads once on demand.

- Probing is read-only, runs at most 6 hosts at a time, and is skipped while an action runs.
- Readings live in memory only. Closing Fleet web discards them; the last **Read hardware**
  result stays in the vault.
- Change the interval with `cdnfoundry-fleet web --monitor-interval 120`, or turn probing
  off with `0`. The minimum is 15 seconds.

## History

Every action is recorded with the time, the kind, the operator, and the result. Open an
entry to see its steps and the tail of its log. Use it to see what changed before a problem
started.

## Command line equivalents

Everything here has a command. See the [Fleet CLI reference](../reference/fleet-cli.md).

| In Fleet web | On the command line |
| --- | --- |
| A form under **Commands** or **More for this node** | The command of the same purpose, with the same options |
| Set up your fleet | `cdnfoundry-fleet setup` (with no arguments, choose the terminal wizard) |
| Save a login for hosts without one | `ssh-defaults --ssh-user root --ssh-port 22`, or `node-ssh` per host |
| Test connections | `test-connection` |
| Inventory and **Read hardware** | `inventory` (add `--refresh` to read the hosts first, `--json` for scripts) |
| **Topology** and **Read the nameserver pairs** | `topology review` (add `--json` for scripts, `--offline` to skip the control plane; exit code 7 when a rule finds something) |
| The live view | `watch` (a table that refreshes; `--once` prints once) |
| **Stop after this step** | Ctrl+C once; a second Ctrl+C interrupts at once |
| DNS names and **Check DNS now** | `dns-names --check` (and `--standby-address` for HA) |
| Certificates: own, local, automatic | `management-tls set`, `local`, `remove`, `list`, `ca` |
| Release | `set-release`, `upgrade` (add `--manifest` only if you sign releases yourself) |
| **Roll out in waves**, **Rollout** page | `upgrade --waves`, `configure-rollout` |
| **Resume the rollout**, **Return the changed hosts**, **Regions and PoPs** | `rollout resume`, `rollout rollback`, `rollout groups` (and `rollout status`) |
| Security patches: check, install, automatic | `patches check`, `patches install`, `patches auto on --window 02:00-04:00 --passphrase-file FILE`, `patches auto off`, `patches auto resume`, `patches auto status` |
| Review and **Deploy to servers** | `deploy --plan-only`, then `deploy --location pop-1=DE:EU` |
| HA: check DNS, deploy the standby | `dns-names --standby-address`, `control add-standby` |
| **Change without interrupting traffic** on a node | `node plan`, `node add`, `node remove`, `node change-role`, `node rollback` (and `node status`, `node nameservers`) |
