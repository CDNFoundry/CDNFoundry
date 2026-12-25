---
title: Virtual patches record
description: What was measured for the virtual patches, the limits before a patch may block, and what is needed to offer block.
---

# Virtual patches record

For [FEAT-15](../records/completed-items-2-12.md). Virtual patches are off by default, and a match is only logged.

## Set

54 patches, converted from the CrowdSec Hub at commit `b2d70130917b` (MIT). The CISA catalog version `2026.12.23` orders
them. `scripts/waf/convert_virtual_patches.py --check` reproduces the data set.

## Accuracy

The samples are `tests/e2e/fixtures/virtual-patch-samples.json`: 76 malicious and 69 normal. The clean corpus `clean-1`
adds 10,000 ordinary requests. `tests/e2e/virtual_patches_cell.py` runs them on a real cell over IPv4 and IPv6.

The first run left 6 of 78 samples then listed as malicious unmatched. None was a gap in a rule.

| Sample | Cause | Change |
| --- | --- | --- |
| `CVE-2024-4577` number 5, `POST /foo.php` | The rule project's own test expects 404, not a refusal. It has no query, so it carries no attack | Moved to the normal samples |
| `CVE-2026-72898` number 4, a string token | The same: the project's test expects 404. The attack needs an object or a list | Moved to the normal samples |
| `CVE-2026-114509` numbers 1 to 4, `{"api_token":[0]}` | The cell left the names of JSON numbers and nulls out of the body field names. The source engine keeps them | The cell keeps the names. Values of numbers are still not inspected |

One normal sample was added for the last change: numbers and a null beside a string `api_token`.

### Evidence for the two moved requests

Both are in the rule project, <https://github.com/crowdsecurity/hub> at commit
`b2d70130917b6e5b73989c5a4a754b844b4e824a`. Each test sends its requests in order and states the status it expects for
each. 403 means the rule refused the request. 404 means it did not, and the test application had no such page.

`.appsec-tests/vpatch-CVE-2024-4577/vpatch-CVE-2024-4577.yaml`, the fifth request and its expected result:

```text
15:      - "{{BaseURL}}/foo.php"
26:        - 'status_code_5 == 404'
```

Lines 22 to 25 expect 403 for the first four requests. The shipped rule looks for `?%ad` in the URL, and `/foo.php` has
no query.

`.appsec-tests/vpatch-CVE-2026-72898/vpatch-CVE-2026-72898.yaml`, the fourth request and its expected result:

```text
33:        {"token":"1_0000-abcdef","password":"TestPassword1!"}
43:          - "status_code_4 == 404"
```

Lines 40 to 42 expect 403 for the first three requests. The shipped rule needs `[` or `{` after `token` or `user-id`, and
this token is a string.

No other test of a selected patch expects anything but 403.

### Gate result

| Sample set | Malicious matched | Normal matched |
| --- | --- | --- |
| As first listed (78 malicious, 66 normal), first run | 72 of 78 | 0 of 66 |
| As first listed, with the cell keeping number names | 76 of 78 | 0 of 66 |
| Corrected (76 malicious, 69 normal), IPv4 and IPv6, 25 December 2026 | 76 of 76 | 0 of 69 |
| Clean corpus `clean-1`, 10,300 requests | Not applicable | 0 of 10,300 |

The two misses on the first listing are the requests above, which the rule project itself expects not to be refused. The
gate is read on the corrected set, and it passed.

An earlier run stopped at a 503. The test sent all its requests from one address, and the cell's fixed limit (100 requests a
second, burst of 200) refused some of them. The test now sends as many visitors through the PROXY protocol listener, and any
429 or 503 fails it, because a refused request was never compared with a patch.

## Limits before block

Approved by the owner on 24 December 2026 and recorded in the
[security acceptance thresholds](security-acceptance-thresholds.md#virtual-patches): every malicious sample of the patch
matched, no match on the normal samples, and at least 7 days in log mode on the domain without a false match.

**Block is not offered.** The switch in `core/config/security.php` stays false. The first two rows are checked by the
qualification above. The third cannot be checked yet. To offer block, the following is needed:

1. A record per domain and per patch of when its logging started. It restarts when a release adds or changes the patch,
   when the platform switch or the domain turns it off, and when a match is marked false. The start must count from when
   the edges run the patch, not from when the choice was saved, because releases reach edges one at a time.
2. A confirmation by an administrator, per domain and patch, that the logged matches were reviewed, with an API, a screen
   that lists those matches, and an audit entry. Security events are kept in ClickHouse, so the screen says it cannot
   confirm while ClickHouse is down.
3. A block list per patch in the edge configuration in place of the one action for the whole domain, refused by the
   control plane for any patch that does not meet all three rows.
4. Tests for each refusal, and browser specs for the new screen.

## Delivery

New patches ship with normal releases only. They are not security patch releases (owner, 24 December 2026).

## Not covered

React2Shell (CVE-2025-55182), Next.js CVE-2025-29927 and Spring4Shell (CVE-2022-22965) have rules in the rule project, but
no fixed path text. The converter refuses them, because every request of every domain with patches would need the full
comparison. The owner decided to ship without them and to say so (24 December 2026). The
[security guide](../../docs/guides/security.md#virtual-patches) lists them.

## Cost

A short comparison on the development host on 25 December 2026, not the benchmark gate (PERF-44), which is still open. One
cell with two CPUs, median of seven rounds of 2,000 requests, in microseconds of cell CPU for one request.

| Request | Patches off | Patches on | Added |
| --- | --- | --- | --- |
| A path no patch names | 608 (585 to 632) | 617 (557 to 671) | Within the spread |
| A path a patch names (`/wp-admin/admin-ajax.php`) | 633 (586 to 679) | 727 (689 to 812) | 94 |
| The same path with a 4 KB form of 340 fields | 661 (643 to 708) | 1,115 (1,060 to 1,177) | 454 |

- The first measurement added 138 and 544 microseconds in the last two rows. Making each form of the path once per request,
  instead of once per patch, brought it down with the same accuracy.
- Many small form fields are the most expensive case. The body limit and the limit of 1,000 values bound it.
- The two workers held 171 MB after the runs with the set, and 162 MB in a fresh cell without one. Part of the difference is
  the load itself.
- The budget is in the [thresholds](security-acceptance-thresholds.md#virtual-patches) since 25 December 2026, and these
  measurements are within it. The 3 % limit for a domain that
  leaves them off needs the benchmark host.
