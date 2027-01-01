---
title: API errors
description: Handle CDNFoundry stable JSON errors, validation failures, conflicts, and service outages.
---

# API errors

::: warning Automate against codes, not prose
Clients should branch on HTTP status and stable machine-readable error codes.
Human messages may gain clarification and must not be parsed as a protocol.
:::

For example, a script that sends a record with a bad address gets an answer with a fixed `code`, so it can tell that mistake from a server fault.

Every route under `/api` and `/edge` answers errors as JSON.

## Stable error

```json
{
  "message": "The operation could not be completed.",
  "code": "conflict",
  "details": {}
}
```

These HTTP statuses map to codes:

| HTTP | Code |
| ---: | --- |
| 401 | `unauthenticated` |
| 403 | `forbidden` |
| 404 | `not_found` |
| 405 | `method_not_allowed` |
| 409 | `conflict` or a more specific controller code |
| 413 | `payload_too_large` |
| 422 | `unprocessable` |
| 429 | `too_many_requests`, with `Retry-After` |
| 503 | `queue_unavailable`, with `Retry-After`, when the control plane cannot reach its queue |
| other 5xx | `server_error`, or a more specific code below |

A domain whose nameservers are not verified answers every route except its own record, status, verification,
and DNS record routes with `409 domain_not_verified`.

A domain you cannot view answers `404 not_found`, exactly like a domain that does
not exist. This stops anyone from guessing domain IDs. A missing resource always
answers with the fixed message "The requested resource was not found." The
message never names an internal class. `403 forbidden` stays for a resource you
can see but may not change.

An ID in the path that cannot be a record ID also answers `404 not_found`: letters,
a decimal, zero or a negative number, a value past the 64-bit range, or a malformed
UUID where the route expects one.

An unexpected failure answers `500 server_error` with the fixed message "The
server could not complete the request." It never carries internal detail. Any
other status without a mapping above uses the code `http_error`.

Some errors have a more specific code:

| HTTP | Code | When |
| ---: | --- | --- |
| 401 | `otp_required` | The account uses two-factor login and the login request had no authenticator code |
| 403 | `account_disabled` | The account is disabled |
| 403 | `network_not_allowed` | The request came from outside the [management networks](../../security/hardening.md#management-networks) |
| 403 | `token_scope_exceeded` | The API token is not allowed to do this |
| 403 | `confirmation_required` | A [dangerous action](../../guides/account-protection.md#confirm-it-is-you) needs your password or code again; `details.action` names it. Send it to `POST /api/me/confirm`, then repeat the request |
| 403 | `token_action_closed` | API tokens may not run dangerous actions on this platform; do it in the panel |
| 403 | `two_factor_setup_required` | The platform requires two-factor sign-in and this administrator has not set it up |
| 409 | `backup_protected` | The backup is inside its protected period and cannot be deleted |
| 409 | `freeze_set_on_host` | The freeze was set on the control host and is lifted there |
| 423 | `platform_frozen` | Changes are [frozen](../../guides/account-protection.md#freeze-every-change) while an incident is examined |
| 409 | `last_serving_path` | The change would leave a pool that serves domains with nothing serving it; `details.pools` names each pool and the families, `details.domains` counts them. Send `confirm_name` to do it anyway. See [safeguards](../../operations/safeguards.md) |
| 409 | `last_dns_primary` | The change would disable the last enabled DNS primary. Send `confirm_name` to do it anyway |
| 409 | `nameserver_not_answering` | A new nameserver address has not answered for the platform zone; `details.addresses` lists it. Send the platform domain as `confirm_name` to save anyway |
| 409 | `rule_starts_in_recording` | A platform rule would block or challenge without having recorded first. Save it with mode `shadow`, or send the ruleset name as `confirm_name` |
| 409 | `account_limit_reached` | The change would go past an [account limit](../platform-settings.md#account-limits); `details.limit` names it and `details.maximum` gives its value |
| 409 | `idempotency_conflict` | The `Idempotency-Key` was used earlier with different input |
| 409 | `idempotency_busy` | A request with the same key is still running |
| 409 | `waf_capable_pool_unavailable` | No enabled WAF-capable pool can host the domain |
| 409 | `waf_capability_in_use` | Domains use the WAF and no other pool can host them; `details.domains` counts them |
| 409 | `upload_scan_pool_unavailable` | No enabled pool with upload scanning can host the domain |
| 409 | `update_already_open` | The component already has an unfinished update request |
| 409 | `update_not_cancellable` | Only a waiting or failed update request can be cancelled |
| 409 | `upload_scan_capability_in_use` | Domains use upload scanning and no other pool can host them; `details.domains` counts them |
| 409 | `crawlers_unavailable` | The administrator has not turned on [verified crawlers](../../guides/security.md#verified-crawlers) |
| 409 | `waf_exclusions_unavailable` | Creating a WAF exclusion is not available yet |
| 422 | `invalid_idempotency_key` | The `Idempotency-Key` is not a UUID |
| 503 | `analytics_unavailable` | ClickHouse is not reachable for an analytics or log query |
| 503 | `export_storage_full` | Stored request log exports are at their 2 GiB total, or the disk is short of room. Retry after older exports expire |
| 503 | `control_standby` | This control node is a standby. Retry after the `Retry-After` delay (5 seconds) |

## Validation error

```json
{
  "message": "The provided data is invalid.",
  "code": "validation_failed",
  "errors": {
    "name": [
      "The name field is required."
    ]
  }
}
```

Do not parse human messages as identifiers. Use `code`, HTTP status, and field
keys. Messages can change to improve clarity.

## Retry guidance

- Retry 429 only after the delay in the `Retry-After` header.
- Retry a 503 with bounded exponential backoff. For `control_standby`, wait for `Retry-After`.
- Retry a mutation only with the same `Idempotency-Key` and identical input.
- Poll a returned operation instead of repeating accepted work.
- Fix validation and conflict input before retrying.
- Do not retry 401 or 403 until credentials or authorization change.
