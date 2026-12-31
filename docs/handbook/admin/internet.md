---
title: Internet screens
description: The six Internet Intelligence screens of the admin panel, from the overview of the watched targets to a single measurement.
pageClass: cdnf-wide
---

# Internet screens

The **Internet** group of the admin menu shows how the addresses you watch are reached from your edges and routed
on the Internet.

For example, one address does not answer from Singapore, and you look here to see whether the server or the way to it is
the problem.

**Who:** administrators, when **Internet Intelligence is available** is on in Platform settings. A new installation starts with it on; an upgrade leaves it off. What the
checks, words and rules mean, and how to turn it on: [Internet Intelligence](../../guides/internet-intelligence.md).

## Internet overview

**Where:** **Internet → Internet overview**, at `/admin/internet`.

<Screenshot name="admin-internet-overview" alt="The Internet overview with five totals, the open incidents with their likely cause, and how each target is reached from the edges, in the seeded test stack." caption="Internet overview. Open incidents first, then every measured target." />

- The top row counts open incidents, targets that answer everywhere, watched targets, edges that measure, and the
  questions asked to public sources today.
- **Open incidents** names the likely cause and the confidence. Select one to open its target.
- **Reached from the edges** has one line for each measured target. **Not known** means that there is no recent result, not that the
  target is down.
- **Routed on the Internet** shows what RIPE RIS and RouteViews see. It appears when public sources are on.
- **Edges that measure** lists the edges that can be asked, and over which address family.

The page reads stored results and refreshes every 30 seconds.

## Look up and measure

**Where:** **Internet → Look up and measure**, at `/admin/internet-lookup`.

<Screenshot name="admin-internet-lookup" alt="Look up and measure with the results of the edges for one address and its registry entry, in the seeded test stack." caption="Look up and measure. One address, measured now and looked up." />

1. Enter a host name, an address, a network or an AS number.
2. Choose the checks, the protocol and the port, then **Measure**. It works for host names and addresses, and takes up to two minutes.
3. Choose **Look up** for the registry entry and the public routing. The button is shown when
   **Read public routing and registry data** is on.
4. **Details** beside a result shows every number and the whole path.

A private or reserved address, or a name of the platform, is refused with the reason. Nothing is added to the watched
targets.

## Watched targets

**Where:** **Internet → Watched targets**, at `/admin/internet-targets`.

1. Choose **Watch a target** and fill in **What to watch**. See
   [Watch a target](../../guides/internet-intelligence.md#watch-a-target).
2. Choose **Watch target**. It worked when the target is in the list as **Watched**.
3. Select a target to open it.

<Screenshot name="admin-internet-target" alt="The page of one watched target with its settings and the state of each data source, and tabs for its measurements, routing, routing changes and incidents, in the seeded test stack." caption="One watched target." />

- **Where the data comes from** says for the edges, RIPE RIS and RouteViews whether they work, and when they last answered.
- The tabs **Measurements**, **Routing**, **Routing changes** and **Incidents** hold only this target's rows.
- **Measure now** starts a round at once. For a network or an AS number the button is **Read routing now**, and
  is shown when public sources are on.
- **Edit** changes the checks, the interval, the expected origin AS numbers and the notifications. To stop for a
  while, turn off **Watch this target**: the history stays.
- **Delete** also deletes the measurements, routes and incidents of the target.

Adding, changing and deleting a target are written to the audit log.

## Network incidents

**Where:** **Internet → Network incidents**, at `/admin/internet-incidents`.

<Screenshot name="admin-internet-incident" alt="The details of one incident with what was measured, the likely cause and the evidence as separate parts, in the seeded test stack." caption="An incident. What was measured and the likely cause are separate." />

1. Filter by status or **Problem**.
2. Choose **Details**. **What was measured** lists facts, **Likely cause** is a conclusion that can be wrong, and
   **Confidence** says how many places agree.

An incident ends by itself when new results show that the problem is over.
See [Incidents](../../guides/internet-intelligence.md#incidents).

## Measurements

**Where:** **Internet → Measurements**, at `/admin/internet-measurements`.

Every result of every edge, newest first, with its latency and ping loss. Filter by **Address family** or **Result**, and
choose **Details** for all checks and the path. A missing answer of an edge is listed with its reason and does not
count against the target.

## Routing changes

**Where:** **Internet → Routing changes**, at `/admin/internet-routing-changes`.

What each public collection saw change between two readings. Filter by **Seen by** or **Change**, and choose
**Details** for the values before and after. The two collections are compared only with themselves.
