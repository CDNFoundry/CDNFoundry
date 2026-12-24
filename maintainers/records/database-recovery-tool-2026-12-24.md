# Tool choice: returning the control database to any minute

Checked on 2026-12-24 on each project's own pages. Maintenance status changes, so check again before an upgrade.

## Need

A maintained free tool that keeps incremental backups and write-ahead log in an S3 repository, encrypts them before they
leave the host, restores to a chosen time, supports PostgreSQL 18, works with Patroni, and bounds the log that waits when
the repository does not answer. CDNFoundry writes no backup format of its own.

## Comparison

| | pgBackRest | WAL-G | Barman |
| --- | --- | --- | --- |
| Newest release seen | 2.60.2 | 3.0.10 (3.0.11 pre-release) | 3.21.0 |
| Licence | MIT | Apache 2.0, with GPL parts for one compression method (check before shipping) | GPL 3 |
| PostgreSQL 18 | Stated since 2.55.0 | Not stated; tests cover 14 to 18 | Not stated on the releases page |
| Encryption before upload | Built in, AES-256 | Built in | Not confirmed for S3; server side encryption only |
| S3 | Built in | Built in | Through cloud tools; incremental backups experimental |
| Waiting log bound | `archive-push-queue-max` | None found | Not applicable to the same design |
| Patroni | Through `archive_command` | Through `archive_command` | Separate Barman server |

Sources: <https://pgbackrest.org/news.html>, <https://pgbackrest.org/release.html>,
<https://pgbackrest.org/configuration.html>, <https://github.com/wal-g/wal-g/releases>,
<https://github.com/EnterpriseDB/barman/releases>.

## Choice

pgBackRest 2.60.2. It is the only one of the three that covers encryption, incremental backups, PostgreSQL 18 and a
built-in bound on waiting log without another server.

Things to know:

- The project announced an end of maintenance on 2026-04-27 and withdrew it on 2026-05-18 after new sponsors. Watch its
  news page at each release.
- 2.59.3 fixed weak encryption keys that could be generated when the operating system gave no random data. Never run an
  older version against an encrypted repository.
- The Alpine package is older than the version chosen, so the image builds the tagged source with a pinned checksum.
  A new version means a new version number and checksum in `docker/control-db/Dockerfile`; the automatic security patch
  pipeline does not move a source archive, so a pgBackRest advisory needs a manual update.
- When the waiting log passes its bound, pgBackRest drops it and tells PostgreSQL the file was stored. The platform
  therefore believes only what the repository lists, and takes a new backup after a gap.
- pgBackRest has no bandwidth limit of its own. Backups and restores to S3 pass through a local HAProxy that limits
  speed when a limit is set; stored log is not limited.
