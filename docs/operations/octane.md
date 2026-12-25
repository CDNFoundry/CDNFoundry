---
title: Octane mode
description: Optionally serve the panels and the API with Laravel Octane on Swoole instead of PHP-FPM, on one control or application node at a time.
---

# Octane mode

Octane mode is optional and off by default. It keeps the control panel and API program loaded in memory between requests, so pages and API calls answer faster. [Laravel Octane](https://laravel.com/docs/octane) is the package that does this, with a PHP extension called Swoole.

## The problem it solves

PHP-FPM is how CDNFoundry normally runs PHP. Every time a user clicks, it starts the application again: it loads the settings, the routes, and the services, answers the one request, and throws all of it away.

For example, a user opens the sign-in page. With PHP-FPM, most of the time goes into starting the application. With Octane mode, a worker (one PHP process that answers requests) already has it loaded and only builds the page. In a test on one host, the sign-in page took 195 ms in the middle case with PHP-FPM and 67 ms with Octane. The health endpoint took 50 ms and 10 ms. The dashboard, where most of the time is database work, took 706 ms and 573 ms.

The price is memory. The PHP container used 474 MiB with Octane against 97 MiB with PHP-FPM, about five times as much. The 95th percentile response time was 12 to 82 percent lower on every measured path.

## When it fails, and how to go back

- **It does not start.** Fleet waits for Octane to answer before it sends the web server to it. The web server keeps using PHP-FPM, and users see no change.
- **It stops while running.** The panels and the API of that node answer `502 Bad Gateway` until it is back. Docker restarts it. Edge servers, DNS, and visitors of your sites are not affected: they never use it.
- **One worker crashes.** The request it was answering fails, and a new worker takes its place.
- **A request runs for 60 seconds.** The web server answers `504 Gateway Timeout`, and the worker that was stuck is replaced.
- **To go back,** set the node to PHP-FPM and apply it. See [Turn it off](#turn-it-off). Users stay signed in.

## Who needs it

Turn it on if people find the panel or your API clients find the API slow, and the host has 1 GB of memory to spare. Leave it off on a small host and on a fleet where the panel is used now and then. It does nothing for the speed of your websites: visitor traffic never passes through the panel application.

## What changes

| Service | With Octane mode |
| --- | --- |
| `octane` | Runs. It serves the panels and the API on a private network only, with no published port |
| `web` | Sends application requests to `octane` over HTTP. Static files and the refusal of `/edge/v1/` are unchanged |
| `core` | Keeps running PHP-FPM for `edge-control` and for operator commands |
| `edge-control`, `horizon`, `scheduler` | Unchanged. Edge agents are never served by Octane |

## Limits of the service

| Limit | Value |
| --- | --- |
| Request workers | 5, the number PHP-FPM serves at most |
| Requests before a worker is replaced | 500 |
| Memory of one worker | PHP's `memory_limit`, 128 MiB |
| Memory of the container | 1 GiB |
| Time for one request | 60 seconds, the same bound as the web server's |
| Task workers | None |
| Processes in the container | 128 |

Add 1 GB to the memory of a host that runs it. See [Hardware requirements](hardware-requirements.md).

## Isolation between requests

A worker serves one request at a time. After each request it forgets the signed-in user, the session, the request's configuration and language, the platform settings it read, and the application's own in-memory lookups, and it closes its database and Valkey connections. A setting you change is used by the next request, and a restarted or promoted PostgreSQL or Valkey is used by the next request, as with PHP-FPM.

## Turn it on with Fleet

The release you run must include the mode.

1. Choose the mode for one node. Run `cdnfoundry-fleet update-node --node control-1 --application-server octane`. In the [web page](fleet-web.md), open **Nodes**, open the node, and choose **Octane (Swoole)** under **Application server**, then **Save application server**.
2. Apply it. Run `cdnfoundry-fleet apply-config`, or choose **Deploy changed configs** on the web page. Fleet starts `octane`, waits until it answers, and only then recreates `web`.
3. Check it. `cdnfoundry-fleet doctor` shows **Octane serves the panels** as passed for the node.

Do one node at a time. With [application nodes](application-nodes.md), the other nodes serve while one is changed.

## Turn it off

1. Run `cdnfoundry-fleet update-node --node control-1 --application-server fpm`, or choose **PHP-FPM (default)** on the node page.
2. Apply it in the same way. Fleet recreates `web` for PHP-FPM, waits until it is healthy, and then stops and removes `octane`.

Sessions are in Valkey, so signed-in users stay signed in when the mode changes.

## A manual Compose installation

Turn it on by adding the override file and the profile:

```sh
docker compose --env-file .env.prod -f compose.prod.yml -f compose.octane.yml --profile control --profile octane up -d --wait octane
docker compose --env-file .env.prod -f compose.prod.yml -f compose.octane.yml --profile control --profile octane up -d --wait
```

Run the first command first, and the second only when it succeeds. Compose replaces a container before it waits for the services it depends on, so a single command would stop the web server even when Octane cannot start.

Use the `application` profile instead of `control` on an application node. Keep both arguments, and both commands, on every later `up`.

Turn it off by running `up` without them, then remove the container:

```sh
docker compose --env-file .env.prod -f compose.prod.yml --profile control up -d --wait
docker compose --env-file .env.prod -f compose.prod.yml --profile control --profile octane rm -sf octane
```

## Deploys and restarts

When the container stops, it first waits until no request is running, for at most 60 seconds, and then exits. An idle server stops in a few seconds. On a busy node, a request that arrives in the last instant of the old container can fail. While the new container starts, requests to that node can fail for some seconds, as when `core` is replaced under PHP-FPM.

## Limits of the mode

- With [a two-node control plane](control-plane-high-availability.md) you set the mode on each control node. A standby runs neither a web server nor Octane; `demote` stops Octane with the other application services, and `promote` starts it on the new active node. A node in FPM mode can stand by for a node in Octane mode, and the other way round.
- Fleet offers it for control and application nodes only.
- The number of workers and their limits are fixed.

## Related pages

- [Application nodes](application-nodes.md)
- [Services and ports](../reference/services-and-ports.md)
