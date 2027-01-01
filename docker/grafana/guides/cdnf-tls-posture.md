<!-- The written guide for the cdnf-tls-posture dashboard. scripts/ci/generate_grafana_reference.py merges it into docs/reference/grafana/. -->

## Purpose

TLS health: handshake failures by reason and protocol, the protocol, cipher and key exchange mix, connections to origins, certificates by expiry, and managed certificate (ACME) order failures.

## Reader

The SOC and platform administrators.

## Questions

- How many TLS handshakes fail, and why?
- Which TLS versions and ciphers do clients use?
- How many requests use TLS 1.2, and how many the hybrid (post-quantum) key exchange, for each domain and edge?
- What do the edges negotiate with origins, and how often does that fail?
- Which certificates expire soon?
- Did managed certificate orders fail, and with what error?

## Key exchange groups

The key exchange is how both sides agree on a secret key. **X25519MLKEM768** is the hybrid one: it also protects recorded traffic against a future quantum computer. The browser decides whether to offer it.

**Example.** A domain with 1,000 HTTPS requests, 40 in **tls_1_2** and 700 in **hybrid**: 4 percent of its requests come from older clients, and 70 percent from clients that offer the hybrid group.

| Shown | Meaning |
| --- | --- |
| X25519MLKEM768 | Hybrid key exchange |
| X25519, X448, P-256, P-384, P-521 | Classic key exchange |
| no group | TLS 1.2 without a group: an older RSA key exchange, or a resumed session |
| not reported | The edge runs a release that does not record the group |
| other | A group outside this list |

**Origin handshakes** counts new connections, not requests, because an edge keeps connections to an origin open and uses them again. **none none failed** is an attempt that never had a usable connection: the origin did not answer, or TLS failed.

## Empty panels

The handshake failure charts always cover the last 24 hours. **Protocol mix**, **Cipher mix** and the key exchange panels use hourly rollups. The key exchange panels start empty after an upgrade and fill from then on. **Expiring in 14 days** shows `0` when nothing expires soon. **ACME fail** and **Slowest issuance** are Prometheus gauges; **Not reporting** means the control plane is not scraped. **Recent ACME failures** with **No data** is the healthy case.

## Investigate

**Observation:** **Expiring in 14 days** shows 1 and **ACME fail** shows 1.

1. **Certificates by expiry** names the domain and the expiry date.
2. **Recent ACME failures** shows the order error, for example a failed DNS-01 validation.
3. Open the domain in the admin panel and read the **TLS** section of its **Overview** tab: **Managed order** and **ACME failure** show the same error.
4. Fix the cause (usually delegation) and choose **Renew** in the TLS section's menu. Follow the [ACME failure runbook](../../operations/runbooks.md#acme-failure).

**Conclusion it supports:** the edge keeps serving the current certificate until it expires; a failed renewal is urgent only as the expiry approaches.
