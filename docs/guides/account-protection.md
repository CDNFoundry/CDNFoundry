---
title: Account protection
description: What limits the damage of one stolen password, session or API token, from two-factor sign-in to protected backups and the freeze.
---

# Account protection

Account protection limits what someone can do with one stolen password, browser
session, or API token.

The problem it solves: an administrator leaves a signed-in browser on a train. A
stranger opens the panel and starts deleting users, edges, and backups. With
account protection on, each of those asks for the password or a two-factor code
first, and the stranger has neither. The backups of the last 14 days cannot be
deleted at all. You then freeze every change from the control host, shut the
account, and look at the audit log. Visitors notice nothing: traffic, DNS, and
certificate renewal continue.

If a protection cannot read what it needs, for example the database is not
reachable, the dangerous action is refused. Nothing is changed. You can always
get back in from the control host.

Use it on every platform that serves real sites. A test installation with one
administrator and no data worth keeping does not need it.

**Everything on this page is off until an administrator turns it on.** After an
upgrade, existing sign-ins and API tokens work as before. The audit chain and
the freeze need no setting.

## Turn it on

Open **Settings → Platform settings → Account protection**.

1. Set up two-factor sign-in on your own account first: the account menu, then
   **Profile**.
2. Turn on **Require two-factor sign-in for administrators**.
3. Turn on **Ask again before dangerous actions**.
4. Set **Backup protection (days)**, for example 14.
5. Turn on **Copy audit entries to the operational logs**.
6. Decide whether **API tokens may run dangerous actions**. Turn it off if no
   integration deletes users, edges, or backups.
7. Choose **Save changes**.

Each field, its default, and its limits:
[Platform settings reference](../reference/platform-settings.md#account-protection).

## Two-factor sign-in

With the requirement on, an administrator without two-factor sign-in is sent to
the setup page before any admin screen opens. A browser session of that account
cannot use the API either, apart from its own account (`/api/me`) and signing
out. `POST /api/auth/login` answers `two_factor_setup_required`.

An API token that existed before keeps working. Revoke and recreate it if you do
not trust it.

You cannot turn the requirement on while you have no second factor yourself, so
it cannot lock everyone out. While an administrator has none, the dashboard shows
it under the **Account protection** health component.

**A lost phone:** use a recovery code. Without one, run this on the control host:

```sh
docker compose --env-file .env.prod -f compose.prod.yml exec core \
  php artisan cdnf:admin:recover admin@example.com --reset-two-factor
```

It removes the second factor and revokes every API token of that account. If
that was the only administrator and the requirement is on, the next sign-in asks
to set up a new one. `--password` sets a new password, `--disable` shuts the
account, and `--allow-password-only` turns the requirement off. All options:
[CLI commands](../operations/cli-commands.md#account-protection).

## Confirm it is you

With **Ask again before dangerous actions** on, these need your password or a
two-factor code entered within the last **A confirmation lasts (minutes)**
(10 by default):

- overriding a [safeguard](../operations/safeguards.md) by typing a name
- deleting a user, an edge, or a backup
- creating a full-access API token as an administrator
- changing **Account protection** settings or **Sign-in attempts per minute**

In the panel, the action answers **Confirm it is you**. Choose **Confirm**, enter
the password or code, and run the action again. A sign-in with your password
counts as a confirmation.

In the API, send the password or code first. The confirmation belongs to the
token or session that sent it:

```sh
curl -X POST https://panel.example.com/api/me/confirm \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"secret": "123456"}'
```

Five wrong entries stop further tries for one minute. A recovery code works and
is used up. An authenticator code also works once: one already used to sign in is
refused here, so wait for the next code.

Creating or promoting an administrator, and setting another administrator's
password, do not ask today.

## API tokens

Every token has an end date: 90 days unless you choose another, at most 365.
Under **Allowed networks** you can limit a token to addresses or networks, IPv4
or IPv6, at most 16. From anywhere else the token is refused as if it did not
exist. In the API, send `allowed_networks`:

```json
{ "name": "deploy", "allowed_networks": ["192.0.2.0/24", "2001:db8::/32"] }
```

The platform judges the address after its trusted proxies. A client inside a
network listed in `TRUSTED_PROXIES` can state any address, so keep that list to
your proxies if token networks matter.

With **API tokens may run dangerous actions** off, a token gets
`token_action_closed` for every action in the list above.

## Protected backups

A backup younger than **Backup protection (days)** cannot be deleted from the
panel or the API, and pruning keeps it. The control host is not restricted, and
an administrator can lower the number (that is recorded and raises an alert). For
storage that refuses deletion whoever asks, see
[object lock](../operations/backup-and-recovery.md#object-lock).

## The audit chain

Each audit entry carries a hash of itself and of the entry before it, made with a
key derived from the application key. Changing or removing an entry breaks the
chain. The platform checks 5,000 entries each minute, so it finds a change in a
new log within minutes and in a long one after a full pass. Someone who holds both the
database and the application key can rewrite the chain. Only a copy kept outside
shows that.

Turn on **Copy audit entries to the operational logs** to keep such a copy. Each
entry goes to the application log with its action, account ID, subject, time, and
hash, without addresses or details. The log collector sends it to Loki. It is
outside the control host only when your Loki runs on another host, and it is kept
as long as Loki keeps logs. `LOG_LEVEL` must be `info` or lower.

Check the chain yourself:

```sh
docker compose --env-file .env.prod -f compose.prod.yml exec core php artisan cdnf:audit:verify
```

It prints the head hash. `GET /api/admin/audit-logs/chain` answers the same
state. Ordinary work does not break the chain: an upgrade, audit retention,
several application nodes, and a backup restored with its own application key all
verify. An application node or a rolled back release that is older than the chain
cannot delete chained entries, so its audit pruning fails until it is upgraded.
After a restore, the copy kept outside still holds the entries written after the
backup.

## Freeze every change

A freeze stops every change to what the platform serves: domains, DNS records,
edges, users, settings, and purges, from the panels, the API, and operator
commands. Traffic, DNS, certificate renewal, running protection, scheduled
checks, and work that was already accepted continue. Scheduled deletion of audit
entries, operations, security events, old backups, and domains pauses.

While frozen you can still: sign in and out, change your own password, revoke a
token, disable an account, create a backup, export logs, and use read-only
previews. You cannot create an API token.

**Freeze from the panel:** **Settings → Platform settings → Freeze changes**,
enter a reason, and confirm. **Lift freeze** always asks for your password or
code.

**Freeze from the control host**, when you do not trust the panel:

```sh
docker compose --env-file .env.prod -f compose.prod.yml exec core php artisan cdnf:platform:freeze --reason="account taken"
docker compose --env-file .env.prod -f compose.prod.yml exec core php artisan cdnf:platform:unfreeze
```

A freeze set on the host can only be lifted on the host.

A change already running when the freeze is set can still finish. Lift the freeze
before a rollout that enrols, drains, or removes edges, and before setting up
two-factor sign-in on an account that has none.

## Alerts

Three alerts watch this: many deletions or overrides in ten minutes, a weakened
protection setting, and a broken audit chain. See the
[runbooks](../operations/runbooks.md#many-destructive-actions) and
[An administrator account was stolen](../operations/runbooks.md#stolen-administrator-account).
