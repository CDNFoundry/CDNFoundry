# Public threat list sources

Which public lists the Investigate page may download, and why. Checked on 24 December 2026.
The sources themselves are fixed in `core/config/threat_lists.php`. All are off by default.

Rule: a source is added only when its own page, and the pages of the lists it combines,
allow use inside an open source product. A source with an unclear licence is not added.
The platform downloads each list from its publisher for the operator who turned it on.
It ships no list content and passes none on.

## Added

| Source | What its pages say | Notes |
| --- | --- | --- |
| Tor exit relays, Tor Project Onionoo (`onionoo.torproject.org`) | metrics.torproject.org and the Onionoo pages state the data is available under a CC0 no copyright declaration. | The plain text exit list on `check.torproject.org` states no licence, so it is not used. |
| Spamhaus DROP, IPv4 and IPv6 | The DROP page says the list is free to download and use for any size and type of business and by any appliance, with credit to The Spamhaus Project and its date and copyright text kept. The DROP terms keep copyright and database right, grant no further licence, forbid using the Spamhaus name in marketing, and can be withdrawn. Fetch at most once an hour; once a day is asked for. | Fetched once a day. The page shows the credit. This is a use permission, not an open licence. **Accepted by the owner on 24 December 2026, off by default.** |
| Phishing.Database, active domains and links (`phish.co.za`) | The repository that publishes the lists is MIT licensed. | It does not document the origin of its entries. Its community additions repository has no licence file. The only external list it names is used to avoid false positives. **Accepted by the owner on 24 December 2026, off by default.** |

## Not added

| Source | Reason |
| --- | --- |
| IPsum | The repository is Unlicense, but it combines more than 30 feeds it does not list. Their terms cannot be checked. One related project has moved its data to terms that restrict commercial use. |
| URLhaus (abuse.ch) | Needs a personal key, and the terms say commercial users may need a paid subscription. As a result there is **no malware URL list**. |
| Tor bulk exit list (`check.torproject.org`) | No licence on the page. Onionoo gives the same facts under CC0. |

Feodo Tracker is CC0 under the abuse.ch terms and could be added later. It was not, because it
lists botnet controllers only and is often close to empty.

## Adding a source

1. Read its licence or terms on its own page, and those of every list it combines.
2. Add a row here with the date and what the pages say.
3. Add it to `core/config/threat_lists.php` with `credit`, `terms`, size and entry bounds,
   a platform setting that is off by default, and a parser test with a sample of its real format.
