# Verified crawler sources

Step 1 of verified crawlers: which operators publish an address list that the platform may use, and what the list may be used
for. Checked on 2026-12-24 from the development host, with a generic client name (`CDNFoundry`). Every statement below is from
the operator's own pages or files. Nothing that a site refused was fetched another way.

## Result

| Operator | Offered | False-crawler action |
| --- | --- | --- |
| Bing | Yes | No: no completeness statement was read |
| Apple | No, until the owner decides | The site terms forbid automated access. The crawler page points at the file. Owner decision below |
| DuckDuckGo | Yes | No: the page says "full list", but the list is IPv4 only and IPv6 is not mentioned. Owner decision below |
| OpenAI | Yes | No: no completeness statement |
| Perplexity | Yes | No: no completeness statement |
| Google | No | Not offered: both the file and the documentation refused the development host (HTTP 403) |
| Meta | No | Not offered: no published file was found on the page checked on 2026-12-23 |

No operator qualifies for a false-crawler action today. The catalog (`core/config/crawlers.php`) has a `complete` flag per
crawler, and every flag is `false`. The platform can verify a real crawler. It never marks a visitor as a false one until an
operator's flag is turned on after a new check.

## Sources and files

All files are JSON with a `creationTime` and a `prefixes` list. All prefixes were valid public networks. None had IPv6.

| Crawler | File | Prefixes | `creationTime` in the file | `Last-Modified` |
| --- | --- | --- | --- | --- |
| Bingbot | `https://www.bing.com/toolbox/bingbot.json` | 29 | 2024-01-03 | 2026-12-22 |
| Applebot | `https://search.developer.apple.com/applebot.json` | 24 | 2026-09-15 | 2026-09-15 |
| DuckDuckBot | `https://duckduckgo.com/duckduckbot.json` | 486 | 2026-09-01 | 2026-09-01 |
| DuckAssistBot | `https://duckduckgo.com/duckassistbot.json` | 486 (the same list) | 2026-09-01 | 2026-09-01 |
| OAI-SearchBot | `https://openai.com/searchbot.json` | 39 | 2026-01-02 | 2026-09-10 |
| GPTBot | `https://openai.com/gptbot.json` | 18 | 2026-09-22 | 2026-09-22 |
| ChatGPT-User | `https://openai.com/chatgpt-user.json` | 364 (widest /16) | 2026-12-11 | 2026-12-11 |
| PerplexityBot | `https://www.perplexity.ai/perplexitybot.json` | 21 | 2026-11-18 | 2026-11-18 |
| Perplexity-User | `https://www.perplexity.ai/perplexity-user.json` | 10 | 2026-10-28 | 2026-10-28 |

The counts match the first check of 2026-12-23. One day of samples cannot show how often a list really changes. The dates in
the files suggest between a few weeks (ChatGPT-User) and many months. The Bing date of January 2024 is not proof of age: the
server reported a change on 2026-12-22.

## What each operator says

| Operator | Page | Completeness | Updates | IPv6 | Terms |
| --- | --- | --- | --- | --- | --- |
| Bing | `bing.com/webmasters/help/how-to-verify-bingbot-3905dc26` (the text is drawn by a script and could only be read as a search engine summary of the page) | None found | "Refresh this list daily", it can change at any time; reverse DNS in `search.msn.com` is also documented | Not mentioned | The Microsoft terms of use forbid scraping of its AI services only; no term about this file was found |
| Apple | `support.apple.com/en-us/119829` | None | Not stated | Not mentioned | The apple.com site terms forbid automatic access to "the Site". The same Apple page tells a site owner to match addresses against the JSON file. See the owner points |
| DuckDuckGo | `duckduckgo.com/duckduckgo-help-pages/results/duckduckbot` and `.../duckassistbot` | "The full list of IP addresses is available at" the file | Not stated | Not mentioned | No term about automated access found on `duckduckgo.com/terms` |
| OpenAI | `developers.openai.com/api/docs/bots` | None | About 24 hours for robots.txt changes; nothing about the lists | Not mentioned | The terms of use forbid extracting data or output from the Services automatically. The files are published for site owners to use |
| Perplexity | `docs.perplexity.ai/docs/resources/perplexity-crawlers` | None | "Updated regularly"; asks sites to fetch the files with an automated process | Not mentioned | The terms page refused the request (HTTP 403) and was not read |
| Google | `developers.google.com` (documentation and `googlebot.json`) | Not read | Not read | Not read | Not read |

## Owner points

1. **DuckDuckGo.** Its sentence "The full list of IP addresses" is the only completeness statement found. The list holds no
   IPv6 address, and no page says that the crawlers never use IPv6. Turning on `complete` for DuckDuckBot and DuckAssistBot
   would allow log, challenge and block of false DuckDuckGo crawlers, including every IPv6 visitor that uses the name. The safe
   choice is off, and it is off.
2. **Apple terms.** The general website terms forbid automatic access, while the crawler page tells site owners to match
   addresses against the file. The terms are not clearly met, so Apple is not in the catalog. If the owner accepts this use,
   add it back as one entry: group `search`, agent `applebot`, and the file in the table above.
3. **Google.** It can be offered when its documentation can be read and one of its documented methods works from a control
   node. Reverse DNS would need a new background lookup of claiming addresses and is not built.

## When to check again

Before an operator's `complete` flag is turned on, before an operator is added, and when a download starts to be refused.
