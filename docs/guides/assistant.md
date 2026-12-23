---
title: Assistant
description: Turn the panel assistant on, ask it about documentation, domains, or platform health, and know what leaves the platform.
---

# Assistant

The assistant is an optional page in both panels. It answers short questions
from the installed documentation and from current figures that your account may
already see. It uses one OpenAI-compatible endpoint that an administrator
configures. CDNFoundry ships no model and has no default endpoint.

**The problem it solves:** a user wonders why `www.example.com` is slow. Instead
of searching the documentation and three screens, they ask the assistant, which
answers from the documentation and from figures that account may already see.

**When it fails:** the reply says why, and you can ask again. The panels, DNS,
and your websites do not depend on it.

**Who needs it:** turn it on if you have a model endpoint you trust and want
help inside the panel. Leave it off, which is the default, if you have none or
nothing may leave your network.

The assistant arrived in 2.4.0 and is visible on deployed platforms from 2.4.1.
It was qualified on a development stack. Production fleet qualification is still
open, so test it on your own
staging fleet before you rely on it.

## Turn it on {#turn-it-on}

**Role:** administrator. **You need:** an HTTPS endpoint that implements
`POST /chat/completions`, a model name, and an API key if the endpoint wants one.
A public endpoint always needs a key.

<div class="steps">

1. Open **Settings → Assistant settings**.
2. Enter **Endpoint URL** with its version path, such as `https://models.example.com/v1`,
   and the **Model**. For a private service, enter its RFC1918 or IPv6
   unique-local address in **Private IP address**. Leave the field blank for a
   public endpoint.
3. Enter the **API key** and choose **Save changes**.
4. Choose **Test saved connection** and wait for **Connection verified**. The
   test sends a fixed prompt and no domain data.
5. Turn on **Enable assistant** and then **Allow administrators**, **Allow domain
   users**, or both. For a public endpoint, also turn on **Allow the public
   endpoint to process assistant context**. Save.

</div>

**Expected result:** accounts with an enabled role see **Assistant**.

**If the menu item is missing,** check these in order:

- **Enable assistant** and the switch for that account's role are both on.
- A public endpoint has the sharing switch on.
- The endpoint was not changed after the last test.
- The account is not disabled, and you are not viewing the panel as another user.
- The platform runs 2.4.1 or later.

**Undo:** turn off **Enable assistant** and save. The page disappears for
everyone. To change the endpoint, model, key, or timeout, turn it off first,
save the change, test again, and turn it back on.

