---
title: Set up control-plane HA step by step
description: Add a standby control node, let Fleet connect the two hosts, check it, practise a switchover, and remove it again.
---

# Set up control-plane HA step by step

This page walks you through adding a standby control node to a running installation. Fleet connects the two hosts itself; you do not set up a network by hand.

For what high availability is, what it does not do, and the failure runbook, read [Control-plane high availability](control-plane-high-availability.md). This page is the hands-on setup.

**You need:**

- a running installation with one control node, installed by Fleet (see [Fleet engine, vault, and local web](fleet-engine.md))
- one more host for the standby: Ubuntu 22.04 or 24.04, the same size as the control node (4 GB of memory is the minimum for a control node), with a fixed public address
- a login on that host that can run `sudo` without a password (root works too)
- the Fleet tool on your workstation, with the vault that manages the installation

Throughout this page the active node is `control-1` at `203.0.113.10`, and the new standby is `control-2` at `203.0.113.11`. Replace them with your own addresses.

::: warning The standby copies a live system
`add-standby` copies both control databases and the secrets to the new host. It stops at the first failure and you can run it again. It refuses to write into a data directory that already holds data, so it never overwrites a node that was used before. Use a clean host.
:::

## 1. Prepare the standby host

1. Install Ubuntu and make sure the host can resolve names. Docker and Fleet download images and packages by name. If `getent hosts ghcr.io` prints nothing, enable the resolver:

   ```sh
   sudo systemctl enable --now systemd-resolved
   getent hosts ghcr.io
   ```

   **Expected result:** `getent` prints an address for `ghcr.io`.

2. Authorize Fleet's key on the new host. On your workstation, print it:

   ```sh
   cdnfoundry-fleet public-key
   ```

   Add that one line to `~/.ssh/authorized_keys` of the login user on `control-2`. Fleet uses key authentication only.

3. Point the names. At your DNS provider:

   - set the TTL of `control.<operator-zone>` and `edge-control.<operator-zone>` to **60 seconds**. Both keep pointing at the active node;
   - create `control-2.<operator-zone>` pointing at the standby's public address.

   Check them from your workstation. Add `--check` to ask the public resolver 1.1.1.1:

   ```sh
   cdnfoundry-fleet dns-names --standby-address 203.0.113.11 --check
   ```

## 2. Turn the private network on

PostgreSQL and Valkey replicate between the two nodes, and that traffic never crosses the public internet unencrypted. Fleet connects the two hosts for you: through a WireGuard tunnel that it installs, also when they share a private network ([Encrypt data between hosts](node-connections.md#encrypt-data-between-hosts)). A network that was already on before that option existed uses their private network when they have one, until you run `network apply --encrypt on`.

Once per installation, see the plan and accept it:

```sh
cdnfoundry-fleet network plan
cdnfoundry-fleet network apply
```

**Expected result:** `network apply` ends with `"status": "applied"`. With one control node there may be nothing to connect yet; accepting turns the feature on, and `add-standby` then connects the pair. See [How nodes connect](node-connections.md).

If you already have a private network or VPN between the hosts and want Fleet to leave it as it is, skip this step. That network must be one you trust: Fleet adds no encryption to it. `add-standby` reads each host's one private address over SSH, or takes `--replication-address` and `--active-replication-address`.

## 3. Add the standby

Run this on your workstation. It needs the vault passphrase as usual.

```sh
cdnfoundry-fleet control add-standby 203.0.113.11 --ssh-user ubuntu
```

Leave out `--ssh-user` when you log in as root. Fleet names the node `control-2`, stores how to reach it, pins its host key, installs Docker and the other prerequisites, connects the two nodes, copies the shared secrets and both databases, and starts the replicas. The command takes several minutes: the standby pulls its images and copies the databases.

It runs five steps and prints each one:

1. rendering both control addresses into every allowlist and configuration
2. publishing the control address list to the edges
3. preparing the active node as a replication source
4. deploying the standby and copying both databases
5. checking replication, secrets, and PoPs

Step 5 waits until every PoP reports the two addresses in its heartbeat (`--edge-timeout`, 900 seconds by default). This is normal and can take several minutes.

If it stops, read the message, fix the cause, and run the same command again. It resumes.

## 4. Check that HA works

```sh
cdnfoundry-fleet control status
cdnfoundry-fleet control check
```

**Expected result:** `"ha": "ready"`, `"active": "control-1"`, `"standby": "control-2"`, `"replication_lag_seconds"` near 0, and every enabled edge with a recent heartbeat. Run `control check` from a scheduled job so secret fingerprints are compared regularly.

## 5. Practise a switchover

Do this once, in a quiet hour, so the first real failover is not the first time.

```sh
cdnfoundry-fleet control switchover
```

Do not stop the command with Ctrl+C or a timeout while it runs. It stops the application on `control-1`, makes both of its databases read-only, promotes `control-2` at the next epoch, starts the application there, and waits until the edges sync. It prints the two DNS record changes (`control` and `edge-control`, TTL 60) to apply. Apply them at your DNS provider. Edges do not wait for DNS, so this is for browsers and API clients.

Then rebuild the old node as the standby:

```sh
cdnfoundry-fleet control rejoin
cdnfoundry-fleet control check
```

**Expected result:** `ha: ready` with `control-2` active and `control-1` standby. To go back, run `control switchover` and `control rejoin` again, and point the two records back at `control-1`.

If a switchover is interrupted, check `cdnfoundry-fleet control status` and the [runbook](control-plane-high-availability.md#after-the-active-node-is-lost). A node that Fleet already demoted stays read-only until you promote the other one.

## 6. Remove the standby

```sh
cdnfoundry-fleet control remove-standby
```

This drops the replication slots, removes the standby from the edges' address list and from every allowlist, and stops its services. The installation returns to `ha: none` with no edge or DNS error. The data of the old standby stays on disk.

To reuse the host, delete its CDNFoundry data (`/opt/cdnfoundry`, the Docker volumes) or reinstall it. When the private network is on, run `cdnfoundry-fleet network apply` to remove the old peer and tunnel.

## If something goes wrong

| Message or symptom | Cause and fix |
| --- | --- |
| `has no private address` or `several private addresses` | The private network is off, and Fleet found none or more than one private address. Run `network apply` ([How nodes connect](node-connections.md)), or pass `--replication-address` and `--active-replication-address`. |
| `The private network cannot be set up` | Read the reason after it. See [How nodes connect](node-connections.md). |
| `could not pull ...: ... lookup ... connection refused` | The standby cannot resolve names. Run `sudo systemctl enable --now systemd-resolved` on it. |
| `Mutable bundle image rejected` when promoting | The standby was added without the release image pins. Update Fleet to a release that adds them, remove the standby, and add it again. |
| Step 5 waits a long time | A PoP has not reported the address list yet. Check `cdnfoundry-fleet watch`; the PoP must reach `edge-control.<operator-zone>`. |
| `refuses to write into a data directory that already holds data` | The host was a standby or control node before. Delete `/opt/cdnfoundry` and its Docker volumes, or use a clean host. |

For the full requirements, the shared identity, and the failure runbook, see [Control-plane high availability](control-plane-high-availability.md). For every option, see the [Fleet CLI reference](../reference/fleet-cli.md).
