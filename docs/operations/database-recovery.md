---
title: Return the database to any minute
description: Restore the control database to a chosen minute beside the live one, switch to it, or put one deleted domain back.
---

# Return the database to any minute

The daily [backup](./backup-and-recovery.md) returns the control database to last night. This optional feature returns it
to a chosen minute. It is off until you configure a repository.

**Example.** Someone deletes `example.com` at 14:05. You restore 14:04 into a separate copy, put only `example.com` back,
and leave the rest of the platform as it is. See [the worked example](#deleted-domain).

**Who needs it:** an operator for whom losing up to a day of changes is too much. **Who does not:** a test installation, or
one that can redo a day of changes by hand.

**What happens on failure:** the database keeps serving when the repository does not answer, and a restore that fails
leaves the live database as it was. DNS and HTTP traffic never depend on any of this.

## What is stored

- The write-ahead log, continuously. PostgreSQL closes a log file at least every minute.
- A full backup every 7 days, and every hour the changes since the previous one.
- Everything is compressed and encrypted (AES-256) before it leaves the host, by
  [pgBackRest](https://pgbackrest.org/). Backups and log older than 14 days are removed.
- A trial restore every 24 hours, into a throwaway database on the same host.

The daily encrypted dump stays as it is. It is a second copy made a different way.

The encryption key is created by Fleet and kept only in the vault. **Without the vault the repository cannot be read.**
Keep a [copy of the vault](./fleet-engine.md) somewhere else.

## Turn it on

Turning it on or off restarts PostgreSQL once. The panels and the API cannot save changes for some seconds; DNS and HTTP
traffic are not affected. The host needs free disk for the log that may wait (4 GiB by default) and for two extra copies
of the database, one for a trial restore and one for a restore you prepare.

1. Create a bucket that only this installation uses, with its own access key.
2. Store the keys in the vault:

   ```console
   cdnfoundry-fleet set-secret --secret database-recovery-access-key --from-file access-key
   cdnfoundry-fleet set-secret --secret database-recovery-secret-key --from-file secret-key
   ```

3. Turn it on:

   ```console
   cdnfoundry-fleet database-recovery configure --s3-endpoint s3.example.com --s3-bucket cdn-database
   ```

   The command shows the plan, asks once, applies it, and takes the first backup.
4. Check it: `cdnfoundry-fleet database-recovery status` lists a full backup.

Add `--plan-only` to see the plan and change nothing. To keep the repository in a directory on the database host instead,
use `--repository-directory /srv/database-repository`. The directory must be writable by user 70, and it is lost together
with that host.

| Option of `configure` | Default | Meaning |
| --- | --- | --- |
| `--s3-endpoint`, `--s3-bucket` | none | The S3 repository; the endpoint may end in `:port` |
| `--s3-region` | `us-east-1` | Region |
| `--s3-uri-style` | `host` | `host` or `path`, as the service addresses buckets |
| `--repository-path` | `/control` | Path inside the bucket |
| `--repository-directory` | none | A directory on the database host instead of S3 |
| `--keep-days` | 14 | How long backups and log are kept (2 to 3650) |
| `--full-days` | 7 | Days between full backups (1 to 90) |
| `--queue-max-mib` | 4096 | Most log that waits for the repository (256 to 1048576) |
| `--bandwidth-mib` | 0 | MiB a second for backups and restores, 0 for no limit |
| `--trial-hours` | 24 | Hours between trial restores (1 to 720) |

Run `configure` again with only the options that change.

| Setup | Works | Notes |
| --- | --- | --- |
| One control node | Yes | S3 or a directory |
| Control node with a standby | Yes | S3 only |
| [Database failover](./database-failover.md) | Yes | S3 only. The primary stores log and takes backups; after a failover the new primary continues |
| [External database](./remote-databases.md) | No | See [an external database](#an-external-database) |

Each command on this page also has a form on the **Databases** page of [Fleet web](./fleet-web.md#databases).

## When the repository does not answer

Log waits on the database host. When more than the limit waits, pgBackRest drops the oldest and writes a warning to the
database log; PostgreSQL carries on. The minutes that were dropped cannot be restored. When the repository answers again,
a new backup is taken at once, and minutes after that backup can be restored.

Three [alerts](../reference/alerts.md) say when this matters: the log is not stored, the newest backup is too old, or the
trial restore failed.

## Take a restore point

A restore point is a named moment you can return to.

```console
cdnfoundry-fleet database-recovery restore-point --name before-cleanup
```

Fleet takes one by itself before an upgrade of the control plane and before `move-control-database`. If it cannot be
stored, the upgrade or move does not start. Repair the repository, or turn the feature off with
`cdnfoundry-fleet database-recovery disable`. Moving to a remote database turns the feature off.

## Restore a chosen minute

A restore never writes into the live database. It builds a new database beside it, and only a confirmed switch changes
which one is live.

```console
cdnfoundry-fleet database-recovery restore --time 2026-12-24T14:04:00Z
```

Give the time with a zone. Use `--point before-cleanup` for a restore point. The command:

1. restores that moment into a database named `cdnf_restore_<date>_<time>`;
2. shows what switching would lose: domains created, changed or deleted since, and counts of changed records, rules,
   users, tokens and edges;
3. asks once;
4. stops the panels and workers, switches, applies the schema of the installed release, starts them again, and publishes
   to DNS and the edges.

Say no and the copy is removed. With `--non-interactive` and without `--yes`, the copy is kept and nothing is switched;
`database-recovery switch --database <name>` switches later.

**The replaced database is kept** as `cdnf_before_<date>_<time>`. Switch back with
`database-recovery switch --database cdnf_before_…`. Remove it with `database-recovery remove --database …` when you no
longer need it; it uses disk until then.

### What a switch keeps from today

Some things must not go back in time:

- Revisions and zone serials move **past** every value already sent out, so edges and DNS accept the restored settings.
- The audit log, change log and usage history.
- Passwords, two-factor settings, disabled accounts and revoked tokens.
- Edge identities, and what DNS and the edges hold now.
- Domains created after the chosen minute return only to be removed from DNS and the edges.

### When the database host is lost

On a replacement control node installed from the same vault, run `database-recovery restore` without `--time` to take the
newest stored state, then switch. There is no live platform to compare with, so revisions move forward by a very large
step. Restore the [encryption and signing keys](./backup-and-recovery.md#recovery-set) first.

If the live database is damaged and cannot be read, add `--without-live` to `switch`. The audit log and everything else
then come from the restored copy.

Change log segments that were published after the last stored log cannot be recovered. If you use the change log to serve
hubs or edges, check the Control plane dashboard after the restore and see [Regional hubs](./regional-hubs.md).

## Someone deleted a domain at 14:05 {#deleted-domain}

1. Find the time in **Admin, Audit log**: `example.com` was deleted at 14:05 UTC.
2. Look first, change nothing:

   ```console
   cdnfoundry-fleet database-recovery domain --domain example.com --time 2026-12-24T14:04:00Z --plan-only
   ```

   The output lists how many rows of the domain come back, per table.
3. Run it again without `--plan-only` and confirm.
4. Check that the domain is in the panel again, that its DNS answers, and that its operations succeed.

Only that domain changes. Its DNS records, rules, certificates and user assignments come back as they were at 14:04, and
it is published with a revision above anything sent out before. The same command repairs a domain that was damaged rather
than deleted. Changes made to that domain after 14:04 are lost.

To put back several domains from one copy, prepare it once with `database-recovery prepare --time …` and pass its name as
`--database` to each `domain` command. Remove the copy afterwards.

## An external database

When the control database runs on a provider's server, Fleet does not store its log, and `configure` refuses. Ask the
provider for continuous log archiving with point in time recovery, encryption, and a tested restore.

A copy the provider restores has older revisions and zone serials than edges and DNS already hold, so they keep the newer
settings until the numbers pass them. Fleet has no command that moves the numbers forward for an external database yet.

## Commands

| Command | What it does |
| --- | --- |
| `database-recovery status` | Settings, backups, newest stored log, last trial restore |
| `database-recovery backup [--type full\|incr]` | Take a backup now |
| `database-recovery restore-point --name NAME` | Store a named moment |
| `database-recovery trial` | Try a restore now |
| `database-recovery prepare [--time T \| --point NAME]` | Restore into a new database and show what a switch would lose |
| `database-recovery restore [--time T \| --point NAME]` | Prepare, ask, and switch |
| `database-recovery switch --database NAME` | Make a prepared or kept database the live one |
| `database-recovery publish` | Publish the live database to DNS and the edges again |
| `database-recovery domain --domain NAME` | Put one domain back from a copy |
| `database-recovery remove --database NAME` | Remove a prepared or kept database |
| `database-recovery disable` | Turn the feature off; the repository is left as it is |
