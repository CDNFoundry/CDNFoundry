---
title: PHP-FPM against Laravel Octane
description: A same-host measurement of the control panel and API under PHP-FPM and under Laravel Octane with Swoole.
---

# PHP-FPM against Laravel Octane

## Method

- One development host with 32 logical CPUs, which was also running other work (load average 11 to 19). Both servers ran in turn
  in the same run, and their order alternated between the three rounds.
- The production core image (PHP 8.5.14) with its start-up caches, a read-only root, and the production nginx image in front of both.
  One disposable PostgreSQL and two Valkey containers. ClickHouse was not running, so pages that need it show it as unavailable.
- PHP-FPM with the shipped pool (`pm = dynamic`, 5 children at most). Octane 2.28.0 with Swoole 6.3.2, 5 workers and 1 task worker,
  reached through `proxy_pass`. The extension and the package were added to a throwaway image only.
- One administrator session, an empty installation. Sequential requests (`c=1`) and four at a time (`c=4`), with a warm-up before
  each measured batch. `/api/health` and `/admin/login`: 200 requests a batch, 600 in total. `/admin` and `/admin/domains`: 40 a
  batch, 120 in total. No request failed.

## Result

Milliseconds, over all three rounds.

| Path | Concurrency | FPM median | Octane median | FPM p95 | Octane p95 |
| --- | --- | --- | --- | --- | --- |
| `/api/health` | 1 | 50 | 10 | 87 | 16 |
| `/api/health` | 4 | 49 | 14 | 84 | 24 |
| `/admin/login` | 1 | 195 | 67 | 255 | 91 |
| `/admin/login` | 4 | 196 | 72 | 260 | 127 |
| `/admin` | 1 | 706 | 573 | 955 | 697 |
| `/admin` | 4 | 725 | 607 | 1219 | 1075 |
| `/admin/domains` | 1 | 578 | 444 | 698 | 517 |
| `/admin/domains` | 4 | 594 | 469 | 702 | 530 |

Memory of the PHP container after the run: 97 MiB with FPM, 474 MiB with Octane.

## Reading

Octane lowered p95 on every path, by 12 to 82 percent: most where the time is framework start-up, least on the dashboard. It used
about five times the memory. PHP-FPM stays the default. The optional Octane mode is admitted by this result and is not built yet.

Before it can ship:

- state kept in PHP statics must be cleared between requests (`RecordDetail` names, `OriginData` prepared lookups, the control fence);
- `edge-control` must stay on FPM, or its certificate headers need their own review;
- the whole browser suite must pass with Octane serving the panels.