Request, token, and timeout limits are listed with their defaults in
[Platform settings](../reference/platform-settings.md#assistant-provider). With
the default budget of 100,000 tokens a day, each reply reserves 12,288, so the
whole platform gets about eight replies a day. A reply never offers the model a
lookup unless the lookup's result and the answer still fit in those 12,288 tokens.
Raise **Daily token budget** if more people use it.

## Ask a question {#ask}

**Role:** administrator or domain user.

<div class="steps">

1. Open **Assistant**, or choose **Ask assistant** on a domain page to
   start with that domain selected.
2. Read **Session context** on the right. Before you ask anything it shows the
   current status of the selected domain (status, certificate, origin, cache,
   security, and DNS record count), or for an administrator the published health
   of each platform service. A warning list above the conversation names anything
   that needs attention. **Origin** shows **Not checked recently** when no proxied
   record has a recent health check; that is not a fault. This panel reads the
   same figures the assistant can read, gives the same health verdict as its
   answers, and sends nothing to the model provider.
3. Choose a **Topic**. Domain topics need a **Domain**.
4. Choose one of the three suggested questions to send it at once, or type a
   question of up to 240 characters and press Enter or choose **Send question**.
   Shift+Enter adds a line.

</div>

**Expected result:** the reply shows **Reply queued**, then **Preparing reply**,
then the answer. The answer is checked in full first and then appears a few
characters at a time. It is not streamed from the model, so nothing unchecked
is ever shown. Reopening a conversation shows its replies at once, and the
reveal is skipped when your system asks for reduced motion. The assistant answers
in English.

The topic decides which figures the assistant reads. Every topic also reads the
documentation excerpts that match the question, so a how-to question gets steps
with the labels of the screen, whichever topic it was asked under. A question
about a domain reads both its settings and its traffic, so **Domain health** and
**Domain traffic** answer the same questions.

| Topic | What it can answer from | Who |
| --- | --- | --- |
| **Documentation** | Excerpts from the installed guides, reference, handbooks, and troubleshooting pages | Everyone. Your role decides which pages. |
| **Domain health** and **Domain traffic** | Verification, deployed revision, certificate expiry, cache and compression, DNS record counts and summaries, origin health, firewall rule counts by action, request rule counts by type, log push, notifications; request, DNS, cache, status code, top five countries, origin error and response time, and security totals for the last 24 complete UTC hours and the 24 before them | Anyone with access to that domain. Only the first 20 DNS records are summarized. Without ClickHouse, the reply uses partial hourly accounting totals. |
| **Platform health** | Published health categories, edge and DNS counts, pressured edges, drift, failed operations, backup status, and traffic totals across all domains for this and the previous 24 hours | Administrators only. An out-of-date health snapshot is not used. |

### How it investigates {#investigates}

A question that a figure answers, such as how many requests returned 502, gets the
figure straight from the panel's data. A question that asks why, which path, or
when goes to the model, which may read more before it answers. Over at most three
model calls, the first two may each run up to three of these read-only lookups:

| Lookup | What it reads | Who |
| --- | --- | --- |
| Domain state | The domain settings listed in the table above | Anyone with access to that domain |
| Domain traffic | The 24-hour totals listed in the table above | Anyone with access to that domain |
| Traffic by hour | Requests, 4xx and 5xx responses, cache hits, origin errors, and average origin response time for each of the last 1 to 24 complete UTC hours | Anyone with access to that domain |
| Request logs | Counts from the request logs: origin error reasons and the paths that returned 5xx, cache results and the paths that miss or bypass the cache, or status codes, countries, and the busiest paths. Path tables cover the last 1 to 6 hours | Anyone with access to that domain |
| Documentation search | Excerpts that match the model's own search words | Everyone. Your role decides which pages |
| Platform health | The published health listed in the table above | Administrators only |

A lookup sees only the domain selected in the panel, returns counts and never
single requests, client addresses, or hostnames, and is redacted like the question.
One lookup returns at most 4 KiB and all lookups of one reply together at most
8 KiB. A reply that needs more stops with a message instead. The whole reply must
finish within 60 seconds, and each model call within the **Request timeout**.

The assistant works from counts. It cannot trace one request. Check a suggested
cause with the [incident guide](incident-response.md) or the
[logs](analytics.md).

## It does not change anything {#changes}

The assistant only answers questions. It cannot purge a cache, add a rule, or change a setting. To make a change, use the
domain page or the [API](../reference/api/index.md).

## What leaves the platform {#data}

The configured endpoint receives:

- fixed instructions built by CDNFoundry;
- your question, and the last three questions and answers of the conversation,
  so a follow-up such as "and yesterday?" keeps its meaning;
- the documentation excerpts that match the question, and a bounded summary of
  the topic's figures;
- the results of the lookups the model asks for, described under
  [How it investigates](#investigates).

Before anything is sent, URLs become `[url]`, IP addresses and networks become
`[address]`, the selected domain and its hostnames become `[your domain]`, and
any other hostname becomes `[hostname]`. Paths and country codes are kept. The
endpoint never receives domain names, DNS record names or values, firewall rule
values, origin addresses, raw logs, or credentials. Some questions about the
selected domain are answered from its figures without calling the model, so the
answer is exact and matches **Session context**: certificate expiry, request
totals, responses by status code, 502 responses, whether caching is on, origin
health, and overall health. A question that asks how or why still goes to the
model, and so does a traffic question while analytics is unavailable. Platform health
figures include edge IDs and totals across all domains.

With a public endpoint, this data goes to a third party. That is why it needs the
separate sharing switch.

Questions and answers stay encrypted in the control database. Each account keeps
up to 20 conversations of 12 turns. **Delete conversation** removes one. A daily
job removes conversations with no activity for 30 days, up to 100 a day.

## Troubleshooting {#troubleshooting}

| You see | Cause | Do |
| --- | --- | --- |
| **Connection test failed** | Wrong URL, key, or model, a certificate that does not match the host name, a redirect, or a private address that does not match | Fix the setting, save, test again |
| **Connection test queued** that never finishes | The `assistant` queue is not being worked | Check Horizon and the control logs |
| **The assistant is at capacity** | A daily request or token budget is used up, or 10 replies are already waiting | Wait, or raise the limit |
| **Wait for your current reply to finish before asking again** | A reply in this conversation is still pending | Wait, or cancel the reply |
| **You have 20 conversations** | You reached the limit | Open **History**, choose a conversation, and delete it |
| **This conversation has reached 12 questions** | The conversation is full | Choose **New conversation** |
| **Ask a CDNFoundry question for the selected topic** | The question holds instructions to the assistant, encoded text, markup, or something that looks like a credential | Ask the question in plain words |
| **Select the domain named in your question** | The question names a domain other than the selected one | Choose that domain first |
| **The reply was interrupted before it finished** | The worker preparing the reply stopped, for example when its container was restarted or ran out of memory. A reply still waiting after 4 minutes is shown this way | Ask the question again. If it keeps happening, check Horizon restarts and memory |
| **The configured model did not respond** | The endpoint could not be reached or answered with an error | Choose **Edit and retry**, then test the connection |
| **The model did not answer within its time limit** | One model call took longer than the **Request timeout** | Choose **Edit and retry**. An administrator can raise **Request timeout** or use a faster model |
| **The reply ran out of time while reading the figures** | The reply's lookups and model calls together passed 60 seconds | Ask about one thing at a time |
| **The question needs more data than one reply may send** | The figures, the conversation, or the lookups would not fit in the reply's token reservation | Ask about one thing at a time, or start a **New conversation** |
| **The model stopped before its answer was complete** | The answer reached its length limit | Ask a narrower question |
| **The answer was withheld because it contained text the assistant may not show** | The answer held something that looks like a credential, markup, or an instruction | Ask the question again in other words |
| **The model asked for something the assistant cannot do, so no answer was shown** | The model asked for a lookup it does not have, or for one more lookup when it had to answer | Choose **Edit and retry** |
| **Current data for this topic is unavailable** | The figures are missing or out of date | Check [monitoring](../operations/monitoring.md), then try later |
| **Name the CDNFoundry resource or behavior** | The question names a domain that is not the selected one | Select that domain, or ask without naming it |

## Related

- [Platform settings](../reference/platform-settings.md#assistant-provider): fields, limits, and qualification commands.
- [Admin handbook](../handbook/admin/overview-and-operations.md#assistant) and [Domain User handbook](../handbook/domain-user/account.md#assistant).
