---
title: Items built for 2.15.0
description: What was built from the security modernization plan, what was measured, where it differs from the plan, and what is not proven.
---

# Items built for 2.15.0

The owner admitted the whole [security modernization plan](../security/security-modernization-plan.md) on 1 January 2027. The plan
keeps the reasons and the design of each item. This page says what was built, what was measured and what differs.

`Done` means built, documented and tested on the development machine. Nothing here ran on a real fleet yet; what is owed is in the
[staging checks](../staging-checks.md).

## Status

| Item | Status | In one sentence |
| --- | --- | --- |
| FEAT-28 | Done | The TLS posture dashboard shows TLS versions and key exchange per domain and edge, and how connections to origins end |
| FEAT-29 | Done | `tests/e2e/tls_compatibility.py` pins the clients and origins that must work, over IPv4 and IPv6, in CI |
| FIX-3 | Done | Internal links accept TLS 1.2 with forward secrecy, and CI refuses a configuration that allows only TLS 1.3 |
| FEAT-30 | Done | A new HTTPS origin is verified, and its certificate is tested before it is saved. Existing origins keep their value |
| FEAT-31 | Step one done | The order of suites and groups is written down. Step two, removing old suites, needs a share chosen by the owner and real numbers from FEAT-28 |
| FEAT-32 | Done, other design | Data between hosts can go through the WireGuard tunnel |
| FEAT-33 | Done | Fleet replaces the edge identity authority in three steps, without enrolling again |
| FIX-4 | Done | A signing key that equals `APP_KEY` is refused on new installations |
| FEAT-34 | Done | Every production service has a process limit and a read-only root file system, or a written reason |
| FEAT-35 | Done | Alerts for misused identities and certificates, on trial first |
| FEAT-36 | Done | A domain turns on HSTS one step at a time |
| FEAT-37 | Done in CI | The publishers' signatures of upstream images are checked, and images without one are listed |
| FEAT-38 | Done | The hybrid key exchange can be turned off for visitors, origins, internal connections and the panels, for the fleet or one host |
| FEAT-39 | Done | A cell falls back to the classic key exchange for an origin that fails the hybrid one, and an origin can be set by hand |
| FEAT-40 | **Prepared, not run** | Needs staging and several real networks. The command and the decision rule are in the [staging checks](../staging-checks.md) |
| FEAT-41 | **Not built** | PHP cannot do it yet, see [below](#feat-41) |
| FEAT-42 | Done | The [evaluation](dnssec-evaluation.md): possible when every node signs. It continues as [FEAT-44](../roadmap.md#feat-44) |
| FEAT-43 | Done for 2027 | The yearly note is in the [plan](../security/security-modernization-plan.md#feat-43) |

Owner rule from 1 January 2027: every post-quantum part is optional and has a classic fallback. No value "hybrid only" exists.

## Differences from the plan

- **FEAT-32** planned certificates on PostgreSQL and Valkey. Built was the existing WireGuard tunnel for database, cache, queue and
  application traffic, because it covers every service with one key per host and needs no change in any client. A packet capture shows no
  readable command. A Valkey `PING` between two hosts took about 0.2 ms on the private path and 0.78 to 0.89 ms in the tunnel.
- **FEAT-38** has a fourth direction, `panels`, for the panels, the API and log delivery.
- **FEAT-39** keeps the owner's setting of zero retries. Then the first request to an old origin still fails, a background check finds the
  reason, and the next request works. A certificate error ends the attempt after one connection, because a second try cannot help.

## Measured

| Item | Result on the development machine |
| --- | --- |
| FEAT-31 | CPU per handshake with an RSA-2048 certificate: 3.9 ms before and 4.35 ms after for a client that put old suites first, because it now gets forward secrecy. Others within about 5 % |
| FEAT-33 | A change reached the agents behind a hub 8.6 s after the commit, while the authority was replaced under them |
| FEAT-42 | A signed answer is about 120 bytes larger. A node answers a third as many questions about names that do not exist |
| Fleet vault | The key is derived once per process. One test of every link in Fleet web went from over 60 s to 13 s |

## FEAT-41: why it waits {#feat-41}

The sealing code needs ML-KEM-768 in PHP. Checked in the release image on 1 January 2027: PHP 8.5.14 with OpenSSL 3.5.10 loads an ML-KEM
public key, but the `openssl` extension has no function for the encapsulation step, the `sodium` extension has none either, and FFI is not
installed. The plan says to wait in that case and to add no library. A [proposal for such functions](https://discourse.thephp.foundation/t/php-dev-update-openssl-extension-to-support-kems/1401)
exists upstream.

Certificate keys stay protected meanwhile. They are sealed with ECDH P-256 and AES-256-GCM, and travel inside mutual TLS that already uses
the hybrid key exchange between current releases.

Look again with each new PHP minor version:

```bash
php -r 'print_r(preg_grep("/encap|kem/i", [...get_extension_funcs("openssl"), ...get_extension_funcs("sodium")]));'
```

## Found on the way

Fixed in the same release, each with a test:

- The container of the edge API did not start with the classic key exchange. Only the run with the release image showed it.
- PowerDNS could not read its configuration on a control host that was promoted.
- Requests of domains without sampling were missing in Prometheus. The request metrics rise after the upgrade because they are complete now.
- Fleet did not renew the certificate of a host that was in its last thirty days.
- A second tunnel check failed on the listener the first one left behind.

The full test of 2.12.0 on staging gave 16 findings. All are fixed and listed in the [changelog](../../CHANGELOG.md); the report itself is private.

## Not proven

- Real networks, phones, and networks with deep packet inspection (FEAT-40).
- The publishers' signatures: the step that checks them runs only in CI, because this machine cannot reach the signature service.
- An upgrade of a running fleet, with old and new edges side by side under real traffic.
- An independent security review, see its [scope](../security/external-security-review-scope.md).
