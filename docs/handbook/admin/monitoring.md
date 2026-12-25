---
title: Monitoring screens
description: Traffic analytics, Request logs across every domain, and Live operational logs in the admin panel, and when to use Grafana instead.
pageClass: cdnf-wide
---

# Monitoring screens

The **Monitoring** group of the admin menu shows traffic and logs across every
domain. These screens read the analytics database; when it is unavailable they
say so and every other screen keeps working. For history, alerts, and the
platform's own health over time, use [Grafana](../grafana.md).

For example, errors rise across several domains, and you look here to see whether they share an edge or a status code.

## Traffic analytics

**Where:** **Monitoring → Traffic analytics**, at `/admin/telemetry`.
**Who:** administrators.

<Screenshot name="admin-telemetry" alt="The Traffic analytics page in the admin panel with the range and filters, the summary, and the traffic, DNS, compression, and usage sections." caption="Traffic analytics: the platform-wide view of the charts a domain user sees for one domain." />

1. Under **Filters**, pick the **Time range** (**1 hour**, **6 hours**,
   **24 hours**, or **7 days**), a **Domain**, an **Edge**, and an **HTTP
   status** family, then choose **Apply filters**. Each Overview KPI opens this
   page with the same range and filters.
2. Read **Telemetry status** first: whether ClickHouse and the Vector metrics
   answer (*ClickHouse available*, *Some analytics unavailable*, or *ClickHouse
   unavailable*), how far usage is finalized, and whether the range still
   includes the live window. Then the summary, response time, **Global traffic**, **Global
   DNS**, **Compression savings**, **Recent logs**, **Vector buffer and
   delivery**, and **Finalized usage**.
3. **Global usage CSV** under **Finalized usage** downloads the stored usage
   totals.

**Compression savings** shows the hourly totals of the selected range when no
domain is chosen, and the latest hours of one domain's events when you choose a domain.
The path and event-level tables of **Cache and origin** and **Response time** read one
domain, so with **Domain** empty they say to select one.

The **Response time** card works as it does for a domain user, across every domain
or the one chosen in **Domain**, with one more breakdown, **Edges**, and the
**Edge** filter applied. Its bar, **Cache** filter, and eight timings are described
in [Analytics and request logs](../domain-user/analytics-and-logs.md#response-time).

Each section reports its own failure, so one failed query leaves the others on
screen.

**Rebuild usage** recomputes the stored usage totals for complete UTC hours
between **From** and **To** (the last hour by default), for every domain or one
(**Domain (optional)**). It asks for confirmation, then queues an operation and
names it in a message; serving is not affected. Use it after a gap in usage,
then follow the operation under **Operations** and check the usage section and
the Grafana [Usage and billing](../../reference/grafana/usage-billing.md)
dashboard. Details: [Analytics](../../guides/analytics.md#usage-rollups)
and [Usage is stale](../../troubleshooting/telemetry.md#usage-is-stale).

## Request logs

**Where:** **Monitoring → Request logs**, at `/admin/logs`.
**Who:** administrators, when request logs are on in Platform settings.

<Screenshot name="admin-request-logs" alt="The administrator Request logs page with All domains selected, the outcomes chart, and the table of requests." caption="Request logs as an administrator: every domain, and the edge, cell, PoP, and region of each request." />

It is the same page domain users have, described in
[Request logs](../domain-user/analytics-and-logs.md#request-logs), with two
differences: **Domain** can stay on **All domains**, and administrators also see
and filter by the domain ID, edge, cell, PoP, and region. Over all domains, a
very large 24-hour window can reach the query row limit; narrow it.

## Investigate

**Where:** **Monitoring → Investigate**, at `/admin/investigate`.
**Who:** administrators, when **Investigate** is on in Platform settings.

The page opens with the last 24 hours of all domains: requests, blocked and challenged
against the day before, and the client networks, hostnames, AS numbers and rules with the most
refused requests. Select a value to search for it, or select a rule to open the **Firewall** tab of
its domain. **Listed** marks a network that is on a public threat list.

<Screenshot name="admin-investigate-summary" alt="The Investigate page in the admin panel before a search, with three totals and four tables of the last 24 hours, in the seeded test stack." caption="Investigate before a search. Each value starts its own search." />

<Screenshot name="admin-investigate" alt="The Investigate page in the admin panel with the report for one address, in the seeded test stack." caption="Investigate. One search, one report about the value." />

1. Select a value in the summary, or type an address, network, AS number, domain, URL
   or request ID, pick the time range, and choose **Search**.
2. Read the report: where the address is from, its traffic by domain, country,
   network, address and path, DNS queries, security decisions, matching rules,
   IP lists, shared reputation, public threat lists and recent requests.
3. **Block**, **Challenge** or **Add to IP list** changes one domain that you pick.
4. For a domain or URL, **Look up** reads DNS, registration and certificate details.

You can see that a change took effect from the message on the page and from the
rule or list on the domain's **Security** tab. A search for a single address is
written to the audit log. Details: [Investigate](../../guides/investigate.md).

## Live operational logs

**Where:** **Monitoring → Live operational logs**. It opens Grafana's Explore
on the platform's log store, in a new tab.
**Who:** administrators, when a Grafana Explore address is set, either under
**Platform settings → Observability links** or by the deployment
(`GRAFANA_EXPLORE_URL`). Otherwise the entry is not shown.

Use it for the services' own logs (control plane, workers, edge agents), not
customer requests. You need a Grafana account as well; see
[Using Grafana](../grafana.md). The Grafana
[Logs explorer](../../reference/grafana/logs-explorer.md) dashboard offers the
same logs with ready filters.
