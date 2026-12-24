---
title: The object store
description: Where the signed change log is stored, and how to add, remove and replace a node of the distributed store or use your own S3 service.
---

# The object store

The object store is an optional, private S3-compatible store. Its main job is to hold the [change log](../architecture/change-log.md): signed segments and the objects they name. Laravel writes them through the standard S3 filesystem driver, the `change_log` disk, and serves the log to hubs and agents from it. Nothing else reads or writes the change log's bucket. A second, separate [DNS bucket](#the-dns-bucket) is used only when you turn on Lightning Stream DNS distribution. **The store is off by default.**

For example, ten regional hubs read every change from the control plane. Without a store, each read is answered from PostgreSQL. With a store, the reads come from files in the store, and the database has less work.

**When the store is down:** visitors are served as before. New changes wait in PostgreSQL and are published when the store returns.

**Who needs it:** fleets with regional hubs whose reads load the database, or that run [Lightning Stream for DNS](dns-nodes.md#distribute-zones-with-lightning-stream). Everyone else leaves it off.

The store holds **derived data**. PostgreSQL has every segment and object, so a lost store is rebuilt from PostgreSQL, not restored from a backup. All its dependencies are open source and free: SeaweedFS (Apache 2.0) for the services Fleet runs, and Caddy (Apache 2.0) for the balancer.

## Choose where the log lives

| Kind | Fleet mode | What runs | Use it when |
| --- | --- | --- | --- |
| Off | `disabled`, or `auto` with no hub node | Nothing. PostgreSQL serves the log | A small fleet, or any fleet without [regional hubs](regional-hubs.md) |
| Single node | `enabled`, or `auto` while a hub node exists | One SeaweedFS process on the control node | The database should not carry the read traffic, and one store host is enough. A lost store is rebuilt from PostgreSQL |
| Distributed | `distributed` | Three or more `object-store` nodes, one balancer on every control node | The store must survive the loss of a node with no failed publish or read |
| External | `external` | Nothing: Fleet points Laravel at your service | You already run, or rent, an S3-compatible service |

```bash
scripts/cdnfoundry-fleet configure-object-store --mode enabled
```

With the store off, the publisher still cuts and signs segments and records them as published, but uploads nothing, and the control plane serves segments, objects, and the head straight from PostgreSQL through the same authorized endpoints. Readers cannot tell the difference, because they verify the same signed content.

Fleet generates the store keys and writes the `OBJECT_STORE_*` settings only when the store is on. After turning a store on or changing its kind, run `apply-config` (or upgrade the control node), then run `cdnf:change-log:republish` once so the new store holds the existing log. Turning the store off needs no data step.

## Single node

The `object-store` service on the control node, in the `object-store` Compose profile.

| Item | Value |
| --- | --- |
| Image | `chrislusf/seaweedfs`, pinned by tag and digest like every other image |
| Network | `control` only, which is internal. No published port |
| Listener | The S3 API on port 8333 inside the network. Health is `GET /status` |
| Volume | `object-store`, mounted at `/data` |
| Memory | 1 GiB limit, 512 processes |
| Capacity | 100 volumes of 1 GiB |

The service has one identity with the access key and secret key in `OBJECT_STORE_ACCESS_KEY` and `OBJECT_STORE_SECRET_KEY`. Fleet generates both, writes them to the control node's environment, and writes the same pair to `secrets/object-store-s3.json` (mode 0640, group 1000), which the service mounts read-only. The development stack uses fixed development keys from `docker/object-store/dev-s3.json`.

## Distributed

### What Fleet builds

Each `object-store` node runs one SeaweedFS process (`object-store-node`) that is a volume server, a filer and an S3 gateway, and, on three of the nodes, a Raft master. Every control node runs a small Caddy balancer (`object-store-balancer`) that answers on `object-store:8333` on the control network, so Laravel keeps one stable endpoint, `http://object-store:8333`, in every kind of store.

| Choice | Setting | Why |
| --- | --- | --- |
| Masters | The first three object-store nodes by name, stored in the Fleet inventory. Always an odd number, three or five | Raft needs a majority. Three tolerate one failed master, and the set never changes by accident when a node is added |
| Replication | SeaweedFS placement `010`: two copies of every volume on two different nodes | A node can be lost and every volume is still readable. Three copies would stop all writes while one node is down, because three racks would no longer exist. Writes go to new volumes on the nodes that remain |
| Filer metadata | Each filer keeps its own embedded store, and the filers of one cluster replicate their metadata to each other | No database to run, and nothing paid. A new filer catches up with every object on start. A paid or external metadata store is not needed |
| Minimum | Three enabled object-store nodes and two nodes that serve the balancer | One node can fail and two copies can still be placed |
| Stable address | Caddy, `lb_policy first`: the first healthy node takes every request, the next takes over when it fails | A read right after a write meets the same filer, so the log never reads stale. Active health checks every 3 s and a retry window of 20 s hide a failed node. The volume traffic still spreads over every node |
| Transport | The S3 gateways speak TLS with the node certificate of the fleet CA, and the balancer verifies it | The log crosses the network between hosts |
| Placement | Docker publishes the node ports. Fleet's firewall admits fleet addresses only, on 8333, 9333, 19333, 8080, 18080, 8888 and 18888 | The store is private |

| Item | Value |
| --- | --- |
| Compose services | `object-store-node` (profile `object-store-node`, role `object-store`), `object-store-balancer` (profile `object-store-balancer`, control nodes) |
| Images | `chrislusf/seaweedfs` (the same pinned image as the single node) and the pinned Caddy image of the gateway |
| Node memory | 2 GiB, 1024 processes |
| Node capacity | 100 volumes of 1 GiB. Two copies of each volume mean usable capacity is half of the sum |
| Balancer | 256 MiB. Buffers a request body up to 32 MiB so a retry can send it again |

### Set it up

1. Add three or more nodes with the `object-store` role, each with its own public IPv4 address (the nodes address each other by it):

   ```bash
   scripts/cdnfoundry-fleet add-node --node store-1 --role object-store --region eu --location fra --public-ipv4 203.0.113.21
   scripts/cdnfoundry-fleet add-node --node store-2 --role object-store --region eu --location fra --public-ipv4 203.0.113.22
   scripts/cdnfoundry-fleet add-node --node store-3 --role object-store --region eu --location fra --public-ipv4 203.0.113.23
   ```

2. Install the hosts with `bootstrap` and `deploy`, as for any node. The addresses above are documentation addresses.
3. Choose the distributed kind. Fleet records the masters (the first three nodes by name) and checks the minimums:

   ```bash
   scripts/cdnfoundry-fleet configure-object-store --mode distributed
   scripts/cdnfoundry-fleet apply-config
   ```

   `apply-config` starts the object-store nodes first, then gives every control node the balancer.
4. Run `docker compose exec core php artisan cdnf:change-log:republish` on the active control node so the new store holds the existing log.
5. Check the cluster:

   ```bash
   scripts/cdnfoundry-fleet object-store status
   ```

   It lists the masters, the nodes with their volume counts, and any under-replicated volume.

### Add a node

```bash
scripts/cdnfoundry-fleet add-node --node store-4 --role object-store --region eu --location fra --public-ipv4 203.0.113.24
scripts/cdnfoundry-fleet bootstrap --node store-4
scripts/cdnfoundry-fleet object-store plan --change add --node store-4
scripts/cdnfoundry-fleet object-store add --node store-4
```

`add-node` holds a new node of a distributed store out of the balancer (it is marked draining), so it receives no request yet. `object-store add` runs these steps and stops at the first failure:

1. Deploy the node, held out of the balancer. Every fleet firewall allowlist gains its address.
2. Wait until the master lists its volume server.
3. Copy missing replicas to it and balance volumes onto it (`volume.fix.replication`, `volume.balance`). The balance moves volumes only when the nodes are far apart in size, so a new node fills as the master creates new volumes.
4. Activate it: it joins the balancer on every control node.

### Remove a node

```bash
scripts/cdnfoundry-fleet object-store plan --change remove --node store-4
scripts/cdnfoundry-fleet object-store remove --node store-4
```

The change drains before it stops:

1. Hold the node out of the balancer on every control node.
2. Put its volume server in maintenance mode, so it takes no new volume.
3. Move every volume off it (`volumeServer.evacuate`).
4. Check that the node holds no volume and every volume has two copies on the other nodes.
5. Remove the node from the inventory and from every allowlist.

The host keeps running with its data until you stop it. Wipe its `object-store-node` volume before you reuse the host.

Fleet refuses, before it contacts any host, a removal that:

- leaves fewer than three enabled object-store nodes or fewer than two nodes in the balancer;
- removes a Raft master. Replace a master instead.

### Replace a node

Use `replace` when a node failed, or when a master must move to another host. The new node must already be in the plan and held out of the balancer (`add-node --role object-store` does that for a distributed store).

```bash
scripts/cdnfoundry-fleet object-store plan --change replace --node store-1 --with-node store-5
scripts/cdnfoundry-fleet object-store replace --node store-1 --with-node store-5 --failed
```

Leave out `--failed` when the old node still runs: it is then evacuated after the new node is active. With `--failed` Fleet disables the old node, never contacts it, and rebuilds its second copies from the nodes that remain. When the old node is a master, its seat moves to the new node: the new master starts with the final master list and joins the Raft group, Fleet removes the old member from the group, and the other masters restart one at a time with the new list. A node that is not a master skips those steps.

### Roll a change back

Every change records the inventory from before it started. When a step fails, Fleet restores that inventory, clears maintenance mode, and activates the previous state again, so the node is back in the balancer or out of the inventory exactly as before. If the rollback itself cannot finish (for example a host stayed unreachable), run it again after fixing the cause:

```bash
scripts/cdnfoundry-fleet object-store rollback
```

### What a failure does

The balancer retries a request on the next node for up to 20 seconds, and the S3 client retries on a server error, so losing one node causes no failed publish or read. The publisher keeps the previous valid state if a write fails and writes the same segment again, so no segment is lost. Volumes that had a copy on the lost node have one copy until the node returns or is replaced. With two nodes left, new volumes are created on those two. A cluster that falls below two serving nodes, or below a majority of masters, stops publication and the delivery endpoints that read from the store answer `503 change_log_unavailable`; serving and compiling are never affected, the log keeps collecting entries, and the publisher catches up when the store returns.

### What it does not do yet

- The S3 gateway of each node speaks TLS, but the traffic between the SeaweedFS processes (the gRPC ports 19333, 18080 and 18888) is not encrypted. The firewall admits fleet addresses only. Treat the network between your object-store nodes as private until mutual TLS for those ports is added.
- Store nodes use their IPv4 address. IPv6 is not used between them. A cluster formed while the [private network](node-connections.md) is on uses the addresses that network chose; an earlier cluster stays on the public addresses.
- The master set does not grow by itself: adding a fourth, fifth or later node adds volume capacity, not masters.

## External

An external service is any S3-compatible service you run or rent. Fleet runs no store: it tells Laravel where the service is and keeps the keys in its vault.

1. Create a bucket and a key that can read, write, list and delete in that bucket only. The publisher needs `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` and `s3:ListBucket`. Create the bucket yourself: a scoped key needs no right to create buckets.
2. Choose the mode:

   ```bash
   scripts/cdnfoundry-fleet configure-object-store --mode external \
       --endpoint https://s3.eu-central-1.amazonaws.com --bucket my-change-log --region eu-central-1
   ```

3. Store the keys in the vault. Fleet never creates or prints them:

   ```bash
   scripts/cdnfoundry-fleet set-secret --secret object-store-external-access-key --from-file access-key.txt
   scripts/cdnfoundry-fleet set-secret --secret object-store-external-secret-key --from-file secret-key.txt
   ```

4. Run `apply-config`, then `cdnf:change-log:republish` once.

The endpoint must be `https`, with no credentials, query or path: TLS is required. The bucket name follows S3 rules. The default region is `us-east-1`. Add `--virtual-host-style` to address the bucket as `BUCKET.endpoint` instead of `endpoint/BUCKET`.

| Service | Endpoint | Region | Notes |
| --- | --- | --- | --- |
| Amazon S3 | `https://s3.<region>.amazonaws.com` | The bucket's region, for example `eu-central-1` | Requests, storage and data transferred out of AWS are billed. The log is written continuously and read by your control nodes, so keep the bucket in the region of your control plane |
| Cloudflare R2 | `https://<account id>.r2.cloudflarestorage.com` | `auto` | R2 does not bill data transferred out, but it bills storage and operations. Create an R2 API token scoped to the bucket |

The provider egress cost is yours: the control plane reads the log back (hubs and agents that follow the control region read through it) and a rebuild writes every segment again. Check your provider's current prices before you choose, and set a budget alert.

With an external service, Fleet creates no `object-store-access-key` or `object-store-secret-key`, runs no `object-store` service on any node, and rotates nothing: rotate the keys at the provider and run `set-secret` again.

## The DNS bucket

The same store can carry the zone snapshots of the optional [Lightning Stream DNS distribution](dns-nodes.md#distribute-zones-with-lightning-stream). It uses its own bucket, `cdnfoundry-dns-lightning`, and its own identities:

- The DNS primary writes with the store's one identity, like the control plane.
- Every DNS node reads with a second identity, `dns-node-reader`, that has `Read` and `List` on the DNS bucket and nothing else. Fleet generates the pair and adds the identity to the store's identity file for the single node and the distributed store. For an external service, create a read-only key on your side and store it with `set-secret dns-lightning-reader-access-key` and `dns-lightning-reader-secret-key`.
- DNS nodes reach a distributed store over TLS at `https://<first serving store node>:8333`, with the fleet CA mounted on the node. They do not use the balancer, which lives on the control network. An external store uses its own endpoint.

The store cannot be turned off while the DNS distribution depends on it. A snapshot is a whole copy of a database, so size the store's bandwidth and disk for the zone count: see [the measurements](dns-nodes.md#measured-results).

## Configuration

| Variable | Meaning |
| --- | --- |
| `OBJECT_STORE_ENABLED` | `true` or `false`. Default `false`. Fleet renders it |
| `OBJECT_STORE_ENDPOINT` | The S3 endpoint. `http://object-store:8333` for the single node and the distributed store, the `https` endpoint of an external service, empty when off. An empty endpoint also keeps the store off |
| `OBJECT_STORE_ACCESS_KEY`, `OBJECT_STORE_SECRET_KEY` | The identity of the control plane. Generated by Fleet for the single node and the distributed store; read from the vault for an external service |
| `OBJECT_STORE_BUCKET` | The bucket. Default `cdnfoundry-change-log`. For the services Fleet runs, the publisher creates it if the store reports it missing |
| `OBJECT_STORE_REGION` | The S3 region name. Default `us-east-1`. SeaweedFS ignores it |
| `OBJECT_STORE_PATH_STYLE` | `true` addresses the bucket as `endpoint/BUCKET` (default), `false` as `BUCKET.endpoint` |
| `OBJECT_STORE_S3_CONFIG_FILE` | The identity file a store service mounts. Fleet writes it |
| `OBJECT_STORE_NODE_ADDRESS`, `OBJECT_STORE_NODE_NAME`, `OBJECT_STORE_MASTERS`, `OBJECT_STORE_RUN_MASTER`, `OBJECT_STORE_VOLUME_MAX` | An object-store node only: its address, its rack name (the node name), the master list, whether it is a master, and its volume bound. Fleet renders them |
| `OBJECT_STORE_TLS_CERTIFICATE`, `OBJECT_STORE_TLS_PRIVATE_KEY` | An object-store node only: the files of its S3 gateway certificate, which Fleet copies from the node certificate of the fleet CA |

Limits of the log that apply here are listed in [Limits](../reference/limits.md#change-log).

## Backups and recovery

Do not back the store up. Recovery needs the application encryption and signing keys and PostgreSQL, as for the rest of the platform.

After a loss or replacement of the store, and after a standby control node is promoted (each control node runs its own empty single-node store, and a distributed or external store is shared), run on the active control node:

```bash
docker compose exec core php artisan cdnf:change-log:republish
```

The command writes every segment and object again, in order. Check progress with the `change_log_segments` table: `published_at` is empty for a segment that still waits. The command can be repeated safely.

## Why SeaweedFS

The image had to be maintained and actively published, S3 compatible, runnable read-only as a non-root user, and configurable from flags and one static file without a setup step. MinIO's community images stopped being published, so they are not used.

SeaweedFS publishes a numbered image (4.58 on 15 December 2026) and daily builds, serves the S3 API from one `weed server` process, reads its identities from a JSON file, runs a Raft master group, replicates volumes across nodes, and ships a shell and `wget`, so Compose can health-check it. It runs under Apache 2.0. The anonymous cluster statistics it sends by default are turned off for the nodes Fleet runs. Another S3-compatible server can replace it by changing the image and the configuration file, because Laravel only uses the S3 API.

## Qualification

- `tests/e2e/change_log_hubs.py` runs delivery through two hubs, fallback, and a tampered segment against the control plane with the store off (default) and with `--store on`.
- `tests/e2e/change_log_publish.py` starts the single-node image and the pinned PostgreSQL on a disposable network and checks publication within one second of the commit, the chain and signatures read back from the store alone, the behaviour when the store stops, and a rebuild into a new store.
- `tests/e2e/object_store_cluster.py` renders real Fleet bundles for a control node and three object-store nodes, starts them from their own Compose files, publishes through the balancer while it kills one node, adds a fourth node and removes it with the real lifecycle code, replaces a failed master, and publishes through the same cluster as an external service over TLS. On 19 December 2026 on one Docker host it measured: publication 78 ms after the commit through the balancer; 531 publish and read operations with 0 errors while one node was killed, with no lost segment; the lost node's volumes back to two copies 49 s after it restarted; add a node 47 s; remove a node holding data 54 s; replace a failed master 157 s; external service over TLS 113 ms. These are single-host figures, not capacity limits.
- The Fleet tests `test_object_store_cluster.py` and `test_object_store_lifecycle.py` cover placement, rendering, every refusal, the order of each plan, and the rollback.
