---
title: Settings screens
description: Platform settings, Assistant settings, platform notification channels, and First-run setup in the admin panel.
pageClass: cdnf-wide
---

# Settings screens

The **Settings** group of the admin menu holds the settings that apply to the
whole platform. Every change is checked against its limits, saved in the
control database, and written to the audit log.

For example, you want alerts in your own chat service: you add a notification channel here once, for the whole platform.

## Platform settings

**Where:** **Settings → Platform settings**, at `/admin/platform-settings`.
**Who:** administrators.

<Screenshot name="admin-platform-settings" alt="The Platform settings page with its groups of typed fields, each with its default shown beside it." caption="Platform settings. Each field shows its default and refuses a value outside its limits." />

The page lists its groups on the left (**Setting categories**): Display,
Operations and recovery, Telemetry retention and privacy, Certificates, Observability links,
Domain monitoring, DNS lifecycle, Configuration history, Notifications, DNS
records, Request logs, Investigate, Internet Intelligence, Public threat lists, Log push, Account limits, Account protection, API rate limits, Edge runtime, Change log, Purge log, Origin destination safety,
Active origin monitoring, Verified crawlers, Virtual patches, Origin pools (LB), Public response headers, and Proxy defaults. **Search
settings** finds a field by name.

1. Change the fields you need. A value outside its limits is refused, with the
   allowed range under the field.
2. Choose **Save changes** at the bottom. It stays disabled until you change
   something, and it saves every group you changed at once.
3. Check that it took effect:
   - **Edge runtime**, **Origin destination safety**, **Origin pools (LB)**,
     **Proxy defaults**, and **Public response headers** start one platform-wide edge reconcile. Follow it under **Operations**; it is done
     when it succeeds and the domains' **Latest change** cards are *Live*.
   - Every other group applies to the next request or the next scheduled run.
     Nothing is rewritten.

