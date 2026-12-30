---
title: What protects the platform from a mistake
description: The checks that stop one administrator action from taking every site offline, the typed name that overrides them, and the way back to earlier values.
---

# What protects the platform from a mistake

CDNFoundry checks an administrator's change before it saves it. If the change
would leave sites with nothing to serve them, it is refused and the answer says
which sites. You can still do it, by typing the name of the thing you change.

The problem it solves: one wrong click is enough to take every site offline. A
platform has three edges, one each in Frankfurt, Singapore, and Toronto. An
administrator drains the first for maintenance: two edges still serve, so it just
happens. A week later the second is drained: one edge still serves, so that
happens too. Then someone drains the third. Now nothing would serve the sites, so
the panel refuses:

```text
This leaves nothing to serve the pool shared (IPv4 and IPv6), which 40 domains depend on.
```

Visitors notice nothing, because nothing changed. If the administrator really
means it, for example to shut a test platform down, they type the edge's name and
the drain goes ahead.

If a check itself cannot be passed because something is broken, the typed name is
the way through. Every use of it is written to the audit log with the number of
domains affected, as `platform.safeguard_overridden`.

Every installation has these checks. They are always on and change nothing for a
change that leaves something serving.

With [account protection](../guides/account-protection.md#confirm-it-is-you) on, using a typed name also asks for your
password or code.

## The last thing that serves

These actions are checked, in the panels, in the API, and in the Fleet command:

| Action | Name to type |
| --- | --- |
| Drain or disable an edge | The edge |
| Drain a cell | The cell, for example `cell-01` |
| Change or switch off a pool service endpoint | The edge of the endpoint |
| Take a cell out of its pool | The cell |
| Remove an Anycast address from a Simple Anycast pool, also by returning to earlier values | The pool |
| Disable a pool, start pool maintenance, withdraw a pool | The pool |
| Disable the DNS primary when no other is enabled | The DNS primary |

A pool counts as served for IPv4 or IPv6 while at least one of its endpoints is
published in DNS, on an enabled edge that is not drained, with a cell of the pool
that is not drained. The check counts each address family on its own, because a
site that loses all its IPv6 addresses is down for IPv6 visitors. Replacing an
Anycast address with another one takes nothing away and needs no name.

Each confirmation shows how many domains the action reaches and what keeps
serving, before you confirm. Two administrators who act at the same moment are
taken one after the other, so they cannot remove the last two together.

Automatic health signals are not changed by this: a pool that looks unhealthy
everywhere already [keeps its last published set](pool-service-endpoints.md).

Through the API, send the name as `confirm_name`:

```sh
curl -X POST "$CDNF_URL/api/admin/edges/$EDGE_ID/drain" \
  -H "Authorization: Bearer $CDNF_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" -d '{"confirm_name": "edge-frankfurt-1"}'
```

Where the action is a `DELETE`, such as taking a cell out of a pool
(`DELETE /api/admin/edge-pools/{pool}/cells/{cell}`), send `confirm_name` in the
JSON body the same way.

Without it the answer is `409` with the code `last_serving_path` or
`last_dns_primary`, and `details` names what would be lost.

The Fleet command `cdnf:edges:lifecycle drain` refuses the same drain with
`last_published_endpoint` and takes no name. Bring another edge into service
first, or drain it in the panel.

## New nameserver addresses

Before the platform DNS identity is saved, an edge asks every new address for the
platform zone. An address that has not answered is listed, and saving it needs
the platform domain typed. The answer usually arrives within a few seconds, so
preview again before you override. See
[Nameserver address probe](health-probes.md#nameserver-address-probe).

## New rules that apply to every domain

A new platform rule that blocks or challenges starts in **shadow** mode: it
records what it would have done and changes no response. The rule form shows how
many requests of the last 24 hours it would have matched. When the numbers look
right, choose **Enforce** on the rule.

To block at once during an attack, set **Mode** to **Enforce** and type the
ruleset's name. A ruleset whose rollout is **Record only** records all its rules, so
its rollout stage is the second step there. See
[Platform rulesets](../guides/security.md#platform-rulesets).

## Going back

The platform settings, the system DNS identity, each service pool, and each
platform ruleset keep what a change replaced: the last 20 versions of each, for
up to 90 days. **Earlier values** at the top of the page lists them, shows what
returning would change, and returns to one.

A return is a normal change. It is checked again, written to the audit log, and
delivered to the servers like any other. If a value is no longer valid, for
example a listed domain that was deleted, the whole return is refused and nothing
changes.

Through the API:

```sh
curl "$CDNF_URL/api/admin/earlier-values/pool/$POOL_ID" -H "Authorization: Bearer $CDNF_TOKEN"
curl -X POST "$CDNF_URL/api/admin/earlier-values/$VERSION_ID/restore" \
  -H "Authorization: Bearer $CDNF_TOKEN" -H "Idempotency-Key: $(uuidgen)"
```

The first path names what you want: `platform_settings/<group>`,
`dns_identity/1`, `pool/<id>`, or `platform_ruleset/<id>`.

## What this does not cover

- A deleted platform ruleset or pool cannot be brought back from here.
- Enabling or disabling a pool, edge, or DNS primary is not a stored value. Use
  the opposite action.
- Lost data is a matter for [backup and recovery](backup-and-recovery.md).
- A stolen administrator account can type a name as well as its owner can. Use
  two-factor login.
