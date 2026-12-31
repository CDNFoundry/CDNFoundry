---
title: "Manual Compose: upgrade, backup, and removal"
description: Upgrade, roll back, back up, restore, and remove hosts of a CDNFoundry installation that you run with Docker Compose alone.
---

# Upgrade, backup, and removal

## Explain it simply first

Without Fleet, nobody upgrades or backs up your hosts for you. You do it, in a fixed order, one host at a time.

For example, a new release comes out. You copy the new images to all three hosts first. Then you upgrade the control host, then the DNS host, then the edge host, and you check each one before you touch the next. While you work on one host, the others keep answering.

If a step fails, you stop. The hosts you did not touch still run the old release, and you fix or undo the one host.

Commands run in `/opt/cdnfoundry` with this shortcut. Add `-f compose.override.yml` if the host has an override (see [optional features](optional-features.md#how-to-turn-a-feature-on)).

```bash
cd /opt/cdnfoundry
dc() { docker compose --env-file .env.prod -f compose.prod.yml "$@"; }
```

::: warning What was run
Run on test containers as written: an upgrade from 2.11.0 and the roll back, backup and restore onto a control host that had lost its data, the refusal to drain the only edge, the status and undrain commands, and removing a DNS host. None of it was run on real hardware. Practise it on a test installation first.
:::

## Back up {#back-up}

The control database and your secrets are what you cannot rebuild. [Backup and recovery](../../operations/backup-and-recovery.md) lists the whole recovery set, the retention rules, and the restore test.

Set in `.env.prod` on the control host, then recreate the control services:

```ini
RESTIC_REPOSITORY=s3:https://object-storage.example/bucket/cdnfoundry-control
RESTIC_PASSWORD_FILE=/etc/cdnfoundry/secrets/restic-password
BACKUP_ACCESS_KEY_ID=prefix-scoped-access-key
BACKUP_SECRET_ACCESS_KEY=prefix-scoped-secret
BACKUP_DEFAULT_REGION=us-east-1
```

The password file has mode `0640`, owner `root`, group `82` (the group of the application). Keep a copy of the password somewhere else. Then take one backup and see it succeed:

```bash
dc exec -T core php artisan cdnf:backups:create --wait
```

The scheduler then backs up every day at 01:30. Back up these files of yours too, off the control host and encrypted:

- every `.env.prod` and `compose.override.yml`, and the directory `secrets/`;
- your certificate authorities and keys (the kit directory of [the small installation](small-installation.md));
- the `edge-state-encryption.key` of each edge.

An empty `RESTIC_REPOSITORY` means **there is no backup**.

## Upgrade {#upgrade}

Read the [upgrade notes](../upgrade.md) of every release between yours and the new one, and take a [backup](#back-up). Then:

1. On every host, check out the new tag and put the new `release-manifest.json` beside it, as in [step 2 of the small installation](small-installation.md). Its last command writes the new images to `images.env`. Then put them into `.env.prod`; everything else in that file stays, and the old file is kept for a rollback:

   ```bash
   cp -p .env.prod .env.prod.before-upgrade
   {
     grep -vE '^CDNF_(RELEASE|[A-Z_]+_IMAGE)=' .env.prod.before-upgrade
     cat images.env
     echo "CDNF_RELEASE=vX.Y.Z"   # the new tag
   } > .env.prod
   ```

   Compare `.env.prod.example` with your `.env.prod` and add new variables. A missing required variable stops `config`. An `.env.prod` you wrote by hand for an older release needs the [`EDGE_ANYCAST_*` values](prepare-hosts.md#anycast-values) on every host.
2. Compare your `compose.override.yml` with the new `compose.prod.yml`.
3. Add every profile you turned on to each `up` and `pull` below, here and in a rollback. For example, an edge with origin checks uses `dc --profile edge --profile origin-probe up -d --wait`. A service whose profile is missing keeps running the old release, and nothing warns you. `docker ps` shows the image of each container.

   A control or application host in [Octane mode](../../operations/octane.md#a-manual-compose-installation) keeps the extra file, the profile, and the two `up` commands on every `up`, here and in a rollback.
4. On every host, run `dc config --quiet`, then pull the images of that host's profiles, for example `dc --profile dns --profile edge pull`. Do not restart anything yet.
5. Control host: migrate, then recreate.

   ```bash
   dc --profile control --profile tools run --rm migrate
   dc --profile control --profile tools run --rm pdns-migrate
   dc --profile control up -d --remove-orphans --wait
   ```

6. DNS hosts, one at a time: `dc --profile dns --profile edge up -d --wait`. Check `dig` before the next.
7. Edge hosts, one at a time. On the control host, drain it first. Then upgrade it, check it, and bring it back:

   ```bash
   dc exec -T core php artisan cdnf:edges:lifecycle drain edge-1      # control host
   dc --profile edge up -d --wait --wait-timeout 600                  # edge host
   dc exec -T core php artisan cdnf:edges:lifecycle status edge-1     # control host
   dc exec -T core php artisan cdnf:edges:lifecycle undrain edge-1    # control host
   ```

   With one edge, the drain is refused, because nothing else would serve your sites ([what protects the platform](../../operations/safeguards.md)). Upgrade it without draining, at a quiet time. If the host was rebooted, restore its [memory keys](node-types.md#keys-after-a-reboot) first.
8. A usage database host goes before the control host. Monitoring goes last, followed by `dc --profile telemetry --profile tools run --rm clickhouse-migrate`.
9. On each host with log collection, run `dc --profile logs restart log-collector`.

**Expected result:** the checks of [upgrade](../upgrade.md) pass, and each edge reports a fresh heartbeat and an acknowledged generation.

## Roll back {#roll-back}

Roll back only if the new release ran no irreversible database migration; its upgrade notes say so. One host at a time, in the reverse order (edge, DNS, control), check out the old tag, bring the old environment file back with `cp -p .env.prod.before-upgrade .env.prod`, and run `dc config --quiet` and the same `up` command as in the upgrade, with the same profiles. Do not downgrade a schema by hand. If a migration cannot be undone, [restore](#restore) from the backup or ship a fix forward. Edges keep serving their last valid configuration meanwhile.

## Restore {#restore}

Restore on a replacement host or in planned maintenance, never beside a running control plane that you want to keep.

1. Install the same release and put back your secrets, above all `APP_KEY`, `EDGE_ARTIFACT_SIGNING_KEY`, and the certificate authorities.
2. Start the control database, both Valkey instances, and `mmdb-updater`, and run `migrate`, as in the small installation. Do not create an administrator.
3. Find the snapshot ID. The database that recorded it is gone, so ask the repository:

   ```bash
   dc --profile control run --rm --no-deps core sh -c \
     'AWS_ACCESS_KEY_ID="$BACKUP_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$BACKUP_SECRET_ACCESS_KEY" \
      AWS_DEFAULT_REGION="$BACKUP_DEFAULT_REGION" RESTIC_CACHE_DIR=/tmp/restic-cache restic snapshots --tag cdnfoundry-control'
   ```

   The first column of the newest line is the ID.

4. Run the restore with the permission only in this one container:

   ```bash
   dc --profile control run --rm --no-deps -e BACKUP_RESTORE_ALLOWED=true core \
     php artisan cdnf:backups:restore --snapshot=<snapshot ID>
   ```

5. Start the rest with `dc --profile control up -d --wait`, then work through [post-restore qualification](../../operations/backup-and-recovery.md#post-restore-qualification).

A DNS or edge host is not restored. Install it again and enroll it again. An edge whose agent state survived keeps its identity.

## Remove a host {#remove-a-host}

For an edge or DNS host, on the control host:

```bash
dc exec -T core php artisan cdnf:edges:lifecycle drain edge-1
dc exec -T core php artisan cdnf:edges:lifecycle status edge-1   # until the endpoints are not published
dc exec -T core php artisan cdnf:edges:lifecycle retire edge-1
```

Then on the removed host:

```bash
docker compose --env-file .env.prod -f compose.prod.yml --profile '*' stop
```

The drain is refused with `last_published_endpoint` when the host is the last one that serves a pool. Add another edge first. [What protects the platform from a mistake](../../operations/safeguards.md) lists the other actions that are refused.

A plain `down` selects no profile and stops nothing. Never use `down -v`: it deletes the volumes. When you are sure the host is not coming back, delete the host or its disks, remove its addresses from `generated/allowlists/` and the firewall, and reload the gateway with `dc kill -s USR1 caddy`. For a DNS host, remove its nameserver from your registrar first.

Removing a database, object store, or application node changes a cluster. Read the page of that feature first.

## Safeguards and account protection {#safeguards}

These are part of the control plane, so a manual installation has them too.

- **[What protects the platform from a mistake](../../operations/safeguards.md)** refuses an action that would leave your sites with nothing to serve them. With one edge host, that includes draining it.
- **[Account protection](../../guides/account-protection.md)** is off until an administrator turns it on. Its recovery commands run on the control host: put `docker compose --env-file .env.prod -f compose.prod.yml` in front, as the guide shows.

## When something fails

| Symptom | Check first | What to do |
| --- | --- | --- |
| Compose rejects the file | Missing values in `.env.prod`, JSON quoting, absolute paths | Correct the environment and run `config --quiet` again |
| `mmdb-updater` is unhealthy | The download address, file name, checksum, volume | Fix the download settings. The last good database stays |
| A migration cannot connect | Database health, password, disk space | Repair it and run the migration again. It can run twice |
| A DNS node serves no zones | The `dns` field of the agent heartbeat, the logs of `pdns-auth` and `edge-agent`, port 5300 to the control host | Fix the firewall or the address. The node fills itself once it can pull |
| Enrollment fails | The name in the certificate, the CA file, the ID and token, the clock, port 8443 | Fix trust and reachability. Make a new token instead of reusing a used one |
| The gateway reports `bind: permission denied` | The gateway image and the Compose file match the same release | Never run it privileged or add capabilities |
| The gateway refuses endpoints | The service address is on the host, or `EDGE_GATEWAY_ADDRESS_MAP` for a translated address | Add the address to the host, or the exact private mapping |
| A new runtime is rejected | Logs of the agent and cells, the status token | The previous generation keeps serving. Repair the desired state |
| Telemetry is unavailable | ClickHouse, Vector, Loki, the allowlists | Repair it on its own. Do not stop serving |

For more, see [runbooks](../../operations/runbooks.md), [DNS troubleshooting](../../troubleshooting/dns.md), and [edge and origin](../../troubleshooting/edge-and-origin.md).
