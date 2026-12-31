---
title: Analytics and request logs
description: The Analytics and logs page and the Request logs page of the domain panel. What each shows, how to narrow it, and what an empty or unavailable view means.
pageClass: cdnf-wide
---

# Analytics and request logs

Both pages read the traffic records the edges store in the platform's analytics
database, never your origin. They show only the domains you may see.

For example, a visitor reports an error page this morning: the request log shows that request's status and whether your origin answered.

## Analytics

**Where:** menu **Observe → Analytics and logs**, at `/app/analytics`.
**Who:** every domain user.

<Screenshot name="app-analytics" alt="The Analytics page with the time range, the domains filter, the compare switch, the summary, and the requests and bandwidth chart." caption="Analytics. With no domain chosen, it adds up every domain assigned to you." />

The page title is **Analytics**; the menu entry is **Analytics and logs**.

1. Pick a **Time range**: **Last 24 hours** (the default), **Last 7 days**,
   **Last 30 days**, or **Custom dates**. Custom dates show **From** and **To**;
   a custom range can reach back 399 days and span at most 90 days. Totals
   count every whole UTC hour the range touches, as the line under
   **Time range** says.
2. Leave **Domains** on **All domains** to add up every domain assigned to you,
   or pick up to 5,000 of them.
3. Leave **Compare previous period** on to see each total beside the same length
   of time just before the chosen range.
4. Read the summary, then the parts below it: **Requests and bandwidth**,
   **Responses by status**, response time, **Domains**, the breakdowns
   (status codes, countries, hostnames, paths), **Cache and origin**, the
   security breakdowns, **Recent events**, and **Finalized usage**.
5. Choose a row in a status, country, hostname, or path breakdown to filter the
   whole page by it. Each filter becomes a chip above the summary; remove a
   chip, or choose **Clear all**, to undo it.
6. Choose a point on the traffic chart to narrow the range to that hour or day.
   The range then reads **Selected period**.

The **Paths** tab, and the path and user agent tabs of the security breakdowns, show
the requests of one domain. With more than one domain in **Domains** they say
**Paths are read for one domain at a time. Select one domain to see them.** Pick a
single domain to see them. The request details behind paths are kept for 7 days, so
for an older range the **Paths** tab of **Response time** says so and asks for a newer one. Your other
choices, such as the timing and the cache filter, stay as they are.

Not every part of the page can follow every filter. A part that cannot says so,
for example **Not narrowed by the path filter**, instead of showing unfiltered
numbers as filtered.

### Response time

**Where:** the **Response time** card on **Analytics**.
**Who:** every domain user, for the domains assigned to them.

<Screenshot name="app-response-time" alt="The Response time card with the median split bar, the Cache filter set to MISS, the table of timings in four groups, and the breakdown tabs." caption="Response time with the Cache filter on MISS." :width="1108" :height="1285" />

The card shows how long requests took, split into the CDN's own time, the
origin's time, and the time to deliver the response. The time covers the
filters at the top of the page.

1. Read the bar under **Cache**. It splits the median request into **Edge
   processing**, **Origin TTFB**, and **Content transfer**. Medians do not add up
   exactly, so read the bar as proportions.
2. Read the table. Its rows are in four groups: **Overview** (**Total time**,
   **TTFB**), **CDN** (**Edge processing**, **WAF**), **Origin** (**Origin
   connect**, **Origin TTFB**, **Origin response**), and **Delivery**
   (**Content transfer**). Hover a timing or a column title for what it means.
3. Set **Cache** to **HIT** or **MISS** to limit the bar, the table, and the
   breakdown to those requests. **All** is the default.
4. Pick **Hostnames**, **Paths**, or **Countries**, and choose a timing in the
   list under the table to rank and measure the groups by it. **Show more** lists
   up to 100 groups.