**Origin pools (LB)** lets domains spread a hostname over several origins, as a load balancer does. See
[origin pools](../../guides/proxy-and-origins.md#origin-pools).
It starts on in a new installation. After an upgrade, turn on **Offer origin pools (LB)** and choose **Save changes**. It took effect when the reconcile
under **Operations** succeeds and domains show an **Origin pools (LB)** tab.

**Earlier values** at the top of the page lists what each group held before a
change, shows what returning would change, and returns to it. See
[Going back](../../operations/safeguards.md#going-back).

**Account protection** decides what a stolen password, session, or token can do:
required two-factor sign-in, confirming again before dangerous actions, whether
tokens may run them, how long backups are protected, and whether audit entries
are copied to the logs. In a new installation only that copy is on. You cannot require two-factor
sign-in while you have none: the field says so and nothing is saved. See
[Account protection](../../guides/account-protection.md).

**Freeze changes**, at the top of the page, stops every change to what the
platform serves while you examine an incident.

1. Choose **Freeze changes**, enter the **Reason**, and confirm.
2. It took effect when both panels show the banner **Changes are frozen**.
3. When you are done, choose **Lift freeze**. It asks you to confirm it is you.
   A freeze set on the control host is lifted there.

**Verified crawlers** lets domains admit real search and AI crawlers past the challenge. It starts on in a new installation. After an upgrade:

1. Turn on **Verify crawlers** and choose **Save changes**.
2. It took effect when **Address lists** in the same group shows a network count and a read time for each crawler. This takes up
   to a few minutes; reload the page.
3. A line that ends in **Last try refused** names why, and the earlier list is kept.

<Screenshot name="admin-settings-crawlers" alt="The Verified crawlers settings group with the Verify crawlers switch on and the address lists below it, in the seeded test stack." caption="Verified crawlers. The address lists show only while the feature is on." />

See [Verified crawlers](../../guides/security.md#verified-crawlers) and the
[settings reference](../../reference/platform-settings.md#verified-crawlers).

**Virtual patches** lets domains run narrow rules against known vulnerabilities. It starts on in a new installation. After an upgrade:

1. Turn on **Offer virtual patches** and choose **Save changes**.
2. It took effect when a domain's **Protection** card offers **Set up** on the **Virtual patches** row.
3. Turning it off stops every patch once the edges have the new configuration, within about a minute.

See [Virtual patches](../../guides/security.md#virtual-patches).

**Public threat lists** labels [Investigate](../../guides/investigate.md#public-threat-lists) results, and can let domains act on
visitors from known bad networks. In a new installation only the Tor list is on.

1. Turn on **Spamhaus DROP** and **Let domains act on listed networks**, and choose **Save changes**.
2. It took effect when a domain's **Protection** card offers **Set up** on the **Listed networks** row.
3. Turning **Let domains act on listed networks** off stops every such action within a few minutes. Domains keep their choice.

See [Listed networks](../../guides/security.md#listed-networks).

**Account limits** caps what one domain user or one domain can hold: domains
per user, DNS records, proxied records, firewall rules, and request rules per
domain, and API writes to one domain each minute. A lowered cap keeps what a
domain already has and refuses only new items. **Requests per second per domain and cell** is the highest request limit
a domain with the **Advanced** security profile may choose. Raise it before you give a busy site more room; see
[Security profile and limits](../../guides/security.md#profiles).

**Change log** holds **Recompile chunk (domains)**: how many domains one job writes to the
[change log](../../architecture/change-log.md) at a time when the record format changes. It is 1,000 by default and
accepts 500 to 2,000. Saving it changes no runtime state, and a recompile that is already running keeps its plan.

It also holds two switches, both off by default. **Write full snapshots** writes a signed
[full snapshot](../../architecture/change-log.md#full-snapshots) every 6 hours and after many changes, which new and
far-behind hosts start from. **Remove old change log entries** keeps the last 3 revisions of each object and
[removes older history](../../architecture/change-log.md#retention) that no host needs; it needs snapshots. Turn it on
only after every edge agent and hub runs a release that loads snapshots.

**Purge log** holds **Deliver purges on the log**, off by default, and **Purges per response**, 1,000 by default
and accepting 100 to 5,000. With the switch on, edges that have purge markers turned on read purges from the
[purge log](../../architecture/change-log.md#the-purge-log) instead of receiving a task each. See
[Purge on the log](../../operations/runtime-generations.md#purge-on-the-log) before you turn it on. Turning it off
returns every edge to tasks.

**Certificates** holds the managed certificate tunables: the certificate
authority contact email, new orders per hour, the renewal window, the DNS
challenge lifetime and TTL, the spread of first orders, and the expiry warning.
Managed issuance stays off while the contact email is empty. A change applies to
the next order, renewal run or health check, and certificates already issued
are kept. The GeoIP database stale threshold is under **Telemetry retention and
privacy**.

Some settings switch whole screens on or off for domain users: **Request logs**
shows the **Request logs** page, **Log push** shows the **Log push** tab, its
OpenTelemetry switch adds that destination type there, and
domain-user channels under **Notifications** show the **Notifications** page.
**Investigate** shows the **Investigate** page in both panels, and **Public
threat lists** labels its results. See [Investigate](../../guides/investigate.md).
**Internet Intelligence** adds the **Internet** group to the admin menu. See
[Internet screens](internet.md).
Every field, its default, its limits, and its effect:
[Platform settings reference](../../reference/platform-settings.md).

**DNS records** holds **Wildcard records**, on in a new installation and off after an upgrade. While it is on, users can
add names such as `*.example.com`, which answer every name below that point that
has no record of its own. A proxied wildcard also needs every enabled edge to run a
release that serves it. Turning it off refuses new and changed wildcard records.
The existing ones keep serving. See
[Wildcard records](../../reference/dns-records.md#wildcard-records).

## Optional features

**Where:** **Settings → Optional features**, at `/admin/optional-features`.
**Who:** administrators.

<Screenshot name="admin-optional-features" alt="The Optional features page with one line for each feature: its name, what it can do, and whether it is on, and one feature opened to show its facts." caption="Optional features. Choose a line to see what the feature needs and why it starts on or off." />

The page lists every optional feature in two parts: **For the whole platform**,
with *On* or *Off* as it is now, and **For each domain**, with the default of a
new domain. The words beside the name say what a feature can do: *Passive*,
*Changes requests*, *Contacts outside*, or *Changes operations*.

1. Choose a feature to open **What it does**, **Needs**, **Cost**, and
   **Default**, with the reason for the default.
2. Choose the link under **Where** to go to the setting. The page itself changes
   nothing.

For example, before you turn on **Verify crawlers** you read here that the control
node needs outbound HTTPS. The same list, to read without the panel:
[Optional features](../../reference/optional-features.md).

## Assistant settings

**Where:** **Settings → Assistant settings**, at `/admin/assistant-settings`.
**Who:** administrators.

<Screenshot name="admin-assistant-settings" alt="The Assistant settings page with the endpoint, model, private address, API key, enable switches, and Test saved connection." caption="Assistant settings. The assistant stays off until a connection test passes and you enable it." />

1. Enter the **Endpoint URL** of an OpenAI-compatible service and the **Model**.
   For a private service, add its address in **Private IP address**.
2. Enter the **API key** and choose **Save changes**.
3. Choose **Test saved connection** and wait for **Connection verified**.
4. Turn on **Enable assistant**, then **Allow administrators**, **Allow domain
   users**, or both. A public endpoint also needs **Allow the public endpoint to
   process assistant context**. Save.

The **Assistant** menu entry appears for the roles you allowed. Changing the
endpoint stops the assistant answering until the new one passes the test. CDNFoundry ships no
model. What is sent and how much it may use:
[Assistant](../../guides/assistant.md#turn-it-on).

## Notifications

**Where:** **Settings → Notifications**, at `/admin/notifications`.
**Who:** administrators.

<Screenshot name="admin-notifications" alt="The administrator Notifications page with the form to add a Telegram, Discord, Slack, or webhook channel and the list of platform channels." caption="Platform channels receive every alert and every domain event." />

A platform channel receives every Alertmanager alert and every domain event for
all domains. Administrators can also add a generic **Webhook**; copy its signing secret
from the channel to check the messages. Add a channel, choose **Send test**, and check the message
arrives. Domain users add their own channels for their own domains when the
platform allows it. Details: [Notifications](../../guides/notifications.md).

## First-run setup

**Where:** **Settings → First-run setup**, at `/admin/first-run-setup`.
**Who:** the first administrator, on a fresh install only.

The page is offered while the platform is untouched: one user, no domains, no
edges, and nothing changed. It walks through the first settings, each with its
default beside it. Finishing or skipping it, or any other change to the system,
removes it from the menu for good; every setting stays editable under
**Platform settings**.

This handbook has no screenshot of it: the test stack the screenshots come from
already holds domains and edges, so the page is never offered there. See
[Installation](../../getting-started/installation.md).
