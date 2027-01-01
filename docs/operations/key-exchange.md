---
title: Post-quantum key exchange
description: What the post-quantum key exchange protects, how every connection falls back to the classic one, and how to turn it off in each direction.
---

# Post-quantum key exchange

At the start of each HTTPS connection both sides agree on a secret key. CDNFoundry offers two ways to do that: the **classic** one that every browser and server knows, and a **hybrid** one that also protects against a future quantum computer. It is optional, and the classic way always stays available.

**An example.** Someone records the traffic of your shop today and keeps it. In fifteen years they own a quantum computer. What was sent with a classic key exchange can then be read. What was sent with the hybrid one cannot, because the hybrid combines the classic X25519 with the new ML-KEM-768 and both would have to be broken.

## It always falls back

| The other side | What happens |
| --- | --- |
| A new browser or server that knows the hybrid | The connection uses `X25519MLKEM768` |
| An older one that does not | The connection uses a classic key exchange, such as X25519 or P-256. Nothing fails, and nobody has to change anything |
| An origin that breaks when it sees the longer first message | The edge connects again with the classic key exchange only, and keeps doing so for that origin for an hour |

The last row exists because the hybrid makes the first message of a connection longer than one network packet. A few old servers and firewalls drop such a message instead of answering. See [How the edge finds such an origin](#origins-that-fail).

You do not need to do anything to use this. Read on only if you want to turn it off somewhere, or to know why an origin uses the classic one.

## Turn it off or on

There are four groups of connections, and each has its own setting: `auto` offers both, `classic` offers only the classic ones.

| Setting | Connections |
| --- | --- |
| `visitors` | Browsers and apps to your edges, over HTTP/1.1, HTTP/2, and HTTP/3 |
| `origins` | Edges to the origin servers, including health checks and origin tests |
| `internal` | Edges and hubs to the control plane, edges to hubs, and edges to each other for the [shared cache](peer-cache.md) and the [cache tier](cache-tier.md) |
| `panels` | Browsers to the panels, the API, and Grafana, and hosts that deliver logs to the control or telemetry host |

A setting is for the whole fleet, and one host may differ. All domains of an edge share its TLS setup, so there is no setting for the visitors of one domain. For origins there is also [a setting for each origin](../guides/proxy-and-origins.md#origin-key-exchange).

1. See what is set:

   ```bash
   cdnfoundry-fleet key-exchange status
   ```

2. Change one direction, for the fleet or for one host:

   ```bash
   cdnfoundry-fleet key-exchange set visitors classic
   cdnfoundry-fleet key-exchange set visitors classic --node pop-1
   ```

3. Deploy it. Cells restart one host at a time, as with any change to their settings. The gateway of the panels only reloads.

   ```bash
   cdnfoundry-fleet apply-config
   ```

To go back, set `auto` and deploy again. `inherit` removes the choice of one host, which then follows the fleet:

```bash
cdnfoundry-fleet key-exchange set visitors inherit --node pop-1
```

In Fleet web, open **Network** and use **Post-quantum key exchange**.

**Check it.** Ask an edge with OpenSSL 3.5 or later. With `auto` the first command names `X25519MLKEM768`. With `classic` it fails with a handshake error, and the second still works:

```bash
openssl s_client -connect www.example.com:443 -servername www.example.com -groups X25519MLKEM768 </dev/null 2>&1 | grep -i 'group\|alert'
openssl s_client -connect www.example.com:443 -servername www.example.com -groups X25519 </dev/null 2>&1 | grep -i 'temp key\|alert'
```

The [TLS posture](../reference/grafana/tls-posture.md) dashboard shows which key exchange your visitors use, for each domain and edge.

### When to turn it off

| Reason | What to set |
| --- | --- |
| Visitors behind one old firewall cannot open any HTTPS site of yours | `visitors` to `classic`, first on one host, to see whether it helps |
| Your security rules allow only key exchanges on a list that the hybrid is not on yet | The directions the rule names |
| One origin has trouble | Nothing for the fleet: set [that origin](../guides/proxy-and-origins.md#origin-key-exchange) |

Turning it off for speed is not worth it. The hybrid adds about one kilobyte to a new connection, and a returning visitor continues an earlier one.

## Origins that fail {#origins-that-fail}

An origin fails this way when the connection is made but the encryption never starts, and the same origin answers when the first message is short. The edge handles it like this:

1. A request reaches the origin with both key exchanges offered, and the handshake ends without a certificate.
2. The edge repeats the request with the classic one only. This counts as one of the [retries](../guides/proxy-and-origins.md) of the origin. With retries set to 0 that first request fails, the edge checks the origin in the background, and the next request works.
3. The edge remembers the origin for an hour and uses the classic one at once. After half an hour it tests in the background whether the origin has learned the hybrid one. An origin that was updated is used with both again, without your help.

A wrong or expired certificate is never treated like this: the edge does not repeat such a request, and verification stays on with either key exchange.

## Without Fleet

On a host you installed by hand, add a `compose.override.yml` next to `compose.yml` and name only the services that run there:

```yaml
services:
  cell-01: &classic
    environment:
      EDGE_TLS_VISITORS: classic
      EDGE_TLS_ORIGINS: classic
      EDGE_TLS_INTERNAL: classic
  cell-02: *classic
  cell-03: *classic
  cell-04: *classic
  cell-05: *classic
  cell-06: *classic
  cell-07: *classic
  cell-08: *classic
  edge-agent: *classic
  # On the control host, for the internal direction:
  edge-control:
    command: [nginx, -c, /etc/nginx/classic.conf, -g, "daemon off;"]
```

Leave out the variables of the directions you want to keep on `auto`. A hub and a DNS host use `EDGE_TLS_INTERNAL` on `hub` and `dns-agent`, and the origin probe uses `EDGE_TLS_ORIGINS` on `origin-probe`. For the panels, write these lines to `generated/allowlists/key-exchange.caddy` and restart `caddy`:

```text
tls {
    curves x25519 secp256r1 secp384r1
}
```

A misspelt value stops the service at its start with a message that names the variable.

## What this does not cover

- **Certificates** are still signed with the classic RSA and ECDSA. Browsers accept no other kind from a public authority yet. A signature protects the moment of the connection, so a recording made today gains nothing from it.
- **The WireGuard tunnel** between your hosts uses its own classic key exchange. See [How nodes connect](node-connections.md).
- **Services that one host runs for itself** do not leave the host.
- **Databases and queues** between hosts use the tunnel, or the encryption of the service you connect to.
- **Every network in the world.** The fallback and both settings are tested in a laboratory, with old clients, old servers, and small packets. They were not yet compared on real mobile networks or behind inspecting firewalls. Watch the [TLS posture](../reference/grafana/tls-posture.md) dashboard after an upgrade.
