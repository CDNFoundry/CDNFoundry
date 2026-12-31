---
title: Security and access screens
description: Users, Platform rulesets, Security updates, API tokens, and Audit logs in the admin panel.
pageClass: cdnf-wide
---

# Security and access screens

The **Security and access** group of the admin menu: who can sign in, rules
that apply across domains, security component updates, your tokens, and the
record of every change.

For example, a colleague joins and needs an account, or you want to know who turned a domain off last week.

## Users

**Where:** **Security and access → Users**, at `/admin/users`.
**Who:** administrators.

<Screenshot name="admin-users" alt="The Users list with name, email, type, state, and created date, and the Login as action on domain users." caption="Users. Administrators and domain users are listed together; the type column tells them apart." />

The list shows each account's name, email, type (**Admin** or **User**), and
**State** (*Active* or *Disabled*). **Login as** on a domain user's row opens the
domain panel as that user; see
[See what a domain user sees](domains.md#see-what-a-domain-user-sees).

**Create an account:**

<Screenshot name="admin-user-create" alt="The Create user form with name, email, type, and password fields." caption="Create user. The type decides which panel the account signs in to." />

1. Choose **New user**.
2. Enter the name and email address, pick the type, and set a password of at
   least 12 characters with upper-case and lower-case letters and a number.
3. Choose **Create**. Give the person the address of their panel: `/app` for a
   user, `/admin` for an administrator.
4. For a domain user, assign domains from each domain's
   [Users tab](domains.md#assign-users-to-a-domain).

**Disable an account:** open it and choose **Disable access**. The person cannot
sign in, every API token is revoked, and any open session stops working at its
next request. **Enable access** lets them back in; their old tokens stay revoked.
Details: [Users and access](../../guides/users-and-access.md).

**Delete an account:** revoke its tokens, open it, and choose **Delete**. With
[account protection](../../guides/account-protection.md#confirm-it-is-you) on,
the panel may answer **Confirm it is you**: choose **Confirm**, enter your
password or a two-factor code on the **Confirm it is you** page
(`/admin/confirm`, administrators, not in the menu), then delete
again. The same message can appear for any other dangerous action.

While changes are [frozen](../../guides/account-protection.md#freeze-every-change),
you can still disable an account. Enabling, editing, and deleting are refused
with **Change refused**.

## Platform rulesets

**Where:** **Security and access → Platform rulesets**, at
`/admin/platform-rulesets`.
**Who:** administrators.

<Screenshot name="admin-platform-rulesets" alt="The Platform rulesets list with each ruleset's name, the domains it applies to, its rollout stage, rule count, and state." caption="Platform rulesets. Their rules run before each domain's own firewall rules." />

A platform ruleset is a named set of firewall and rate-limit rules that applies
to every domain or to chosen domains, and runs before the domains' own rules.

1. Choose **New ruleset**, name it, and pick where it applies.
2. Pick the **Rollout**: *Record only on every domain* (blocking and challenge
   rules only record what they would do), *Act on chosen domains, record on the
   rest*, or *Act on every domain*.
3. Save, then add rules on the ruleset's page with **Add rule**. A rule that
   blocks or challenges starts with **Mode** set to **Shadow**, so it only
   records. The form's estimate button counts what it would have matched in the
   last 24 hours.
4. Watch the domains' **Security events**, then choose **Enforce** on the rule's
   row. The window shows how many domains it acts on.

To enforce at once during an attack, set **Mode** to **Enforce** in the form and
type the ruleset's name in the field under it that asks for it. A ruleset whose
**Rollout** is *Record only* records every rule, so a new rule there starts with
**Mode** *Enforce* and acts once you change the rollout.

**Mode** and **Rollout** are two switches. **Mode** belongs to one rule.
**Rollout** belongs to the whole ruleset. A rule blocks or challenges only when
both allow it, and its **State** in the list shows the result:

| State | What the rule does now |
| --- | --- |
| *Enforcing* | It blocks or challenges. "On the chosen domains" under it means it acts there and records on the rest |
| *Shadow* | Its own **Mode** is **Shadow**: it records and lets the request through, at every rollout |
| *Record only* | Its **Mode** is **Enforce**, but the ruleset's **Rollout** holds it back |
| *Enabled* | A log, allow, or skip rule. It never stops a request, so it has no **Mode** |
| *Ended*, *Disabled* | It does nothing: its end time passed, or the rule or its ruleset is off |

For example, a block rule for `/wp-login.php` with **Mode** *Enforce* in a
ruleset with **Rollout** *Record only* reads *Record only*. No visitor is
blocked until you change the rollout.

**Earlier values** at the top of the ruleset's page returns the ruleset and its
rules to how they were before a change. If that would block requests that are
not blocked now, type the ruleset's name in **Name**.

Each change starts an operation that rebuilds the edge configuration of every
domain it reaches, in batches on the bulk lane. Watch it under **Operations**,
and the effect on the domains' **Security events**. Domain owners see the names
of the rulesets that apply to them. Details:
[Platform rulesets](../../guides/security.md#platform-rulesets).

## Security updates

**Where:** **Security and access → Security updates**, at
`/admin/security-updates`.
**Who:** administrators.

<Screenshot name="admin-security-updates" alt="The Security updates page with Running now, the latest security patch install, Newest upstream releases, and the list of update requests." caption="Security updates. The panel records a request; an operator deploys it with Fleet." />

Use it to ask for an update of the managed WAF rules or the upload scanner.

1. Read **Running now**: what the fleet reports for the WAF rules, the scanner,
   and the virus signatures.
2. Read **Security patches**: the latest security patch install Fleet reported,
   with the **Patch release**, the **Result** (*Installed*, *Rolled back*,
   *Not installed*, or *Refused*, with the reason under it), whether it was
   **Started** by the automatic schedule or by an operator, and when it
   **Finished**. Before the first report it says "Fleet has not reported a
   security patch install." **Platform release** under **Running now** keeps
   showing the base version (for example v2.7.0 while v2.7.1 runs), because a
   security patch does not change the version file.
3. Read **Newest upstream releases**, as Fleet last found them.
4. Choose **Request update**, pick the component, and add a note for the
   operator.
5. The operator deploys it with Fleet. The request's **Status** and **Outcome**
   change when Fleet reports back.

The panel never deploys anything: it has no access to hosts, containers, or
signing keys. A waiting request can be cancelled. Details:
[Security updates](../../operations/security-updates.md) and
[Automated security patches](../../operations/security-patches.md).

## API tokens

**Where:** **Security and access → API tokens**, at `/admin/tokens`.
**Who:** administrators, for their own tokens.

<Screenshot name="admin-api-tokens" alt="The administrator API tokens page with the token form and the list of the administrator's tokens." caption="An administrator's API tokens. The value is shown once." />

The page works like the [domain user's](../domain-user/account.md#api-tokens).
An administrator's full-access token can call the administrator API
(`/api/admin/...`). A token limited to some domains cannot, even for an
administrator. Tokens last 90 days by default and at most 365; give each
integration its own token with the narrowest access that works. Under
**Allowed networks** you can limit a token to addresses or networks; the list
then shows **From** with them. A full-access token may ask you to confirm it is
you. No token can be created while changes are frozen. Details: [API tokens](../../guides/users-and-access.md#api-tokens).
**API reference**, at the top of the page, opens the
[API reference](../../reference/api/explorer.md), where the administrator
operations are grouped under **Administrator**.

## Audit logs

**Where:** **Security and access → Audit logs**, at `/admin/audit-logs`.
**Who:** administrators.

<Screenshot name="admin-audit-logs" alt="The Audit logs list with time, event, subject, and actor." caption="Audit logs. Every sign-in, change, and administrator action, newest first." />

Each row records the **Time**, the **Event** in words (such as *Domain created*
or *Login as user started*), the **Subject** it concerns by name (a domain
name, a DNS record name, a user's name), and the **Actor**. *Platform* as the actor means the platform made the change on its
own. **IP address** is hidden by default; turn it on from the column menu. A
subject that no longer exists shows its ID and *removed*.

Choose a row, or its **Details** button, to open the details sheet:

- **Who**: the actor's email address and name, and the IP address.
- **Subject**: its kind, name, and ID.
- **Details**: every value the event recorded, such as the revision, the
  reason, or what changed, with domain and user IDs replaced by their names.
  Values that look like credentials show *Hidden*. A change made while logged in
  as another user names the **Acting administrator**.
- **Record**: the audit record's ID and its **Chain position**, or *Waiting to
  be chained* for a moment after it is written.

The line under the title says how many entries are chained. If it says the chain
is broken, follow [Audit chain broken](../../operations/runbooks.md#audit-chain-broken).

Search by actor, or by event words such as `rule created`, to answer "who
changed this, and when?". The audit log is read-only. Grafana's
[Access and audit](../../reference/grafana/access-audit.md) dashboard charts the
same records over time.