A timing nobody was measured on reads **No requests measured**, for example
**Origin connect** with **Cache** on **HIT**. A time under one millisecond reads
**under 1 ms**. **Paths** covers the last 24 hours of the range and needs one
domain. If the analytics database is unavailable, the card says **Response times
could not be loaded. Serving is not affected.** The timings, what each includes,
and their limits are in [Analytics](../../guides/analytics.md#response-time).

**Empty or unavailable:**

- No domain assigned to you yet: the summary reads **Nothing to show**.
- A period with no traffic shows zeros, and comparisons read **No comparable
  baseline** rather than an invented percentage.
- When the analytics database is unavailable, each part that needs it says
  **Analytics unavailable**. The rest of the panel, and your sites, keep working.
  Try again later.

Full description of every chart and the API: [Analytics](../../guides/analytics.md#domain-analytics).

## Request logs

**Where:** menu **Observe → Request logs**, at `/app/logs`.
**Who:** every domain user, when the platform turns request logs on. Without it
the menu entry is not shown.

<Screenshot name="app-request-logs" alt="The Request logs page with the time range, domain, filters, the outcomes chart, and the table of requests, newest first." caption="Request logs. Choose a bar in the outcomes chart to narrow the window to it." />

1. Choose a **Time range**: the last 15 minutes, hour, 6 hours, or 24 hours, or
   **Custom times**. One query covers at most 24 hours; requests are kept for 7
   days.
2. Pick a **Domain**, or keep all your domains.
3. Choose **Add filter**, then a field, an operator, and a value. All filters
   must match; you can add up to 10.
4. Read the **Outcomes** chart. Every request is in exactly one group: *Served
   from cache*, *Served by origin*, *Blocked*, or *Answered by the edge*.
5. Choose a row to see every stored field of that request. **Older** and
   **Newer** move 50 requests at a time.
6. Choose **Export**, pick the **Format** (**CSV** or **NDJSON**), and choose
   **Start export**. It exports the window and filters on the page, up to
   100,000 requests and about 64 MiB. The file appears under **Exports**, first
   as *Waiting*, then *Writing*, then with **Download** when it is ready. A file
   that reached a limit says which one, for example *stopped at the 100,000
   request limit*. Files are kept for 24 hours.

Client addresses are masked to a network, and a filter cannot uncover the
hidden part. The window ends when you opened the page; **Refresh** moves it to
now. When a domain in view keeps a sample of its rows, a line above the table
says **Request rows are sampled**; see
[Which requests are kept](../../guides/logs.md#which-requests-are-kept). There is no live mode: to receive requests as they happen, use
[log push](domain-tabs.md#log-push).

Filters, limits, and exports in detail: [Request logs](../../guides/logs.md).

## Investigate

**Where:** **Observe → Investigate**, at `/app/investigate`.
**Who:** domain users, when the platform enables Investigate. You see only your
own domains, and client addresses are masked.

The page opens with the last 24 hours of your domains: requests, blocked and challenged
against the day before, and the client networks, hostnames, AS numbers and rules with the most
refused requests. On a quiet day it says that nothing was blocked and offers three example
searches.

<Screenshot name="app-investigate-summary" alt="The Investigate page in the domain panel before a search, with three totals and four tables of the last 24 hours, in the seeded test stack." caption="Investigate before a search. Each value starts its own search." />

<Screenshot name="app-investigate" alt="The Investigate page in the domain panel with the report for a masked network, in the seeded test stack." caption="Investigate. A single address is widened to its network, and the page says so." />

1. Select a value in the summary, or type an address, network, AS number, domain, URL
   or request ID, pick the time range, and choose **Search**. If you type one address, the whole masked network
   is searched and the page says so.
2. Read the report. Parts that the analytics store cannot answer say that they are
   unavailable.
3. To act, choose **Block**, **Challenge** or **Add to IP list**, pick one of your
   verified domains, and confirm. The rule or list entry appears on the domain's
   **Security** tab.
4. For a domain or URL, **Look up**, when the platform allows it, reads DNS,
   registration and certificate details. Only the domain name is sent.

Details: [Investigate](../../guides/investigate.md).
