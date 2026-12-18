---
title: The object store
description: The private S3-compatible service that holds the signed change log, how it is configured and bounded, and how to rebuild it.
---

# The object store

The object store is a private S3-compatible service on the control node. It holds the [change log](../architecture/change-log.md): signed segments and the objects they name. Laravel writes to it through the standard S3 filesystem driver, the `change_log` disk. Nothing else reads or writes it yet.

The store holds **derived data**. PostgreSQL has every segment and object, so a lost store is rebuilt from PostgreSQL, not restored from a backup.

## The service

| Item | Value |
| --- | --- |
| Compose service | `object-store`, profile `control` in `compose.prod.yml`, and in `compose.dev.yml` |
| Image | `chrislusf/seaweedfs`, pinned by tag and digest like every other image |
| Network | `control` only, which is internal. No published port |
| Listener | The S3 API on port 8333 inside the network. Health is `GET /status` |
| Volume | `object-store`, mounted at `/data` |
| Memory | 1 GiB limit, 512 processes |
| Capacity | 100 volumes of 1 GiB in production (64 GiB of volumes are not allocated up front) |
| Restart | `unless-stopped` |
| Filesystem | Read-only root, a 64 MiB `/tmp`, no extra capabilities beyond those the image needs to drop to its own user |

The service has one identity with the access key and secret key you find in `OBJECT_STORE_ACCESS_KEY` and `OBJECT_STORE_SECRET_KEY`. Fleet generates both, writes them to the control node's environment, and writes the same pair to `secrets/object-store-s3.json` (mode 0640, group 1000), which the service mounts read-only. Rotate them with the Fleet secret commands and activate the node. The development stack uses fixed development keys from `docker/object-store/dev-s3.json`.

## Why SeaweedFS

The image had to be maintained and actively published, S3 compatible, runnable read-only as a non-root user, and configurable from one static file without a setup step. MinIO's community images stopped being published, so they are not used.

SeaweedFS publishes a numbered image (4.58 on 15 December 2026) and daily builds, serves the S3 API from one `weed server` process, reads its identities from a JSON file, and ships a shell and `wget`, so Compose can health-check it. It runs under Apache 2.0. The check that Flysystem's S3 adapter can write, read, test for, and create a bucket against this image is part of the end-to-end qualification below. Another S3-compatible server can replace it by changing the image and the configuration file, because Laravel only uses the S3 API.

## Configuration

| Variable | Meaning |
| --- | --- |
| `OBJECT_STORE_ENDPOINT` | The S3 endpoint. Empty turns the publisher off. Production uses `http://object-store:8333` |
| `OBJECT_STORE_ACCESS_KEY`, `OBJECT_STORE_SECRET_KEY` | The identity of the control plane |
| `OBJECT_STORE_BUCKET` | The bucket. Default `cdnfoundry-change-log`. The publisher creates it if the store reports it missing |
| `OBJECT_STORE_REGION` | The S3 region name. Default `us-east-1`. SeaweedFS ignores it |
| `OBJECT_STORE_S3_CONFIG_FILE` | The identity file the service mounts. Fleet writes it |

Limits of the log that apply here are listed in [Limits](../reference/limits.md#change-log).

## Backups and recovery

Do not back the store up. Recovery needs the application encryption and signing keys and PostgreSQL, as for the rest of the platform.

After a loss or replacement of the store, and after a standby control node is promoted (each control node runs its own empty store), run on the active control node:

```bash
docker compose exec core php artisan cdnf:change-log:republish
```

The command writes every segment and object again, in order. Check progress with the `change_log_segments` table: `published_at` is empty for a segment that still waits. The command can be repeated safely.

## Not done yet

The store runs as one node. A cluster of three or more nodes, and a store reachable by edges and hubs, belong to later work. A single store failing stops publication but never serving or compiling: the log keeps collecting entries and the publisher catches up when the store returns.

## Qualification

`tests/e2e/change_log_publish.py` starts this image and the pinned PostgreSQL on a disposable network and checks publication within one second of the commit, the chain and signatures read back from the store alone, the behaviour when the store stops, and a rebuild into a new store.
