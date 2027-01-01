# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). The root `VERSION` file is the
single source of truth; `make version-check` enforces it.

## [Unreleased]

## [2.15.0] - 2027-01-01

### Added

- **PoPs leave DNS during an upgrade.** Fleet takes each PoP out of DNS before it restarts it and puts it back after its health
  check, so visitors no longer meet a PoP that refuses connections. It adds about 6 minutes per PoP; `--no-drain` skips it. See
  [PoPs leave DNS](docs/operations/fleet-engine.md#pops-leave-dns).
- **The request limit of a whole domain is a visible setting.** An administrator can see and raise it, a new alert tells when a domain
  reaches it, and its refusals have their own reason. See [Limits](docs/reference/limits.md).
- **Filters for the operations list.** `GET /api/admin/operations` takes `status` and `type`.
- **See what TLS negotiates.** The TLS posture dashboard shows which TLS version and key exchange visitors use, per domain and per edge,
  and how connections to origins end. A request's details show its key exchange. See [TLS posture](docs/reference/grafana/tls-posture.md).
- **Encrypt data between hosts.** `network apply --encrypt on` sends database, cache, queue, and application traffic between hosts through the
  WireGuard tunnel, also where a private path exists. A private network that is set up for the first time starts with it on; a running
  one keeps its paths until you choose. The topology review names pairs that are not encrypted. See
  [Encrypt data between hosts](docs/operations/node-connections.md#encrypt-data-between-hosts).
- **Replace the edge identity authority.** `identity-authority` in Fleet replaces the authority that signs edge, hub, and DNS node identities
  in three steps, without enrolling a host again. It waits for every host, names the ones that are behind, and can go back until the last
  step. See [Replace the identity authority](docs/operations/identity-authority.md).
- **The post-quantum key exchange is optional in every direction.** Edges, hubs, the control plane, and the panels offer it beside the classic
  one, and every connection falls back by itself. `key-exchange` in Fleet turns it off for visitors, origins, internal connections, or the
  panels, for the fleet or one host. See [Post-quantum key exchange](docs/operations/key-exchange.md).
- **Old origins keep working with the longer first message.** An origin that fails because of the post-quantum key exchange is asked again
  with the classic one, remembered for an hour, and named in its test result. Each origin also has a **Key exchange** setting. See
  [Key exchange of an origin](docs/guides/proxy-and-origins.md#origin-key-exchange).
- **Guided HSTS.** A domain can tell browsers to use only HTTPS: first for five minutes, then a week, then a year. It asks for working
  certificates first, can be turned off again, and is off for every existing domain. See [HSTS](docs/guides/tls.md#hsts).
- **Alerts for misused identities and certificates.** Five new alerts: an edge identity used from a new address, a refused identity, an
  internal certificate that ends within 30 days, a change in the share of TLS versions, and an administrator who signs in without a second
  step. They start on trial: shown in Grafana, sent to nobody. See [New alerts run on trial first](docs/operations/grafana.md#trial-alerts).

### Changed

- **Fleet web answers about four times faster.** It no longer derives the vault key again for every read of a page.
- **Every production service has a process limit and a read-only root filesystem.** The web server runs without root, and a check in CI
  refuses a service without these limits. See [Container filesystems](docs/reference/services-and-ports.md#container-filesystems).
- **CI checks the publisher's signature of each upstream image that has one,** and lists the images that have none. See
  [Signatures of upstream images](docs/operations/software-supply-chain.md#upstream-signatures).
- **Fleet renews the certificate of each host.** It was valid for 825 days and nothing replaced it, so a fleet of that age could no longer
  be deployed. The first deploy, upgrade, or `apply-config` in its last 30 days now issues a new one.
- **The artifact signing key must be a key of its own.** A new production installation stops at its first migration when the key is missing
  or equals `APP_KEY`. An installation whose edges already trust a shared key keeps working and sees a warning with the way out. See
  [Leave a key shared with `APP_KEY`](docs/operations/signing-key-rotation.md#shared-key).
- **New origins in the panel verify the certificate.** The form tests it from an edge before it saves and explains an expired, wrong or
  untrusted certificate. Saved origins keep their setting, and the DNS records list has a filter for the ones that are not verified. The
  API keeps its default and adds a notice. See [Verify the origin certificate](docs/guides/proxy-and-origins.md#verify-the-origin-certificate).
- **The edge picks the better TLS suite.** The order of suites and key exchange groups is now written in the configuration. A visitor that
  offers an older suite first gets one with forward secrecy when it knows one. No visitor is cut off. See
  [Which visitors can connect](docs/guides/tls.md#which-visitors-can-connect).
- **The first certificate is ordered at once.** The random delay applies only while five or more orders wait to start.
- **A flood costs less CPU for logs.** The log pipeline has a CPU limit (`VECTOR_CPUS`), and each edge worker writes at most 50 rows a
  second for requests over a limit. Totals stay exact. See [Which requests are kept](docs/guides/logs.md#which-requests-are-kept).
- **WAF scoring waits longer on a busy edge,** 5 seconds instead of 2 (`EDGE_WAF_SCORE_TIMEOUT_MS`). When scoring fails, the request is
  still checked with the rules the domain turned off left out.
- **Newer third-party images, each pinned by digest.** PostgreSQL 18.7, ClickHouse 26.8.83 (long-term support), Prometheus 3.13.7
  (long-term support), Valkey 9.1.5, nginx 1.31.11, etcd 3.6.18, Alertmanager 0.35.1, the Prometheus exporters and the Docker socket
  proxy. No major version changed. See [From 2.12.0 to 2.15.0](docs/deployment/upgrade.md#from-2-12-0).
- **The production Compose file is easier to read.** Long inline scripts are files of their own under `docker/` now.

### Fixed

- **The daily security check missed fixes.** It read only the first 1,000 tags of an image and skipped tags that start with `v`, so it
  reported findings as unfixable although a fixed image existed, and prepared no patch. See
  [Security patches](docs/operations/security-patches.md).
- **Turning on the private network** no longer fails now and then with "does not carry traffic" on hosts that are reached over IPv6 or serve
  several pairs.
- **Links between edge hosts and to a regional hub** accept TLS 1.2 with forward secrecy when the network between them does not let TLS 1.3
  through. TLS 1.3 stays the first choice, and both ends still prove their identity.
- **Requests from many new addresses** no longer slow an edge down while it makes room in its counters.
- **A form sent to an upload address set to "Body is the file"** is opened and every part is scanned, so a form no longer hides a file.
- **Forged visitor address headers** no longer reach the origin.
- **Failed nameserver checks of new domains** no longer count against platform health.
- **An unavailable queue** answers 503 `queue_unavailable` with `Retry-After` instead of 500.
- **A request line the edge cannot read,** such as `CONNECT`, answers 400 or 405 instead of 500.
- **Request counts in Prometheus were too low since 2.11.0.** Requests of a domain that keeps every row were counted as zero, so request
  rates, error ratios, and the alerts and objectives built on them missed those domains. Usage and analytics were not affected.
- **A second control host of a manual installation can take over DNS.** The switch scripts made the PowerDNS configuration unreadable for
  PowerDNS, so `pdns-primary` did not start there. Fleet installations were not affected.
- **Internet Intelligence** can measure a domain that this CDN serves, on ports 80 and 443.
- **Quarantine without a serving pool** says what is wrong and changes nothing. It answered 404.
- **The origin of a proxied wildcard can be tested.** Its manual and scheduled tests were cancelled before an edge ran them.
- **Changing an origin pool through the API without `verify_tls`** keeps the stored value. It turned verification off.
- **The first publication of a large DNS zone** no longer stores records twice when PowerDNS answers slowly.

## [2.12.0] - 2026-12-31

### Added

- **A page of all optional features.** **Settings → Optional features** in the admin panel lists every feature that can be turned on or
  off, whether it is on, its default, why, and where to change it. See [Optional features](docs/reference/optional-features.md).
- **Unicast or anycast for every nameserver address.** The choice is made for IPv4 and IPv6 separately and replaces **Shared address**;
  an address that was shared shows as Anycast. It changes nothing in DNS. See
  [Infrastructure](docs/handbook/admin/infrastructure.md).
- **A bell notice opens its domain.** A notice about a domain has an **Open domain** link while you may open that domain.
- **Finalized usage says what differs.** An hour whose cell counters and analytics disagree shows both values, the difference and
  the likely cause. See [Analytics](docs/guides/analytics.md).
- **Application nodes and Octane mode with a two-node control plane.** Both were refused. Application nodes now work with
  whichever control node is active: `control promote` and `switchover` move them, and the gateway uses a node only after it
  was deployed against the new active one. `control follow` moves a node a promotion could not reach. See
  [Application nodes beside the pair](docs/operations/control-plane-high-availability.md#application-nodes-beside-the-pair).
- **See when an edge's runtime store is unwell.** Where an edge uses the on-disk runtime store, it now reports the store's size and
  refused writes, and three alerts warn when writes fail, the store is nearly full or a cell refuses records. See
  [Watch it](docs/architecture/runtime-store.md#watch-it).
- **Wildcard DNS records.** An administrator can allow records such as `*.example.com`, which answer every name below that
  point that has no record of its own: `anna.example.com` answers, while `www.example.com` keeps its own record. DNS only,
  Geo-DNS, and proxied records. A proxied wildcard serves one label (`anna.example.com`, not `a.anna.example.com`), needs
  every enabled edge to run this release, and request log rows gain `requested_hostname`. A new installation starts with it on; an upgrade leaves it off. See
  [Wildcard records](docs/reference/dns-records.md#wildcard-records).
- **Move the monitoring host with a plan and a rollback.** `cdnfoundry-fleet monitoring move` starts and checks the new host,
  waits until the Grafana and telemetry names point at it, and only then stops the old one. History is not copied; it stays
  on the old host. Also on the Clusters page of Fleet web. See
  [Move the monitoring host](docs/operations/node-changes.md#move-the-monitoring-host).
- **Fleet proposes a topology.** Answer what you want to run and Fleet compares up to three designs, keeps the one you choose as a
  list of places, and says which free place a new server fits best and why. It never installs, moves or removes a node by itself.
  Numbers that are estimates are marked as such. In the CLI as `topology suggest`, `choose`, `status`,
  `propose`, `assign` and `skip`, and on the Design page of Fleet web. See
  [Choose and build a topology](docs/operations/choose-and-build-a-topology.md).
- **Configuration changes in waves.** `apply-config` can roll a changed configuration out in the same waves as a release,
  with the same halt, resume and rollback. It follows the rollout mode, so one host at a time stays the default. See
  [Deploy a configuration change in waves](docs/operations/fleet-waves.md#deploy-a-configuration-change-in-waves).
- **Verified crawlers.** A domain can let real search engine and AI crawlers skip the challenge. A crawler is recognized by its
  address on its operator's published list, not by its name: Bing, Apple, DuckDuckGo, OpenAI and Perplexity. Firewall rules, the
  WAF and rate limits still apply. A visitor that only claims to be DuckDuckGo's crawler is logged, or challenged or blocked if
  you choose so. A new installation starts with it on; an upgrade leaves it off. See [Verified crawlers](docs/guides/security.md#verified-crawlers).
- **Listed networks.** A domain can log, challenge or block visitors from networks on the Spamhaus DROP list, which names networks
  that are hijacked or leased to criminals. It starts with log, and the sheet shows how many requests it matched before you choose
  more. Off by default. See [Listed networks](docs/guides/security.md#listed-networks).
- **Virtual patches.** 54 narrow rules recognize requests that try a known vulnerability (CVE) in common software, such as
  WordPress plugins, Grafana, GitLab and Confluence. A match is recorded with its CVE and the request is still served; blocking is
  not offered yet. A domain can turn single patches off. A new installation starts with it on; an upgrade leaves it off. See
  [Virtual patches](docs/guides/security.md#virtual-patches).
- **Regional cache tier (origin shield).** A few edge hosts that you choose fetch from the origin for all PoPs of their region, so a
  new file is fetched once per region instead of once per PoP. A domain can choose one region near its origin, and is then
  fetched once in all. If a tier host does not answer, the PoP asks the origin itself. Set up with `cdnfoundry-fleet cache-tier`.
  Off by default. See [Regional cache tier](docs/operations/cache-tier.md).
- **Investigate page.** It opens with the last 24 hours: how much was blocked and challenged against the day before, and by which
  clients, hostnames, networks and rules. One search for an address, network, AS number, domain, URL or request ID shows its traffic, security
  decisions, rules, IP lists and matches in public threat lists, and offers block, challenge and add to a list. An outside lookup
  (DNS, registration, certificates) runs only when you ask for it. An administrator can search all
  domains for a network or an AS number over 7 days. For that, new request events are also stored in two sorted copies, which
  makes them about two thirds larger on disk, also while the page is off. In both panels. On in a new installation; an upgrade leaves it off.
  See [Investigate](docs/guides/investigate.md).
- **Internet Intelligence.** Administrators can watch host names, addresses, networks and AS numbers. The edges measure them with ping,
  TCP, path, path MTU, DNS, HTTP and TLS over IPv4 and IPv6, and two public collections (RIPE RIS and RouteViews) show how they are
  routed, with the RPKI state. An incident keeps what was measured apart from the likely cause. Registry entries are looked up
  on request. It needs the origin check worker on an edge, which Fleet now also keeps for this. A new installation starts with it on; an upgrade leaves it off.
  See [Internet Intelligence](docs/guides/internet-intelligence.md).
- **Error pages in the visitor's language.** The pages the edge writes itself, and the browser check, can use the language of the
  visitor's country. Every country has one, among 59 languages, also from right to left. An administrator sets the default for the
  platform, English at first, and each domain can choose for itself. See
  [Show the pages in the language of a country](docs/guides/proxy-and-origins.md#show-the-pages-in-the-language-of-a-country).
- **More presets for firewall and request rules.** Five new firewall presets block probes for secret files such as `/.env`, open private
  pages only to your addresses, allow or block countries, limit sign-in attempts, and limit requests per visitor. A new header preset keeps
  a staging hostname out of search engines. Each writes ordinary rules that you can change. See [Presets](docs/guides/security.md#presets).
- **Origin pools (load balancing).** A proxied hostname can spread requests over several origins by weight, pick a pool by country or continent,
  leave out failed origins with health checks, prefer the fastest one, and keep a visitor on one origin. Requests that pass a
  pool which cannot serve appear in Origin health and raise the failover alert. A proxy rollback restores each record's choice
  of pools. A new installation starts with it on; an upgrade leaves it off. See [Proxy and origins](docs/guides/proxy-and-origins.md).
- **Return the control database to any minute.** Fleet can keep hourly backups and a continuous log of the control database, and
  restore a chosen minute into a new database. It shows what you would lose and asks before it switches, keeps the replaced
  database, and can finish or undo a switch that was cut off. A single deleted domain can be put back alone. Access that was
  removed since the chosen minute does not come back. Off by default. See
  [Database recovery](docs/operations/database-recovery.md).
- **Everything Fleet can do, in Fleet web.** Every command and option of the command line now has a form in Fleet web: database
  failover, the private network, host network mode, the packet filter, the clusters, upgrades and more. The few options that
  cannot have a form, such as a path on your computer, are left out with a written reason. A form that changes something asks you to type a word first.
  After you add the nodes for a feature, the Overview offers the next step. The forms of the Databases and Network
  pages stand under headings. See [Fleet web](docs/operations/fleet-web.md).

- **Logs to OpenTelemetry tools.** Log push can send a domain's logs in the OpenTelemetry format (OTLP over HTTPS) to a Collector
  or another tool that reads it, with up to ten headers for its API key. On in a new installation; an upgrade leaves it off. See
  [OpenTelemetry logs](docs/guides/log-push.md#opentelemetry-logs).
- **A bell in the domain panel.** Domain users now see notices about their own domains: the nameservers were verified or changed,
  or the registration ends soon. These notices were written before, but only administrators had a bell. See
  [The bell](docs/handbook/domain-user/account.md#the-bell).

### Changed

- **More features are ready in a new installation.** Features that wait for somebody to use them, or have no real drawback, now start on: wildcard
  records, origin pools, verified crawlers, virtual patches, Internet Intelligence, outside lookups, the Tor list, notification
  channels and log push of domain users, scheduled and manual origin checks, the HTTPS redirect, the PoP country header, ACME renewal information and the log copy of audit entries. An upgrade changes
  none of your settings. See [Optional features](docs/reference/optional-features.md).
- **The HTTPS redirect waits for a certificate.** A hostname without a valid certificate now keeps answering over HTTP. Before, the
  redirect sent visitors to an HTTPS address that could not answer yet.
- **A new fleet allows the origin check worker.** It starts by itself when a platform setting needs it. A deploy no longer stops when
  the control plane cannot say whether it is needed: the workers stay as they are.
- **A measurement that cannot start says why** and names the commands that fix it, instead of "No edge can measure this address now".
- **The leaked password check explains itself.** The sheet says what it is for and asks what should happen when a login uses a leaked password.
  A check that no firewall rule uses now says so on the domain page. See
  [Leaked passwords](docs/guides/security.md#leaked-passwords).
- **Each nameserver of a customer pair has a line of its own** on **System DNS identity**.
- **No list scrolls sideways.** A table that is wider than its screen wraps its text, and then shows one card per row, in both panels
  and in Fleet web. Fleet web has a menu button on a phone.
- **ClickHouse needs far less CPU at low traffic.** Vector now stores events every 10 seconds instead of every 1 or 2, so analytics and
  logs show a request about 10 seconds after it was served. At 3.4 events a second, inserts took 5.5 instead of 25.9 CPU seconds a
  minute in our test. See [How fresh the numbers are](docs/guides/analytics.md#how-fresh-the-numbers-are).
- **Response times of long ranges and many domains.** They are kept as counts of requests per time step instead of percentile states,
  so a range of 30 days over 5,000 domains answers where it timed out before. A percentile is now up to about 10 % off. Days from
  before the upgrade keep their old form. See [Response time](docs/guides/analytics.md#response-time).
- **The Topology page opens faster with many PoPs.** With 200 PoPs its own part of the work took 65 instead of 160 ms in our test.
- **A firewall rule shows what it does now**: **Enforcing**, **Shadow**, **Record only**, **Enabled**, **Ended** or **Disabled**, and the
  rollout of a platform rule says on which domains it acts. See [Security and access](docs/handbook/admin/security-and-access.md).
- **A reported script is acknowledged, not approved.** The review never allowed or blocked anything, and the new word says so. The
  `approve` API calls keep working. See [Security](docs/guides/security.md).
- **The Protection card leaves out a feature that the administrator has not turned on.** A domain keeps its choice.
- **A public webhook or S3 address must use HTTPS.** Plain HTTP works only for a private address that the administrator allowed.
- **A proxy in front of the control plane must send `X-Forwarded-For`** when management networks are set. An administrator request with
  another forwarding header but no valid client address is refused. See [Hardening](docs/security/hardening.md).
- **Clearer pages for visitors.** The pages the edge writes itself, such as `403` and `503`, and the browser check have a new look in
  light and dark. They show the site's name, the visitor's own IP address, the time and the reference. The browser check now says **Please be patient**.
  See [Pages the edge writes itself](docs/guides/proxy-and-origins.md#pages-the-edge-writes-itself).
- **A cached request costs an edge less CPU.** More of the request path now runs as compiled code, because a few inline callbacks
  were moved out of it and each worker raises the limits of the Lua compiler. Behaviour, headers and logs are unchanged. In a
  local comparison on a shared host a cached 10 KB request used about 15 % less cell CPU. One worker's compiled code stays within
  8 MiB.

### Fixed

- **An edge takes new configuration while a domain changes its cell.** When a cell was missing for a moment, for example while the
  containers of an edge restarted, a domain changed in that moment got another cell. The edge then refused every new configuration.
  It now sends the domain to one cell until the move is done, and a cell that is missing for less than three minutes keeps its domains.
- **Down times of an origin line up.** Every duration in **Origin health** has the same form and stays on one line, such as `26 min 42 s`.
  The list says that only the last 10 are kept.
- **The reference on a `503` of a busy origin is the right one.** It named the cell's internal request, so a search in the logs found nothing.
- **Origin checks work on an edge installed without Fleet.** The edge agent looked for the check worker only when `EDGE_PROBE_SOCKET`
  was set, which the manual guide did not say. The path is now the default.
- **The Paths tab of Response time says why it has no data** when the time range or the number of domains does not allow it, instead of
  "No requests measured".
- **Copy buttons for a new token and a signing secret** copied nothing. They now copy the value and say so, or say that the copy failed.
- **API sign-in accepts a two-factor recovery code**, and each sign-in code only once.
- **A passed restore check is a finished operation.** It was later listed as failed. It now ends as `succeeded` and is valid for 3 days. See
  [Restore](docs/operations/backup-and-recovery.md).
- **The operations report says when a source did not answer**, instead of an empty section that reads like a quiet week, and lists all
  incidents in one time order. See [Read the operations report](docs/operations/reports.md#read-the-operations-report).
- **A threat list that the disk could not store completely is refused** and the last good list stays in use.
- **Verified crawlers: the administrator's status and the edges agree** on the moment a list becomes stale.
- **The daily security patch run reads images from quay.io** and ends red when it could not check the latest release.
- **Horizon was killed at every stop.** It got the image's stop signal, `SIGQUIT`, which it ignores, so each deployment or
  switchover waited two minutes and then killed the running jobs. It now gets `SIGTERM` and finishes them first.
- **Horizon had less memory than its workers use.** The default limit of the Horizon container was 1.5 GiB while its idle
  workers use about 1.9 GiB, so part of them went to swap and a host without swap lost workers. The default is now 3 GiB
  (`HORIZON_MEMORY`).
- A demoted or standby control node now also stops the `notifier` and `log-pusher` workers, which kept taking jobs from
  its queues.
- **Rollout limits through the API.** `maximum_error_percent` and `minimum_ready_percent` of an edge rollout were accepted but had no
  effect: any failed edge paused it. Failures up to the limit now let it go on, a failed canary always pauses it, and it waits or
  pauses while too few edges are ready. See [Bounded fleet rollouts](docs/operations/fleet-rollouts.md).
- **Old history is deleted as fast as it grows.** The daily cleanup of audit events, operations, security events and delivery
  history deleted one batch a day, for example 1,000 audit events, so the tables of a busy platform kept growing. It now repeats
  until nothing expired is left.
- **A full restore works when the backup was taken while the platform was frozen.** The step that publishes the restored state
  was refused by the freeze, so the restore stopped there.
- **Fleet web shows an action as finished only when it is saved.** Before, the next action could be refused for a moment, because
  the one that looked finished still held its lock.
- **A malformed checksum from an edge agent no longer causes a server error.** The control plane sends the document instead.
- **An API token stays limited after its last domain is deleted.** A token limited to certain domains could reach all other
  domains of its owner once every domain it was limited to had been deleted. If you use such tokens, review them after the
  upgrade.
- **A DNS-only node gets its zones with the default zone transfers.** Nothing set up the transfers on such a node, so it
  received no new zones, and 2.11.0 refused to add one. Fleet now installs a small zone agent on it, on a new installation and
  on an upgrade. See [Node changes](docs/operations/node-changes.md).
- **Stopped background work shows on the health page.** A stopped scheduler, usage builds that stopped, and a backup that
  is too old now show as degraded. Before, these three checks stayed healthy whatever the age was.
- **Notices reach the bell of the admin panel.** Notices about certificates that failed or expire soon waited on a queue that
  nothing read, so they were never shown, and after months they could fill the queue store. They are now written at once. The
  upgrade removes the old ones.
- **A site behind another proxy or CDN no longer has all its visitors limited as one.** The request and connection limits of
  the edge now count the visitor that a domain's trusted proxy forwards. Set the trusted proxy networks of the domain. See
  [Traffic limits](docs/reference/limits.md#what-a-client-sees-at-a-limit).
- **The panel, the API and the edges keep working when the cache service is down.** Every API call answered 500 before.
  `/api/ready` now also names the cache.
- **Security events are counted correctly after an edge cell restarts** or stops reporting for a while. New events could be
  missed, and old ones counted twice. Upgrade the control plane and the edge nodes.
- **A refusal by the managed WAF always names the WAF as its rule.** When the part of a cell that scores requests did not answer, a
  request that the WAF then refused was recorded without a rule.
- **DMARC and DKIM records can be added.** Every name with an underscore was refused, except for SRV records, so a domain could
  not publish `_dmarc` or `selector._domainkey`. TXT, CNAME and NS records now accept them. See
  [DNS records](docs/reference/dns-records.md#zone-wide-validation).
- **One TXT value can no longer stop the DNS changes of a domain.** A line break, a tab or an accented letter was accepted, and
  then the DNS servers refused the whole zone. Such a value is now refused when you save it.
- **A zone import keeps your records as they are.** A name outside the domain was added below it, parentheses in a TXT value
  disappeared, a host named `mx`, `ns` or `txt` was refused, and a domain user could not import a file with the NS records of
  the old provider. An export now also splits long TXT values. See [Import](docs/guides/dns.md#import).
- An NS record for the domain itself is refused. It would have joined the nameservers that the platform publishes.
- **An uploaded certificate that is not PEM text gets a clear message.** The API answered 500. The certificate and key fields also
  accepted a `file://` path to a file on the control server; now only the pasted text is read.
- **Two redirects that send visitors in a circle are refused.** The presets "www to the apex domain" and "the apex domain to
  www" could both be on, and then no page of the site opened. See
  [What a redirect refuses](docs/reference/request-rules.md#what-a-redirect-refuses).
- **The alert for a silent service no longer fires for a healthy `core` or `dnsdist`.** They write a line only when something is
  wrong, so a quiet half hour after a few warnings looked like a stopped service.
- The API lists the newest backup first. A restore preflight ends when you delete its backup; before, it stayed running.
- **The API reference shows the fields of every request.** About 70 operations had an empty request body, among them security
  rules, request rules, cache settings and DNS clusters. An operation that reads nothing now has no body, and the analytics
  and log operations list `from` and `to`. Geo-DNS shows its answers by country and continent as an object.
- The links on a GitHub release page work. They pointed to files next to the notes, which that page does not have.
- The text of the **Heartbeat freshness** setting said that a silent edge leaves DNS. It does not. The documentation now
  also says that a fleet of two PoPs needs you to drain a dead PoP. See [Health probes](docs/operations/health-probes.md).
- With the store filled from the change log (`EDGE_STORE_FROM_CHANGE_LOG=true`, off by default), an edge agent compiles and encodes only the domains that changed, and a cell keeps the decoded records that did not change. On a test host with 10,000 domains, one changed domain went from about 7 s to about 1 s, for about 250 MiB more agent memory.
- **An edge's page shows the change log it serves**: the served sequence and how many published entries follow it, also
  in `GET /admin/edges/{edge}` as `change_log_position`. See
  [Infrastructure](docs/handbook/admin/infrastructure.md#an-edges-page).
- **Full snapshots of the change log.** Optional, off by default. A new or far-behind host and an empty hub start from a
  signed snapshot and read only what followed. A bad snapshot changes nothing. See
  [Full snapshots](docs/architecture/change-log.md#full-snapshots).
- **Change log retention.** Optional, off by default. Keeps the last 3 revisions of each object and removes older history
  in bounded runs, never anything a connected host has not read. See [Retention](docs/architecture/change-log.md#retention).

## [2.11.0] - 2026-12-24

### Added

- **Fleet adds, removes and changes nodes without an interruption**: PoPs, DNS nodes and hubs, from `cdnfoundry-fleet node`
  or the node's page in Fleet web. Fleet shows the plan, starts the new service first, takes the old one out of DNS, waits
  until clients have left it, and refuses a change that would leave too few nodes. See
  [Add, remove, or re-role a node](docs/operations/node-changes.md).
- **A topology review.** `cdnfoundry-fleet topology review` and the **Topology** page of Fleet web say which hosts share a
  location or a provider, what stops working when one is lost, and which node to add next. Nodes can carry a provider
  label. It changes nothing. See [Review your topology](docs/operations/review-your-topology.md).
- **A map of the platform.** The **Topology** page of the admin panel shows edges, hubs, DNS and telemetry, and which
  connections are active, with zoom and details. Fleet web has a map of its hosts. See
  [Infrastructure](docs/handbook/admin/infrastructure.md) and [Fleet web](docs/operations/fleet-web.md).
- **Shared nameserver addresses.** Mark a nameserver address that several DNS nodes announce as shared, and Fleet keeps two
  nodes behind it when one leaves. See
  [Shared nameserver addresses](docs/operations/node-changes.md#shared-nameserver-addresses).
- **More detail in Response time.** The card shows eight timings instead of two, now including the edge's time to first byte and the WAF's
  time, in four groups, and can be filtered by cache result. New timings have no history from before the upgrade. See
  [Response time](docs/guides/analytics.md#response-time).
- **Hubs in the Edges list.** The admin panel lists the regional hubs, the edges that read from each, and whether a hub is
  behind. See [Regional hubs](docs/architecture/regional-hubs.md).
- **Two optional edge runtime settings**, off by default: publish domain placement to the change log, and accept the
  position an edge serves as its acknowledgement, for fleets with very many domains. See
  [Platform settings](docs/reference/platform-settings.md).
- **Optional telemetry through regional hubs**, off by default. Edges send their request records to a hub nearby, which keeps
  them on disk and writes larger batches. When a hub stops, its edges use the other one. See
  [Telemetry through hubs and a ClickHouse cluster](docs/operations/clickhouse-cluster.md).
- **An optional ClickHouse cluster**, off by default: shards, replicas and three Keeper members, managed from the Fleet
  command line. One server is converted in place, and members are added, replaced and removed while records are kept. One
  added database column is applied to every installation; nothing else changes until you turn it on.
- **A shared cache without entered addresses.** With the private network on, the hosts of a PoP that share a cache are
  joined by Fleet over a proven private network or the WireGuard tunnel, and TCP 18601 to 18608 opens between them only.
  Addresses you entered are kept. See [One cache per PoP](docs/operations/peer-cache.md).
- **Protection against a stolen administrator account**, off until an administrator turns it on: required two-factor
  sign-in for administrators, confirming again before dangerous actions, API tokens limited to networks or closed to
  dangerous actions, and a protected period for backups. A freeze stops every change while traffic, DNS and certificate
  renewal continue; set it from the panel, the API or the control host. Audit entries are always chained, so a changed or
  removed entry is found, and `cdnf:admin:recover` recovers or shuts an account from the control host. New alerts cover
  many deletions, weakened protection and a broken audit chain. Run the database migrations and upgrade every node: older
  nodes do not enforce the freeze, and their audit pruning fails once entries are chained. See
  [Account protection](docs/guides/account-protection.md).
- **Safeguards against a mistake that stops the platform.** The panel and the API refuse a change that would leave domains
  with nothing serving them, or disable the only DNS primary, unless you type the name of what you are changing. This
  includes removing an Anycast address and taking the last working cell out of a pool. Confirmations show how many
  domains a change reaches. New nameserver addresses are asked for the platform zone before they are saved. New platform
  rules that block or challenge record first and are enforced in a second step. Platform settings, the DNS identity,
  pools and platform rulesets keep earlier values that you can return to. These checks are always on. Run the database
  migrations. See [Safeguards](docs/operations/safeguards.md).
- **An optional Octane mode**, off by default: `cdnfoundry-fleet update-node --node NAME --application-server octane`
  serves the panels and the API of a control or application node from a loaded application, using more memory. See
  [Octane mode](docs/operations/octane.md).
- **An optional XDP packet filter for edge and DNS hosts**, off by default: `cdnfoundry-fleet packet-filter`. It drops
  malformed packets and limits new connections and UDP packets per source. It does not absorb a flood larger than the
  uplink. See [Packet filter](docs/operations/fleet-engine.md#packet-filter).
- **An optional purge log**, off by default. Edges can read URL and domain purges from one signed log and keep them in
  their runtime store, instead of receiving one task for each purge. See [Cache](docs/guides/cache.md).
- **Optional application nodes**, off by default. Run the panels, the API and the workers on more hosts behind the control
  node's gateway, with one elected scheduler. Add and remove them from the Fleet CLI or Fleet web. See
  [Application nodes](docs/operations/application-nodes.md).
- **An optional host network mode for edge hosts**, off by default: `cdnfoundry-fleet host-network enable NODE`. Cells
  serve their pool's addresses directly, without the gateway relay, which lowers the CPU cost of each request. See
  [Edge host network mode](docs/operations/edge-host-network.md).
- **Optional automatic database failover and connection pooling**, off by default: `cdnfoundry-fleet database`. A
  synchronous standby takes over when the primary PostgreSQL fails (Patroni and etcd, with PgBouncer for pooling), with three voting members so two hosts never both
  accept writes. See [Database failover](docs/operations/database-failover.md).
- **Optional request row sampling per domain**, off by default. An administrator can keep every error and security event
  and only a share of the other request rows. Totals, analytics and usage still count every request; log push and exports
  hold only the kept rows. See [Logs](docs/guides/logs.md).
- **An optional health signal for anycast**, off by default. Each edge host can publish a signed, short-lived serve or
  withdraw statement that your own route speaker reads. CDNFoundry never runs BGP or changes routes. Manual Compose
  installs must add the `EDGE_ANYCAST_*` values from `.env.prod.example`. See
  [Simple anycast](docs/operations/simple-anycast.md).
- **Optional monitoring across regions**, off by default: `cdnfoundry-fleet monitoring`. A Prometheus pair for each region,
  an Alertmanager cluster, and copies of Loki and Grafana, so alerts still arrive while the control region is down. See
  [Monitoring across regions](docs/operations/monitoring-cluster.md).
- **An optional shared cache for the edge hosts of one PoP**, off by default: `cdnfoundry-fleet peer-cache`. Each object has
  one owner host in the PoP, so the PoP stores and fetches it once instead of once per host. See
  [One cache per PoP](docs/operations/peer-cache.md).
- **Optional private links between nodes**, off by default: `cdnfoundry-fleet network`. Fleet finds a private path between the
  nodes that talk to each other, and sets up a WireGuard tunnel where there is none. Nobody copies a key or edits a network
  file. See [How nodes connect](docs/operations/node-connections.md).
- **Optional HTTP/3 on edge hosts in host network mode**, off by default: `cdnfoundry-fleet host-network enable-http3 NODE`.
  The same certificates, WAF, rules and limits apply as over HTTP/2. Open UDP 443 in your provider's firewall first. See
  [Edge host network mode](docs/operations/edge-host-network.md).
- **Origin down time.** Origin health shows how long a failing origin has been down, when that started, and its last 10
  finished down times, in the panel and the API. The domain's Needs attention box shows the length too. See
  [Proxy and origins](docs/guides/proxy-and-origins.md#how-long-an-origin-has-been-down).

### Changed

- **A manual Docker Compose guide in six pages**: a small installation on three hosts, host preparation, every node type,
  optional features, and upgrade, backup and removal. See [Manual deployment](docs/deployment/manual-compose.md).
- The documentation explains each feature in plain words first: the problem it solves, a small example, what happens when it
  fails, and who needs it. Its diagrams can be enlarged and followed step by step.
- **Security checks no longer need a hand-written ignore list.** CI fails on a known vulnerability only when a fixed
  release can be installed. A finding without a fix is reported as a warning, whatever its severity, and does not stop a
  release. A check that could not run still fails. The daily security run makes a patch when it can and stays green when
  it cannot. See [Security patches](docs/operations/security-patches.md).
- **Fleet web has a new layout**: grouped navigation, setup steps that fold away when done, and a button beside the name that
  switches between the System, Light and Dark themes.
- **A domain page summary.** The three values above a domain's cards became a summary: serving, nameservers, DNS
  records, certificate, protection, and cache, each as a word with a note, and requests per hour for the last 24 hours
  with the day's requests, bandwidth, and share from cache. See
  [A domain page](docs/handbook/domain-user/domain-page.md#summary).
- **The edge runtime is built on OpenResty 1.31.9.1**, with NGINX security fixes for HTTP/2 and HTTP/3.
- **Less CPU per TLS handshake.** Edge workers keep parsed certificates and keys in a bounded cache, and never use one
  after its certificate changed, expired or was removed.
- **Panel search has indexes** for domains, users, and operations, busy control tables are vacuumed sooner, and the stored
  exception of a failed job is cut to 8 KiB.

### Fixed

- **Backups no longer stop after an interrupted run.** A backup that was killed left a lock in the repository, and every
  later backup and prune failed. A stale lock is now removed once and the run tried again. See
  [Backup and recovery](docs/operations/backup-and-recovery.md).
- **Adding a DNS node no longer moves `ns1` or `ns2`** to a host your registrar does not point at. Fleet keeps both names on
  the nodes that hold them.
- **Fleet no longer suggests or adds a DNS node that would get no zones.** With the default zone transfers, a host with the
  `dns` role runs no edge agent, which sets up its zones. Fleet now refuses to add one and suggests `dns-edge`. The role
  works with the Lightning Stream distribution. See [Add a DNS node](docs/operations/node-changes.md#add-a-dns-node).
- The count of matches in the last 24 hours on the security rules screen was refused by ClickHouse and never shown. The
  upgrade restarts ClickHouse once to allow it.
- **Counted usage no longer stops arriving from busy edges.** The control listener refused usage reports over 32 KB, so an
  edge with a few hundred active domains could send the same report forever. It now accepts up to 4 MiB from a verified
  edge, and the agent sends about 1 MiB at a time. Upgrade the control plane and the edge agents.
- A cell whose counter memory is full no longer loses other domains' usage. Domains that do not fit, and domains past
  20,000 in one cell, are counted as unattributed, and the cell logs `usage memory is full`. See
  [Usage counters](docs/guides/edges.md#usage-counters).
- **A request body sent over HTTP/2 without a Content-Length** is now held to the body size limit, the emergency switch for
  request bodies, and the longest request time. It used to pass all three.
- **An origin that fails from two regions is shown as unhealthy.** It stayed degraded for the whole outage when no other
  edge was left to repeat the check.
- **The Fleet map on a phone opens with its first hosts in view.** A short, wide map used to open on empty space.
- **Fleet web on a phone** no longer leaves an empty area under the menu on short pages, and tables no longer break a word
  in the middle.
- **The Hold out of service checkbox** on the Fleet web Nodes page sits next to its label again.
- **The WAF reads every request header.** It scored only the first 100 headers of a request, so an attack behind more
  headers than that was not seen. Request rules, API schema checks, and upload scanning had the same limit. A request with
  more than 1,000 headers is answered with `400`. See [Managed WAF](docs/guides/managed-waf.md).

### Security

- Grafana 12.4.18, OpenResty 1.31.9.1, league/commonmark 2.11.1, and es-toolkit 1.54.0 in the documentation site, each for
  published security advisories.

## [2.10.0] - 2026-12-20

See the [release notes](docs/operations/releases/v2.10.0.md).

### Fixed

- **Horizon stays inside its memory limit.** The change log recompile lane added in 2.9.0 kept four idle workers in
  each Horizon container, and the container was killed for memory about every 30 seconds, taking scheduled backup
  prunes with it. The lane now autoscales from one idle worker up to four while chunks wait, and the Horizon container
  limit is 1.5 GiB (`HORIZON_MEMORY`). See [Limits](docs/reference/limits.md).
- **A release reads settings that a newer release added.** During a rolling upgrade, an older worker that read a
  Platform settings group extended by the newer migration failed with "Unknown setting fields". Fields the running
  release does not know are now ignored when it reads or saves the group.
- **GeoIP freshness follows the last successful check.** The MMDB health check judged the database by its file time,
  so an unchanged database that the updater had just confirmed showed as stale. It now reads the time of the updater's
  last successful check. See [Platform settings](docs/reference/platform-settings.md).
- **A service that logs every few minutes is no longer reported silent.** The operational log collector dropped a
  log counter after one quiet minute, so `OperationalCriticalServiceSilent` fired for the edge agent while it was
  logging. Counters are now kept for an hour.
- **An assistant reply whose worker died shows as interrupted.** It stayed on **Preparing reply** for about an hour
  until the queue redelivered it. After 4 minutes it now fails with "The reply was interrupted before it finished".
- **The security release stops on a series branch created at its release.** Creating `autopatch/X.Y` at a release
  commit no longer tries to tag that release again.
- **Hub query counts are parsed at 31 bits,** so a very large count falls back to the default instead of overflowing.

### Changed

- **Fleet web has a Rollout page.** The rollout settings moved from **Upgrade** to their own **Rollout** page under
  Operate. See [Fleet web](docs/operations/fleet-web.md#rollout).
- **Fleet web field help is a tip beside the label.** Hover the question mark or focus the field to read it; Escape
  hides it.

## [2.9.0] - 2026-12-19

See the [release notes](docs/operations/releases/v2.9.0.md).

### Fixed

- **Backups run again on 2.8.6.** The 2.8.6 image installs restic 0.20, which stops when it cannot create its cache in
  the read-only home directory, so every scheduled backup and prune failed. Restic now keeps its cache in
  `storage/restic-cache` (`RESTIC_CACHE_DIR`). See [Backup and recovery](docs/operations/backup-and-recovery.md).
- **A logged domain record names its certificates by identifier.** The record cast certificate identifiers to
  integers, which turned a UUID into a number no reader could resolve. Records are corrected the next time a domain
  compiles.
- **The panels show the security patch the platform runs.** **Release** on the Overview, the menu footer, and the
  update API read the tag the core image was built from, so a security patch such as 2.8.6 no longer shows its base
  release 2.8.5. `VERSION` still stays at the base release in a patch.

### Added

- **Certificates for very large fleets.** The **Certificates** group of Platform settings gains six settings, all off by
  default so an upgrade changes nothing: several certificate authorities (ZeroSSL and Google Trust Services next to the
  configured one, each needing its external account binding in the environment) with automatic failover, several
  accounts per authority with a per-account order budget, ACME Renewal Information (RFC 9773), a renewal spread window,
  and sealing of each certificate key once to a rotated shared key instead of once per host. Revoking or removing a host
  rotates the shared key, so that host can open no key sealed afterwards. Hosts that predate the feature keep receiving
  their own envelopes. See [Managed TLS](docs/guides/tls.md#spreading-renewals-and-authorities).

- **Roll a release out in waves.** `upgrade --waves` (or `configure-rollout --mode waves`) changes the serving hosts as
  a canary host, the rest of its PoP, 5 percent, 25 percent, and the rest, then the hosts that hold state one at a
  time. Hosts of a wave run side by side within a total and a share of each pool (one role in one PoP, the hubs of a
  region), and a pool of two or more never loses its last host. After each wave Fleet waits a soak period and reads the
  error rate, the 95th percentile latency, and the lag of the changed hosts from Prometheus; a failed step or a limit
  passed halts the rollout with every later host untouched. `rollout status`, `resume`, `rollback` and `groups` run it
  from the command line, and **Upgrade** and **Inventory** in Fleet web show the same. Nodes gain a `pop` field, and an
  older inventory loads with each host as its own PoP. See [Roll a release out in waves](docs/operations/fleet-waves.md).

- **An optional Lightning Stream DNS distribution, batched zone writes, and a DNSdist packet cache.** `configure-dns-distribution
  --mode lightning_stream` stores the zones of the hidden primary in the PowerDNS LMDB backend and copies them through the
  object store to every DNS node with PowerDNS Lightning Stream, so a change reaches the nodes without NOTIFY, AXFR, a catalog
  zone, or the agent's DNS loop. It needs a distributed or external object store, adds the `pdns-lightning-primary` and
  `pdns-lightning-node` services, the read-only store identity `dns-node-reader`, a project-built `lightning-stream` image,
  the `DNSLightningStreamLag` alert, and the settings `DNS_DISTRIBUTION`, `DNSDIST_PACKET_CACHE_ENTRIES`,
  `DNSDIST_PACKET_CACHE_MAX_TTL` and `DNS_LIGHTNING_*`. The catalog and transfer distribution stays the default. Global
  reconciles and restores write zones in batches of 50 on the bulk lane in both modes. The DNSdist packet cache is off by
  default, bounded by entries and a 1 to 30 second ceiling, and never caches `_acme-challenge.` names. See
  [DNS nodes](docs/operations/dns-nodes.md#distribute-zones-with-lightning-stream).

- **A batched recompile of the change log, on its own lane.** When the record format of the change log changes,
  `cdnf:change-log:recompile` (run every five minutes by the scheduler, and by hand with `--force`, `--retry-failed`
  and `--status`) writes every domain again in chunks. One job compiles 500 to 2,000 domains (the **Recompile chunk
  (domains)** setting in the new **Change log** group, 1,000 by default) and appends them with multi-row statements. The
  jobs run on the `change_log_recompile` queue, which only they use, so they never queue ahead of a customer's change on
  `edge`. The plan is stored in PostgreSQL (`change_log_recompiles` and `change_log_recompile_chunks`), so a run resumes
  after lost workers, a chunk that runs twice appends nothing, a domain whose revision moved is left to its own
  reconcile, one oversize domain is refused alone, and a failed run keeps the log it had. Appending to the log also uses
  multi-row statements for every compile now. See [the change log](docs/architecture/change-log.md).

- **A distributed object store, and an external S3 service, for the change log.** Fleet has an `object-store` role:
  three or more nodes run SeaweedFS with Raft masters, two copies of every volume on two nodes, S3 over TLS, and a
  firewall that admits fleet addresses only. Every control node keeps one endpoint, `object-store:8333`, through a
  Caddy balancer that fails over between nodes. `object-store plan`, `add`, `remove`, `replace` and `rollback` change
  the nodes with a plan first, a node held out of the balancer until it is ready, a drain before a stop, refusals that
  protect the copies and the master quorum, and a rollback of the inventory. `configure-object-store` gains
  `--mode distributed` and `--mode external` (`--endpoint`, `--bucket`, `--region`, `--virtual-host-style`; keys in
  the vault as `object-store-external-access-key` and `object-store-external-secret-key`); Amazon S3 and Cloudflare R2
  are documented. New settings: `OBJECT_STORE_REGION`, `OBJECT_STORE_PATH_STYLE`, and the object-store node values
  Fleet renders. The store stays optional and off by default. See [the object store](docs/operations/object-store.md).

- **An optional mode where the edge agent fills its runtime store from the change log.** With
  `EDGE_STORE_FROM_CHANGE_LOG=true` (needs `EDGE_RUNTIME_STORE=true` and `EDGE_HUBS`) the agent applies each verified
  segment in one write transaction, resolves a domain record with the shared objects it names, and builds the same
  per-hostname records the artifacts give. One platform default change is one log entry and reaches every hosted
  domain. The artifact path keeps running beside it and a shadow comparison reports any difference in the heartbeat and in a
  `change_log_shadow_difference` log event. An invalid entry keeps the previous record and the rest of its segment
  applies. The heartbeat reports the applied sequence, which the control plane stores. Off by default; with it off
  nothing changes. Fleet renders the switch and a node overrides it with `--extra-env`. See
  [the change log](docs/architecture/change-log.md) and
  [runtime generations](docs/operations/runtime-generations.md#fill-the-store-from-the-change-log).

- **An optional memory-mapped runtime store for edge hosts.** With `EDGE_RUNTIME_STORE=true` the edge agent writes every
  cell's hostnames, certificates, and IP lists into one LMDB store in a single transaction per activation, and cells
  read the record a request needs instead of loading the whole runtime file into every worker. A cell with 50,000 TLS
  hostnames, which the 64 MiB JSON file cannot hold, loaded and served in a local test. A missing, damaged, or older
  store keeps the last valid state. Off by default; with it off nothing changes. New settings: `EDGE_RUNTIME_STORE`,
  `EDGE_STORE_DIR`, `EDGE_STORE_MAP_BYTES`, `EDGE_STORE_SIZE`, `EDGE_STORE_ROOT`, `EDGE_STORE_CACHE_ENTRIES`. The
  edge-agent image is now built with cgo and links `lmdb`. See [the runtime store](docs/architecture/runtime-store.md)
  and [runtime generations](docs/operations/runtime-generations.md#the-runtime-store).

- **Regional hubs relay the signed change log.** A `hub` role runs the edge agent in relay mode: it reads the log
  through the control plane, verifies every segment against the platform key and the chain, keeps a bounded disk cache,
  and serves the edge hosts of its region over mutual TLS. Agents follow an ordered list of two hubs, then the control
  region, verify the log, and report the last verified sequence; they do not apply it yet. New settings: `EDGE_HUBS`,
  `EDGE_HUB_*`, `EDGE_IDENTITY_CA_CERTIFICATE`; new option: `cdnf:edges:enroll --hub`; new Fleet role: `hub`. See
  [Regional hubs](docs/architecture/regional-hubs.md).

- **The object store is optional and off by default.** Without it, the control plane serves the change log from
  PostgreSQL through the same endpoints. Fleet turns it on when hubs exist (`auto`) or on request:
  `configure-object-store --mode auto|enabled|disabled`. New setting: `OBJECT_STORE_ENABLED`. See
  [the object store](docs/operations/object-store.md).

- **One ordered, signed change log, written beside the per-edge artifacts.** Compiling a domain now appends its record
  and the shared objects it names to a log in PostgreSQL, and a publisher writes signed, chained segments and their
  objects to a new private object store (`object-store`, SeaweedFS). An unchanged object appends nothing, and a
  platform setting change is one entry. Edges do not read the log yet. New setting: `OBJECT_STORE_ENDPOINT` and its
  keys, written by Fleet; new command: `cdnf:change-log:republish`. See [the change log](docs/architecture/change-log.md).

- **The assistant answers exact domain figures without the model.** Request totals, status codes, 502 responses,
  caching, origin health, and overall health come from the domain's figures and match **Session context**, which
  now shows **Not checked recently** for an origin without a recent health check instead of a fault.

- **The assistant investigates with read-only lookups.** For why, how-to, and diagnosis questions the model may look
  up the domain's state, its traffic by hour, request-log aggregates, and the documentation over a few bounded steps,
  then answers from what it found. Hostnames and edge IDs never reach the model.

- **Challenge measurement.** Request logs record when a browser check page was served and how long an accepted answer
  took. The **Security overview** dashboard shows **Challenge pages abandoned**, **Average solve time**, and
  **Challenge solve time** from the new `challenge_hourly` rollup.

### Changed

- **Certificate and GeoIP tunables moved from the environment to Platform settings.** A new **Certificates** group holds
  the certificate authority contact email, new orders per hour, the renewal window, the DNS challenge lifetime and TTL,
  the spread of first orders and the expiry warning; **Telemetry retention and privacy** gains the GeoIP stale
  threshold. The migration copies each value the environment held, else the previous default, so an upgrade changes
  nothing. Fleet no longer renders `ACME_ORDER_BUDGET_PER_HOUR`, `ACME_RENEW_BEFORE_DAYS`,
  `ACME_CHALLENGE_LIFETIME_MINUTES`, `ACME_DNS_TTL`, `ACME_INITIAL_JITTER_SECONDS`, `TLS_EXPIRY_ALERT_DAYS` or
  `MMDB_STALE_HOURS`; the variables are ignored after the migration. `ACME_CONTACT_EMAIL` stays for the ingress proxy and
  the first value. See [Platform settings](docs/reference/platform-settings.md#certificates).

- **Request log exports read the window once.** An export reads its rows in one query along the table's key and
  goes on from the last row written after a failure, instead of reading 1,000 rows a page. Measured on 2,000,000
  events, it reads 4 to 6 rows for each row written over whole domains, down from 41 to 44. Files now list the most recently added domain
  first, and **domains complete** counts every domain the export covers.
- **A clearer browser check page.** The page shows progress, says when the check was refused, could not reach the
  site, took too long, or needs cookies, and offers **Try again** with the keyboard focus on it. It never loops a
  visitor through the check and returns only to the page that was asked for.
- **The assistant says what failed.** A reply that timed out, was cut short, was refused, or came back in an unexpected
  form shows its own message instead of one general error. The reply deadline is now 60 seconds.

- **Views across domains read rollups only.** The platform Compression savings card and
  `/api/admin/analytics/compression` read a new hourly rollup (`edge_compression_hourly`, up to 90 days; history
  starts when the rollup is created). Paths, user agents, response time by path and the event-level cache, origin and
  DNS tables read request events for one domain only. With several domains or none selected, the cards say
  **Select one domain**, and the API answers 422 with `errors.domain_id`; `GET /api/admin/analytics/response-time?by=path`
  now returns that 422. A guard test fails when a store call reads raw events across domains.
- **The control-plane `/metrics` gauges come from a snapshot.** `cdnf:metrics:snapshot` computes them every minute and
  a scrape runs no database query. `cdnfoundry_metrics_snapshot_ready`, `_age_seconds`, `_duration_seconds` and
  `_failed_builds` show its state, and the new `ControlPlaneMetricsSnapshotStale` alert fires after five minutes.
- **Security charts in Grafana follow the dashboard range.** Attack score bands, Blocks and logs by reason, Challenge
  outcomes, Challenges solved and both Top ASNs panels read the hourly security rollup instead of 7 days of raw events.
  Run the ClickHouse migration (`make prod-clickhouse-migrate`) and reload the ClickHouse users so the Grafana reader
  can read `security_hourly`.

## [2.8.5] - 2026-12-17

See the [release notes](docs/operations/releases/v2.8.5.md).

### Changed

- **Automatic security patch branches start with `autopatch/`.** Series branches are `autopatch/X.Y`, forward pull
  requests use `autopatch/forward/vX.Y.Z-YYYYMMDD`, and the status feed is `autopatch/status`. The feed is still
  published to `security-status` for Fleet 2.8.4 and earlier, and patches already tagged on `security/X.Y` stay valid.
  See
  [Security patch pipeline](maintainers/security-patch-pipeline.md#branches).
- **Patch numbers belong to security patches.** From 2.9.0 on, a normal release from `main` is always a new minor or
  major (`vX.Y.0`), and the release tag check refuses a normal release with a patch number. A security patch
  `vX.Y.(Z+1)` can then never collide with a normal release, as one nearly did with 2.8.5.

### Fixed

- **The daily security patch run can fix OS packages inside project images again.** It records such a fix with the
  ecosystem `rebuild`, but the patch content rule refused that ecosystem, so the run of 17 December 2026 prepared no
  patch for the busybox and sqlite-libs advisories. The rule now accepts it; the release workflow still tags only after
  the scan of the rebuilt images is clean.

## [2.8.4] - 2026-12-17

See the [release notes](docs/operations/releases/v2.8.4.md).

### Fixed

- **Fleet verifies a release on networks that block the Sigstore CDN.** Fleet checks the CI signature of a release
  manifest against a Sigstore trusted root shipped in the checkout, pinned by SHA-256, so it no longer downloads
  trust data from `tuf-repo-cdn.sigstore.dev`. Where that site answers 403, Fleet 2.8.3 and earlier reported a valid
  release as a signature that does not verify. When cosign cannot load its trust material, Fleet now says the
  verifier is unavailable instead of blaming the release.
- The forward of a security patch to `dev` missed image moves that change only the digest, so `dev` kept the postgres
  image that 2.8.3 had replaced. 2.8.4 ships the 2.8.3 postgres digest, and later forwards carry such moves.

### Security

- PHP dependencies move to fixed releases for advisories reported on 16 December 2026: symfony/error-handler,
  html-sanitizer, http-foundation, http-kernel, mailer, mime and routing, guzzlehttp/guzzle, nette/php-generator, and
  vlucas/phpdotenv.
- vite moves to 8.3.7 for the panel assets and to 6.4.6 for the documentation site, for a critical advisory in its
  development server.
- The core image installs sqlite-libs 3.54.1-r1 for CVE-2026-119586.
- Carries every image fix of the 2.8.3 security patch.

## [2.8.2] - 2026-12-15

See the [release notes](docs/operations/releases/v2.8.2.md).

### Security

- Images move to patched versions within their tag lines: Grafana 12.4.17, PowerDNS 5.1.8, alpine 3.22.8, and new
  digests for caddy 2.11, php 8.5, node 26, and alpine 3.24. This fixes 361 advisories that the scan of 2.8.1 found.

### Fixed

- The Grafana contract tests pinned the exact patch version, so the automated security patch of 2.8.1 could not pass
  CI. They now pin the 12.4 tag line, and later security patches of 2.8.2 can move the patch version.

## [2.8.1] - 2026-12-15

See the [release notes](docs/operations/releases/v2.8.1.md).

### Changed

- **The Fleet machine no longer needs Docker to verify a release.** Fleet downloads the cosign v3.0.2 build for its
  system from the cosign release on GitHub once, checks it against a pinned SHA-256 before every use, and runs it
  directly. Fleet 2.8.0 still needs Docker for this check.
- **Fleet web has one Security page.** The Security patches page moved into **Security**, above the known
  vulnerabilities. The old `/patches` address opens **Security**.
- Branch protection on `main` requires the CI jobs to pass before a pull request merges.
- **Cache size of each cell.** The edge's **Cells** table shows **Cache size**, the disk the cell's content cache may
  use (`EDGE_CACHE_MAX_SIZE`, 13.25 GiB by default). The old hidden **Cache** column showed the cell's counter memory
  instead and is gone.

### Fixed

- A Fleet machine that cannot run the signature check now gets an error that names the local cause. Fleet 2.8.0
  reported it as a release that lacks proofs and offered `--accept-unverified-release`, which could not apply.
- **Edge capacity false alarm.** **Edge Capacity is degraded** on the Admin overview and the `EdgeCellCapacityPressure`
  alert fired when a busy cell's counter memory passed 80 percent. That memory fills by design and frees expired entries
  when it needs room, so it no longer counts as pressure.

## [2.8.0] - 2026-12-14

See the [release notes](docs/operations/releases/v2.8.0.md).

### Added

- **Automated security patches for the latest release.** A daily workflow checks the latest release's dependencies and
  images against the GitHub Advisory Database, OSV and Trivy. A qualifying fix becomes a candidate on `security/X.Y`
  that changes only the advisory-named dependencies, image digests and its release notes, runs the full release CI,
  and is tagged `vX.Y.(Z+1)` by the project machine user and published like any release. The fix is then brought to
  `dev` in one pull request. A public status feed on the `security-status` branch reports each run.
- **Fleet `patches` command and the Fleet web Security patches page.** Fleet checks a patch itself (the tag signer, the
  CI signature of the release, and the patch content rule) before it installs it, by hand or unattended in a
  maintenance window the operator sets. Automatic installs are off by default and pause after a failed install.
- **Security and access → Security updates** shows the latest security patch install Fleet reported.

### Changed

- Fleet verifies every release it builds a manifest for: the tag must be signed by an allowed signer in
  `security/allowed_signers`, and the CI-signed `release-manifest.json` must verify with the pinned cosign image. Fleet
  takes image digests from that manifest instead of looking them up by tag. A release published before this check
  needs `--accept-unverified-release REASON`.
- The command line, Fleet web and the unattended patch timer share one Fleet lock.
- `publish-images` refuses a release tag that breaks the release contract: a tag that is not greater than every stable
  tag in its series, a tag on neither `main` nor `security/X.Y`, or a signer that may not sign that kind of tag.
- Only the latest release receives security patches (see `SECURITY.md`).

### Security

- Predis is updated to 3.8.1 for advisory GHSA-wv76-v8xg-gx83 (quadratic RESP3 set parsing, low severity).

## [2.7.0] - 2026-12-13

See the [release notes](docs/operations/releases/v2.7.0.md).

### Added

- **Platform settings → Account limits** caps what one domain user or one domain can hold: domains per user (100),
  unverified claims per user (20), DNS records (10,000) and proxied records (1,000) per domain, firewall rules per domain
  (1,000), request rules per type (50), and API writes to one domain each minute (120, across every user and token). The
  panel, API, bulk changes, presets and imports all apply them. Over a cap the API answers `409 account_limit_reached`,
  and over the write rate `429`. The record, firewall rule and request rule caps used to be fixed in code, and the panel
  did not apply the DNS record cap.
- The domain **Firewall** tab shows how many firewall rules the domain has, like the **DNS records** and **Rules** tabs.
- **Operations** and **Audit logs** open each row in a details sheet: who made the change, the subject by name, the
  stored values in plain words, the timing, and the error for a failed operation. Audit events and subjects read as
  words (for example "Security state changed" on a domain name) instead of codes and numeric IDs.

### Changed

- The assistant answers the question that was asked. It now receives the question and the last three turns, with URLs,
  addresses and hostnames replaced by placeholders, and reads the domain's settings, its traffic (with the previous 24
  hours, status codes, top countries and origin response time) and the matching documentation together. Administrators
  also get inventory counts, queue backlog and the busiest domains by number. Its documentation search now covers the
  handbooks, troubleshooting and selected operator pages. Questions are no longer refused because their words belong
  to another topic. The assistant answers in English.

### Fixed

- On released installations every assistant documentation question failed with `assistant_evidence_unavailable`:
  the image sets the documentation version to the tag name, such as `v2.6.3`, which the version check refused.
- Every configuration change made both PoPs show **Degraded** on the admin overview for a few seconds while the edge
  activated the new bundle. An edge whose gateway is running and whose listener has been catching up for less than
  two minutes now shows **Updating**, and **Edge listeners**, **Edge configuration** and **Edge placements** in the
  system health count it as a problem only after that window. DNS publication was never affected.

- The administrator telemetry page counted events that Vector filters drop on purpose (`intentional="true"`) as
  **Discarded events since start** and showed them as a problem. It now counts only drops Vector did not intend.
- Vector no longer logs a VRL compilation warning (E620) at startup for the telemetry proof check.
- Broken input no longer ends as a server error anywhere it was found. A path ID that cannot be a record ID (letters,
  a decimal, a value past the 64-bit range, a malformed UUID) answers `404 not_found` on every API route, the edge agent
  routes and the token, log push and client script routes. An empty domain name, a dot-only DNS target, a structured
  email in a profile change, and a rule expiry or usage range that is not a date string answer `422`. Two requests that
  deploy the same domain at once no longer fail the second one. A hostile input sweep of every API route now finds no
  server error.
- `cdnf:reports:build` checks `--period` against `YYYY-MM` or `YYYY-Www` before it reads anything, and the platform
  settings commands print validation errors and exit with code 2 instead of an exception.
- Fleet refuses a damaged or foreign vault file without touching it, reports an unreadable path with exit code 3 and
  an unexpected error with one `internal error` line and exit code 6 (`CDNF_FLEET_DEBUG=1` shows the trace), and the
  Fleet web page answers malformed requests instead of dropping them.

## [2.6.3] - 2026-12-12

### Added

- `cdnf:telemetry:enforce-disk-budget` runs every five minutes. When free space on the ClickHouse disk falls under the
  new `telemetry.disk_minimum_free_percent` setting (default 15), it drops the oldest telemetry partitions until free
  space is five points higher: ClickHouse's own logs first, then raw events and 1-minute rollups, then hourly and then
  daily rollups. Today's raw events and the current and previous month of every rollup are kept.
- Metrics for the disk budget and the alerts `TelemetryDroppedForDiskSpace`, `TelemetryDiskBudgetExhausted` and
  `TelemetryDiskBudgetNotChecked`.
- A refused analytics query is logged as `analytics_query_refused` with its ClickHouse error code.

### Fixed

- Origin error notifications (`origin.errors_high`) were never sent: ClickHouse refused the query under the reader's
  `prefer_column_name_to_alias` setting, and the command took the refusal for an outage.
- `OriginFailover` fired on every PoP all the time. Edge telemetry stored an empty origin transition instead of `none`,
  and the rule and the Origin health panels counted it.
- Hourly usage rows with DNS traffic ended `corrected` (late telemetry) instead of `reconciled`. The reconciler judged an
  hour before the analytics build had run and filled it from the counters, which do not count DNS queries.
- Plain-text log lines (nginx error logs, logfmt, PostgreSQL and ClamAV) reach Loki with their level instead of `info`.
- Edge heartbeats are no longer written to a temporary file and logged as a warning at edge-control.
- Alertmanager runs without gossip clustering, which overflowed its queue with no peers.
- A PHP container start no longer fails when a compiled view is renamed during the storage ownership pass.
- A ClickHouse migration drops the system logs that are turned off and the renamed copies upgrades leave behind.

### Security

- laravel/pint, a development tool, is updated to 1.32.3 for an advisory about writing files outside the project.

## [2.6.2] - 2026-12-12

### Changed

- Release tags are signed annotated tags that GitHub shows as verified. The CI publish job refuses a lightweight or
  unverified tag before it pushes any image or creates the GitHub release. The 2.6.0 and 2.6.1 tags were pushed
  unsigned; 2.6.2 carries the same code as 2.6.1 under a verified tag.

## [2.6.1] - 2026-12-12

### Added

- An API reference page in the documentation renders the OpenAPI contract with a bundled Scalar viewer that sends no
  requests.
- The API tokens page in both panels links to the API reference.

### Changed

- The OpenAPI contract gives each operation a summary, a tag, request fields and query parameters from its validation
  rules, and response fields from its API resource.
- The documentation and README describe paid support from the CDNFoundry team.

## [2.6.0] - 2026-12-11

### Changed

- The repository moved to the CDNFoundry organization: source at github.com/CDNFoundry/CDNFoundry, documentation at
  cdnfoundry.github.io/CDNFoundry, and the project contact <cdnfoundry@gmail.com>.
- Release images publish to `ghcr.io/cdnfoundry/cdnfoundry-*`. Image labels, Fleet, the production environment
  generator, the example environment file and the alert runbook links use the new addresses.

### Added

- The `Registry migration` workflow copies every tag of the releases published before the move, with their signature and
  attestation tags, into the project registry without changing a digest or overwriting a tag.
- The Fleet web page and the documentation social card show the project mark.

### Security

- Go 1.26.12 for the edge agent, gateway and GeoIP updater (net/http advisories GO-2026-7049, GO-2026-7051 and
  GO-2026-7052).
- league/commonmark 2.10.11, for advisories published on 24 and 25 November 2026.

## [2.5.2] - 2026-12-10

### Fixed

- A Fleet upgrade reloads or restarts every service that has not loaded its current files, including one that was already
  stale before the upgrade, and applies the host network settings. The first such upgrade restarts these services once.
- Access log lines are no longer dropped by a small receive buffer, and `TelemetryLogLinesLost` reports any that are.
- The upload scanner's signature updater starts again after the update servers refuse it.
- An origin update without a host answers `422` instead of `500`.
- `CHAOS` queries are refused by DNSdist and no longer count against the DNS answer objective.

### Security

- DNSdist 2.1.4 (PowerDNS Security Advisory 2026-15).
- Laravel 13.46.0 and Guzzle 8.7.0, for advisories published on 9 and 10 December 2026.

## [2.5.1] - 2026-12-10

### Added

- Analytics and request logs accept up to 5,000 domains in one view (was 100).
- Analytics responses state the window they counted (`effective_from`, `effective_to`) and its `resolution`. Every surface
  counts each whole UTC hour a range touches, and ranges go up to 90 days.
- Log Push sends DNS queries, sends rows that reach the log store late once, and counts the ones it cannot send; the
  destination shows **Rows missed** for a day. Two settings, **Ingest margin** and **Late row lookback**, control it.
- Request log exports run on their own `log_exports` queue lane, try a failed page again, are refused with
  `export_storage_full` while stored exports are at 2 GiB, are closed after 10 minutes without progress, and say which
  limit stopped a file and what part of the window it holds.
- `EDGE_CACHE_MAX_SIZE` sets the disk that the cache areas of each cell share.
- `EDGE_AGENT_CPUS`, `EDGE_AGENT_MEMORY`, `EDGE_GATEWAY_CPUS` and `EDGE_GATEWAY_MEMORY` set the edge agent and gateway
  limits.
- Fleet raises host network settings before the bootstrap and never lowers a value an operator raised.
- Scheduled sweeps report how long they take to cover all of their items.

### Changed

- Production cells default to 1 CPU (was 0.5), the edge agent to 1 CPU and 1 GiB (was 0.25 and 256 MiB), and the edge
  gateway to 2 CPUs and 1 GiB (was 1 and 256 MiB).
- Cells do less work per request, reuse resolved origin addresses for the answer's TTL (at most 300 seconds) and recent
  country and network lookups, and keep loopback connections to their origin server open.
- The DNS drift check is sized to reach every deployment once a day.

### Fixed

- Cells now report failed TLS handshakes to telemetry. Before, no handshake failure from a real cell reached ClickHouse.
- An export whose file could not be written completely now fails with `export_storage_failed` instead of succeeding with a
  short file.
- Grafana panels count the same rollup buckets for a range as the panel and the API.
- Hourly usage counts allowed requests only, so blocked requests no longer show finalized usage as **Differs**.
- Fleet restarts or reloads a running service whose mounted files changed after a full activation.
- Revision pruning and scheduled origin checks now reach every domain and record.
- A domain reconcile no longer reloads the domain's records and certificates, and the script sighting sync reads only
  since its previous run.

### Security

- Carbon 3.15.2 (CVE-2026-140253) and Predis 3.8.0 (MONITOR parsing advisory). The remaining Predis advisory covers
  Redis Cluster transactions only; CDNFoundry configures no cluster, so the dependency audit ignores it by id.

## [2.5.0] - 2026-12-09

### Added

- A **Request logs** page in both panels: typed filters, an outcome chart that narrows the time window, rows with every
  field the viewer may see, a column picker and paging. The log APIs accept the same filters, and administrators gain
  `GET /api/admin/logs/requests`.
- Upload scanning (optional, off by default): ClamAV and native file checks per domain with Off, Observe and Block modes,
  scanner health on the edge page, and alerts for an unhealthy scanner or old signatures.
- Security updates: administrators request an update of the managed WAF or the upload scanner, and the operator deploys
  it with Fleet, which reports the image, the signed manifest and how each host ended up.
- `cdnfoundry-fleet updates check` records the newest OWASP CRS, ModSecurity and ClamAV releases for the Admin panel.
- Component updates can stop after one canary host, can load an image archive on hosts without registry access, and are
  checked on each host before they replace a serving container.
- A manual workflow builds, tests, scans and signs a managed WAF image of a release with newer rules or engine.
- The assistant can report platform-wide traffic, error and latency totals.
- Response time percentiles (P50, P95, P99) on the Analytics and Telemetry pages and in the analytics APIs.
- A Cache and origin diagnosis card and API on the domain panel's Analytics page.
- Edge events record the rule set and engine that judged a request and the upload verdict, reason and scanner. Security
  logs, log push and the WAF dashboard show them.
- The Security updates page and API list what an update image has to satisfy and the commit or digest of each upstream
  release.
- Images that compile third-party code carry its license texts, and `NOTICE` lists the components.
- Request logs can be exported as CSV or NDJSON in a background job, and administrators can turn request logs off from
  platform settings.
- Domain analytics: filter by status, country, hostname and path, click a row or chart point to narrow the page, and
  compare totals with the previous period.
- Alerts for jumps in server errors and response time.
- The cache decision for a URL is explained as a labelled prediction, checked against a real cell on shared cases.
- The domain page shows the latest change and whether it is live on the edges.
- Origin health signals are explained in the record form, and details are hidden when the health check is off.
- The assistant keeps its session context, shows history as a dropdown titled by the first question, and reveals
  finished replies progressively.
- The Admin sidebar is grouped into four collapsible sections, and the section holding the current page opens.

### Removed

- The assistant no longer offers the full cache purge and monitoring rule previews. It only answers questions; changes are
  made on the domain page or through the API.

### Changed

- The roadmap is reset to an empty, admission-ready template. The closed security and analytics programme moved to
  `maintainers/security/security-and-analytics-programme-record.md`.
- The domain log API no longer returns edge or DNS cluster names to domain users. Administrators still receive them.
- A service pool WAF change re-reconciles only that pool's domains, reports success after edges acknowledge it, and is
  refused when a domain would be left without a capable pool.
- A request is scored a second time only when a log-only rule matched.
- A new health check defaults to path `/` and a 600 second interval in the record form.
- Edge refuses zip uploads that expand far beyond their size.

### Fixed

- Log push of security events delivered every request, not only blocked or flagged ones.
- A request log export whose job dies is marked failed instead of waiting forever, so the next export can start.
- The assistant session context keeps its select and status badges inside the card.
- Pool, cell and edge names and raw placement errors are hidden from domain users.
- Origin failures are divided by the requests sent to an origin, and the cache admission budget is spent only on objects
  that will be stored.
- Memory is bounded for every list that ranks request paths and for the response time path breakdown.
- Single traffic shares and percentiles are read over the selected range; an idle Grafana panel says why it is empty, a
  quiet PoP stays visible to Prometheus, and log lines show in the Grafana logs explorer templates.
- Upload scanning keeps scanning while signatures reload, and scan slots are returned when a client abandons an upload.
- Removing managed WAF from a pool that domains depend on is refused, and update request conflicts use the documented
  error shape.
- Stored codes show as words in an opened request, and the retention, assistant and token help text is corrected.
- Layout fixes on a phone (diagnosis numbers, response time card, queue lane names, domain list) and on the sidebar
  chevron and live logs label.

## [2.4.1] - 2026-12-08

### Fixed

- The assistant stayed hidden on deployed platforms even when it was enabled in its settings.
- A Fleet rerun with a single host left to pull could upgrade other hosts before that host had its images.
- A Fleet rerun after a later failure upgraded hosts again that had already passed their health gate and were not rolled
  back.
- Release checks: the browser tests wait out the sign-in throttle, the assistant provider fixture requires TLS 1.2, and an
  SSH test stops the servers it starts.

## [2.4.0] - 2026-12-07

### Added

- Optional AI Assistant in the admin and domain panels with one configurable
  OpenAI-compatible HTTPS endpoint. It answers from documentation and scoped
  platform or domain evidence, including traffic, origins, and TLS expiry.
- Queued conversations with retained history, request limits, usage accounting,
  and confirmation before an available domain monitoring change.

### Fixed

- Failures of a deleted domain kept the platform Degraded, because no later success could resolve them. They no longer count.
- Deleting a domain now closes its unfinished operations. Before, they stayed pending until the stale rule closed them days later
  as new failures.
- The dashboard links to failed operations opened every failure, resolved ones included. The Operations list has an
  **Unresolved failures** filter, and those links use it.
- Retrying a global edge reconciliation from the Operations list raised an error and left the operation pending. Retry is now
  offered only for types that can be retried.
- Stale operations that had no error now show why they were closed.

## [2.3.2] - 2026-12-06

A test-only patch release. No product behaviour changes.

### Fixed

- The isolated-PostgreSQL qualification scripts stubbed only `delegation()` on the nameserver resolver, so after 2.3.1 made
  the allocation job ask for the delegation without requiring one, the stub fell through to the real lookup and shelled out to
  `delv` and `dig`, which have no answer in an isolated test. Both stubs now answer `delegationOrNone()` as well. CI on the
  2.3.1 push caught this.

## [2.3.1] - 2026-12-06

A patch release from a platform audit against the staging fleet. Every fix was reproduced on the running fleet or in a real
cell, carries a regression test, and was qualified locally. **The fixes are not yet deployed to the staging fleet**, which
still runs the published release; see the [release notes](docs/operations/releases/v2.3.1.md).

### Fixed

- The administrator routing view answered 500: it selected `ipv4` and `ipv6` columns the `edges` table does not have.
- The administrator DNS deployment and failed-deployment lists answered 500 while a domain retired, because the deployment
  rows outlive the soft-deleted domain row they point at. Both lists now read the domain with its trashed rows included, and
  the resource keeps the stored identifiers when a row has gone.
- A nameserver pair could not be allocated for a name the parent has not delegated yet: there was no current delegation for a
  new pair to differ from, so allocation failed instead of choosing any pair. Verification still refuses such a name.
- Laravel's and Filament's caches could never be built in production, so every request ran uncached at roughly three times the
  CPU cost. A validation rule object in `config/platform.php` made `config:cache` unable to serialize the configuration, and
  `/app/bootstrap/cache` sat on the read-only root filesystem with nowhere to write. The rule is now named by its class and
  instantiated where the rules are read, and the five PHP services get a private 16 MB tmpfs for that directory.
- An origin's `Alt-Svc: h3` header reached visitors although the cells have no QUIC listener, so every browser that honoured
  it spent a failed QUIC attempt on each request for the advertised lifetime. It is now hidden at the origin hop and at the
  visitor hop. A response header rule can still set it on purpose.

### Documentation

- The architecture and concept pages showed the control plane writing revisions into each DNS node's PowerDNS API, as if
  PowerDNS were a remote or external system. Laravel writes to one hidden PowerDNS primary beside it on the control host, and
  each node's secondary pulls the raised serial itself over a TSIG-signed transfer.
- The API reference described one list envelope; the operational administrator lists return the paginator inside `data`, so the
  cursor is `data.next_cursor` and there is no top-level `links`. Both shapes are documented, with the endpoints named.
- The WAF ruleset version in the configuration reference matched neither the code default nor the pinned image: it is
  `owasp-crs/4.30.0-modsecurity/3.0.17`.
- The container filesystems and the configuration-cache constraint are described in the services reference, the two framework
  housekeeping schedules the scheduler runs are listed in the CLI page, and the proxy guide says the edge removes `Alt-Svc`.

## [2.3.0] - 2026-12-05

Qualified locally (unit, feature, real-runtime and browser tests on a development host). Not yet run on the staging fleet; see
the [release notes](docs/operations/releases/v2.3.0.md).

### Added

- A dedicated usage database. Set `USAGE_DB_HOST`, or give a Fleet node the new `usage` role, and the usage tables
  (`usage_rollups`, `usage_coverage`, `usage_counter_producers`, `usage_counter_unattributed`) live on their own PostgreSQL
  server. Nothing changes unless it is set. Panels, the API, health and metrics show a bounded "unavailable" state while that
  server is down. It has its own backup and restore, and `cdnf:usage:copy` moves existing history with equal counts verified.
  Grafana's usage panels read it through a read-only role.
- Remote PostgreSQL for the control or usage database: `configure-database` chooses embedded, remote, node or colocated
  placement, the control plane connects over verified TLS, and `move-control-database` moves the control database to a remote
  server through a verified backup.
- Operations that never finish are closed after 3 days as failed (`operation_stale`), and failed operations are deleted 14 days
  after they finished, acknowledged or not.
- Grafana browser coverage of panel row counts and query cost budgets, and a feature matrix generated from the source tree.

### Fixed

- The administrator telemetry page answered 500 after the log row change; the rows compile again.
- Log rows show what an error event says (its edge, kind of event and reason, and `No response` for status 0) instead of its
  empty fields.
- Grafana log panels return at most 200 lines; one returned 5 MB.
- A WebSocket upgrade through a cell is switched to the origin's protocol (the `Upgrade` header is kept on an admitted request).
- A client contained by the cell gets `Retry-After` with the seconds left on its block.
- `request_duration_exceeded` is accepted in the security event reasons contract, so a heartbeat that carries it is accepted.
- `TelemetryEventsRejected` counts only lines that failed the node proof. Lines cut short or with empty fields are dropped by
  `framed_edge_syslog`, which the alert does not read.
- A request refused for its method, size or a quarantine is recorded with its country, network and client address.

### Fixed

- Requests refused by a cell's per-client request or connection limiter (`503`) are now recorded with their domain as blocked
  requests (`client_rate_exceeded`, `client_connections_exceeded`) and counted as mitigations in usage. They were dropped
  before, so a flooding client showed far fewer requests than it sent.
- The profile's maximum request duration is enforced: a request body not complete within the limit is refused with `408`
  (`request_duration_exceeded`). The limit was stored and shown but not applied.
- Fleet restarts the log collector after an activation recreates containers, so it stops following removed ones and
  `TelemetryDeliveryFailures` clears.

### Changed

- Log push deliveries are plain NDJSON with no compression: S3 objects end in `.ndjson` instead of `.ndjson.gz` and open directly,
  and HTTPS deliveries no longer send `Content-Encoding: gzip`. The rows, fields, signature (now over the plain body), cursor and
  retry behavior are unchanged. Receivers that decompress the body must stop doing so.
- A domain is shown and stored by its hostname wherever people or outside systems see it, never by its numeric key. S3 log push
  objects are written under `folder/<hostname>/dataset/...` instead of `folder/<number>/...` (existing objects stay where they are;
  new batches go to the hostname folder). The operation list gains a **Domain** column, the operations panel of the operations
  dashboard and the telemetry log rows name the domain, the managed-TLS failure notice names the domain, and the usage CSV
  exports carry a `domain` column (the hostname) in place of `domain_id` and are named `usage-<hostname>.csv`. The JSON
  API keeps `domain_id` for programs.

## [2.2.2] - 2026-12-04

### Security

- The Docker socket proxy that feeds the log collector now runs a strict, GET-only allowlist: ping, version, the container list, container metadata by ID, logs and events. Archive, export, statistics, process list, changes, attach, inspect-style environment access and every mutating call return 403. A log or event stream no longer has a server timeout, so a quiet container's stream is no longer cut every ten minutes, which Vector counted as a delivery error. Fleet treats a changed proxy template as a proxy restart.

### Fixed

- An origin configured without a backup raised a Lua error in the cell's log phase on every failed upstream request, because an unset `backup` and `failover` are stored as JSON null and decoded to a truthy value. Passive failure accounting now completes; the e2e fixture stores explicit nulls and fails if the log phase raises.
- Alertmanager could not read the metrics bearer token (`permission denied`), so no notification reached the control plane. It now joins the token's group, the same way Prometheus does, and a contract test covers both services.
- Scheduled health and the administrator dashboard failed on PostgreSQL because origin test classification read a JSON path with `pluck`. Failed origin tests that never dispatched are now counted with a plain query. This is what made the "Operational health could not be evaluated" panel and the `ControlPlaneMetricsUnavailable` alert fire.
- The Horizon dashboard at `/horizon` showed a blank page. Horizon writes its script and styles inline, and the panels' nonce-only Content-Security-Policy blocked them. The policy middleware now hands its nonce to Horizon. The dashboard stays limited to active administrators on the management networks, with a bare 403 for every other address.
- The generated `start.sh` bounds its three remaining `docker compose up --wait` calls (control dependencies, PowerDNS database, ClickHouse). A service that never turns healthy now fails the attempt instead of hanging activation, and the production observability step in CI is bounded to 10 minutes so a hang prints its log.
- Fleet waits as long for the origin-probe gate as a real node restart takes, instead of failing an apply during one.
- The attack episodes table counted only blocked requests that had a rule, so most of an episode could be missing from its Top rules column with no sign of it (issue #81). Each column now also shows the blocked requests with no value ("No rule recorded") and the named values below the five listed ("Other paths"), and the API adds `unattributed` and `beyond_top` per episode, so every column adds up to the Blocked total.
- Raised the `cryptography` dependency past three flagged advisories.

### Tests

- A new end-to-end check runs the real health publisher on a disposable PostgreSQL with both kinds of failed origin test. It reproduces the 2.2.1 crash exactly and passes on this release, which the SQLite suite could not do.

### Changed

- Dependabot patch, minor and security updates merge automatically into `dev` once CI passes. Nothing merges automatically into `main`.

### Documentation

- Brought the architecture pages in line with the running stack: every Compose service is named, the origin probe profile and volume are listed, and the data flows now cover usage counters, active origin checks, and alerts and notifications.
- Described the Docker socket proxy allowlist and how to verify it, and admitted the release validation programme into the roadmap.

## [2.2.1] - 2026-12-04

### Fixed

- A scheduled origin test that failed before any edge task existed (no fresh compatible worker, no approved address family, or the probe budget used up) degraded the whole platform's health. It is now counted with every other origin test failure as the domain's own health, never the platform's.
- Fleet's `doctor` check read the Watchdog alert with a direct host `curl` to Prometheus, which publishes no host port in production and so could never succeed. It now reads it through `docker compose exec`, like the existing reload checks.
- A transient restart of the control node's own `core` container during its own upgrade step could fail Fleet's origin-probe-policy read and block any pending config apply, including ones for unrelated edge hosts. It now retries before giving up.

### Documentation

- Recorded the 4 December staging check: the already-applied 2.2.0 upgrade (migration counts, image digests, rollback bundles, serving continuity), a storage-shape audit against the control/usage/ClickHouse model, and that the current staging fleet carries real domains, which blocks load and failure injection without a maintenance window.
- Added roadmap Part B: move usage and reporting storage to its own optional Fleet node role, the same way monitoring already can be, now that the control database's existing summaries (operations, audit log, security events, usage rollups) were confirmed already bounded by retention and compaction that was already in place.

## [2.2.0] - 2026-12-03

### Added

- Counter-backed usage. Each cell counts requests, request bytes, bytes sent, cache hits and bytes, origin requests and mitigations per domain in fixed shared-dictionary keys and closes UTC-aligned five-minute buckets. The edge agent keeps them in a durable journal (at most 2,000 reports and 10 MB) and sends them to `POST /edge/v1/usage/reports` until the control plane answers; a bucket it never saw is sent as an explicit lost marker. The control plane keeps one ledger row per producer generation (`usage_counter_producers`), adds the counts into the `counted_*` columns of `usage_rollups`, and keeps counts it cannot attribute in `usage_counter_unattributed`. Reports are idempotent: a duplicate changes nothing, a late report fills its gap, and a restart is a new generation. `cdnf:usage:reconcile` (hourly at minute 35) marks an hour `complete` or `partial` and compares the two paths: agreement within 1 percent makes the row `reconciled`, a difference is recorded and never resolved silently, and counters that cover an hour the analytics path missed supply its values. Apply the migration `2026_12_03_000100_add_usage_counter_ledger`. Usage stays an operational measure, not an invoice-grade record; DNS usage is not counter-backed.
- Both usage cards in the panels show a **Cell counters** strip and one state word per interval: Finalized, Reconciled, Differs, Counted or Corrected.
- `EDGE_USAGE_COUNTERS_DISABLED=true` stops counting on a cell. The cell keeps serving and reports no generation.
- Alerts `TelemetryBufferFull` and `UsageCountersDisagree`, and the gauges `cdnfoundry_usage_counter_open_gaps` and `cdnfoundry_usage_counter_disagreeing_rows`.
- Fleet `reconcile-origin-probe` starts or stops only the origin probe worker to match the platform policy.
- A test that fails when a migrated table has no dataset class in the data model, and a recorded growth audit of the other tables.

### Changed

- `TelemetryBufferNearLimit` and `OperationalLogBufferNearLimit` divide by the capacity a Vector disk buffer can use (its maximum minus one 128 MiB data file) instead of its maximum. A full buffer drops new events without a discard metric, so `TelemetryEventsDropped` cannot see that loss.
- The administrator Telemetry page isolates a failing analytics section instead of failing the page, and both panels keep stored usage and the domain list while ClickHouse is down.

### Fixed

- A placement row that never had an active cell violated `domain_edge_cells_target_check` when an edge had no cell in the target pool, which failed the reconcile job and produced no artifact. Such a row is now dropped.
- The Telemetry usage table coloured a reconciled interval as a warning.


### Added

- Cell heartbeats report the SHA-256 fingerprint of their active named IP lists, without list contents or client addresses. Invalid version reports preserve the last valid report.
- A failed scheduled origin check is confirmed by one other edge before it counts. The result separates a worker failure (unknown), a regional failure and an unconfirmed failure (degraded), and a confirmed origin failure (unhealthy), and lists groups nobody could probe as not monitored.
- Origin checks use one representative edge from each of a few reachability groups (an optional edge Probe group label, else the continent) instead of every edge: a scheduled check uses at most the configured number of groups, a manual test uses one edge, and a group with no usable edge is reported as not monitored.
- A platform switch for active origin monitoring (`origin_monitoring`): off for new installations, on after an upgrade only where a scheduled check already existed. Off stops scheduling, cancels queued checks, refuses manual tests unless allowed, and shows each origin's active signal as disabled; passive detection and failover are unchanged. The group also holds the shortest interval, the representatives per origin and the probes per account per minute.
- Diagnostic headers have a per-domain choice (Inherit, On, Off) and a platform force-off override. The effective decision travels in the signed snapshot, and a rollback restores the domain's choice. Diagnostics add `cdnf-diag-origin-status`; the origin role, transitions, errors and the security reason are no longer sent in any response header.
- Public response headers: a platform setting group (`public_headers`) for a configurable prefix, a PoP label and an on/off switch. Every proxied response carries a per-request reference equal to the logged `request_id`, the cache decision, the PoP label, and a mitigation marker on edge refusals. The edge removes headers under the prefix that a client, an origin or a response rule supplies, and a response rule cannot name one. The prefix travels in the signed snapshot and applies without a restart.
- Possible false positives: the domain security tab and `GET /api/domains/{domain}/security/false-positive-candidates` list client keys that a rule blocked and that then solved a challenge. Cells now log a solved challenge as an allowed request with reason `challenge_solved` and the client key of the challenged request.

### Changed

- Responses the edge writes itself (blocks, refusals, malformed or oversized requests, an unknown host, origin failures) use one neutral page with a reference, JSON for non-browser clients, no body for HEAD, and no product or runtime name. An origin timeout is a 504 and any other origin failure a 502. The `Server` header is no longer sent. The challenge cookie is `_chk`, its path `/.chk/verify`, and its element and script names are neutral; the previous cookie and path are still accepted.
- Fleet `apply-config` activates a host narrowly when its change is only the firewall rules (the firewall step alone, no container or migration) or only documentation and scripts (a directory swap). Every other change keeps the full activation.
- Fleet shows a service-level plan for `apply-config`: for each changed host, the services and the minimum safe action (none, firewall, file, reload, restart, recreate, node-wide), computed from digests of the files, environment keys and Compose service hashes the host last ran. It prints no value. Execution still activates a changed host as a whole.
- The generated `firewall.sh` rebuilds its chains in an alternate chain and swaps the jump, so the filter is never empty during an update. Rerun `start.sh` or `firewall.sh` on each host; the first run retires the old chain names.
- Usage is stored sparsely with a coverage record per hour. An hour with edges and no telemetry is `incomplete` instead of a final zero, `cdnf:usage:finalize` catches up every missed hour, a rebuild that changes a finalized hour is recorded as a correction, and usage rows keep the domain name and owners from when they were written and are no longer deleted with the domain. `GET /api/domains/{id}/usage` returns `meta.coverage`. Apply the migration `2026_11_30_000400_add_usage_attribution_and_coverage`.
- Origin health is one state per origin role (`healthy`, `unhealthy`, `degraded`, `pending`, `unknown`, `stale`, `disabled`) computed from separate scheduled, manual and passive signals, in the panel and in `origin_health` of the record and `GET .../origin/health` (`status` is kept, `state` and `roles` are new). A passive failure no longer replaces a test result, evidence expires, and an edited origin makes it stale. Apply the migration `2026_11_30_000200_add_origin_signals_to_dns_records`.
- New origins default to **Verify origin TLS: off**, in the domain panel and the API (`verify_tls` may be omitted on create). HTTPS without verification encrypts but does not authenticate the origin. An explicit value is always kept, an omitted value on update keeps the stored one, and stored origins are unchanged.

### Added

- The security events list pages by cursor through the whole 24-hour window instead of stopping at 500 rows (`limit`, `cursor`, `meta.next_cursor`), and each event carries a decision trace: the stage, rule references, shadow rules, matched managed rule IDs and scores, with the signals the cell does not log named as unavailable. A **Trace** action opens it in the panel.
- Cells log a keyed client hash (`client_key`) and the snapshot sequence on mitigated and shadow-matched requests (15 bytes a line, none on others); apply the ClickHouse migration `2026_11_27_edge_event_decision_trace.sql` and restart Vector before the cells. The events list filters by `client_key`.
- Attack episodes: `GET /api/domains/{id}/security/episodes` and `/security/client-keys`, and an **Attack episodes** sheet on the Security events tab. The security alert now sends one notification per attack (it ends after 5 quiet minutes) instead of one per hour, and `cooldown_minutes` in `GET /security/alert` is replaced by `episode_quiet_minutes`.
- Cells report the WAF engine and Core Rule Set commits they were built from. The Cells list shows whether they match the pinned versions, and the `CellRulesetDiffers` alert fires when they do not. The Service pools list shows the same state for each pool.

- A WAF verification baseline: versioned CRS regression, evasion and 10,300-request clean corpora, a harness that replays them against a real cell at every protection and paranoia level, and a latency and CPU matrix. See [WAF verification baseline](docs/operations/waf-verification-baseline.md).
- Blocked and scored requests list up to eight matched CRS rule ids in the new `waf_rule_ids` field, and `waf_rule_id` names a matched rule instead of the blocking evaluation `949110`. Apply the ClickHouse migration `2026_11_25_edge_event_waf_rule_ids.sql` before starting updated Vector instances.
- Managed WAF rules and categories can be turned off only for a path prefix or a method (`tuning.scoped_exclusions`), in the domain WAF dialog and the API.

- Custom and platform rules can run in shadow mode, recording `would_block` and `would_challenge` events without changing a response, and can carry an expiry that the cell enforces by its own clock. Rollback keeps both.
- Rules show how many requests they matched in the last 24 hours, enforcing and shadow separately, from a new hourly ClickHouse rollup. `POST /api/domains/{id}/security/rules/estimate` estimates what a rule would have matched over the stored request fields and labels the result partial. Apply the ClickHouse migration `2026_11_26_edge_event_shadow_rule.sql` before starting updated Vector instances.
- Named IP lists: up to 5 per domain with 10,000 addresses or networks each, managed in the panel and at `/api/domains/{id}/security/ip-lists`, and used from firewall rules with the field `client_ip_list`. Cells search compiled ranges in 1 to 3 µs at p99, and the agent refuses a corrupt or over-budget list while the previous one keeps matching.
- Platform rulesets roll out in stages: `shadow`, then a chosen subset of domains, then all (`rollout_stage` and `enforced_domain_ids`).

- Rate-limit rules count in sliding windows (`window`), by cookie value, query argument, ASN, country or a combination of two keys (`key_name`, `second_key`, `second_name`), over periods up to 24 hours, and can count only responses with chosen statuses (`count_statuses`) so failed logins are counted and successful ones never are. `scope: shared` divides the threshold by the number of cells serving the domain. A limited request answers 429 with `Retry-After`, and a JSON body for clients that do not ask for HTML. Shared 1-hour and 24-hour windows aggregate bounded heartbeat summaries into expiring client-key mitigations; propagation and counts remain approximate.

- Shadow platform reputation: a domain can opt in (`PUT /api/domains/{id}/reputation-sharing`), cells report their heaviest offending clients, and the control plane keeps a decaying band per client for administrators (`GET /api/admin/client-reputation`). It changes no request. Migration `2026_11_29_000100_create_client_reputation_shadow_tables` is expand-only.

- The API schema checks JSON request bodies (type, required, enum, string length, unknown fields, nested objects and arrays) and cookie parameters. The new violations are `invalid_body` and `unknown_field`, and the events `schema_invalid_body` and `schema_unknown_field`. The schema is bounded in depth, fields and enum values, and nothing is blocked unless a rule says so.

- JWT validation at the edge for chosen paths: RS256 and ES256 public keys uploaded by the customer (no key fetching), expiry, not-before, issuer and audience checks, per-key end times, the rule field `jwt_valid`, the event `jwt_invalid` and the rate-limit key `jwt_subject`. Migration `2026_11_29_000200_add_jwt_validation_to_domains` is expand-only.

### Fixed

- Fleet control-plane startup waits up to 300 seconds for recovered upstreams to clear an existing unhealthy status, while stopped services, failed Docker queries and deadline expiry still fail activation.

- Domains with no named IP lists now activate correctly when the control plane encodes the empty set as `[]`. Solved challenges are explicitly non-escalating telemetry.

- Rate-limit rules that count responses now count: the pending count was lost when the request moved to the cache or proxy location, and a key whose mitigation marker found no room in the domain's share was not blocked before the request.

- A cell with more than 100 noisy domains no longer reports the same first hundred forever. A cell lists up to 1000 domain and reason entries, and the agent sends 100 per heartbeat, the domains reported longest ago first, so 200 domains under sustained attack are all reported within two heartbeats.

### Security

- On cells with more domains than the 100-entry rate-limit floor can serve, domain shares shrink to an equal part instead of oversubscribing the shared dictionary, so one domain's keys cannot evict another's.
- Rate-limit rules no longer let client keys through once a domain's counter share is exhausted: untracked keys share one bounded overflow counter per rule and window, held to the rule's threshold.

## [2.1.5] - 2026-11-25

### Added

- Administrators can remove a disabled, drained edge after confirmation. Active or assigned edges remain protected.
- The documentation homepage and README include project sponsorship links.

### Changed

- DNS deployment failures record a class and the time of the first failure (migration `2026_11_30_000100_classify_dns_deployment_failures`, expand-only). A PowerDNS `422` on a customer's zone content no longer degrades platform health and shows as `failure_class: customer_content` in the deployment API; platform failures degrade it after 2 minutes, a pending row after 10, and a surge of 20 rejections in 15 minutes counts as a platform fault. `cdnfoundry_dns_deployments_drifted` now counts platform faults only, and `cdnfoundry_dns_deployments_customer_rejected` is new. `cdnf:dns:repair-drift` checks platform failures first.
- Fleet uses signed IPFire location data by default and refreshes country and ASN databases daily. Custom MMDB sources remain supported.
- Cells reopen GeoIP database handles after an update without restarting.

### Fixed

- Browser challenge proofs work on domains that allow only GET or HEAD, including Under Attack mode. The internal proof POST is exempt from domain and incident method restrictions; ordinary requests keep their configured method restrictions.
- The IPFire updater uses the patched Alpine runtime.
- The CSV dependency is updated to 9.29.1 to address GHSA-m9j4-54gj-jvf8.

See the [v2.1.5 release notes](docs/operations/releases/v2.1.5.md) for deployment, rollback, and qualification limits.

## [2.1.4] - 2026-11-22

### Added

- Redirect rules on a domain, in the new **Rules** tab and at `/api/domains/{domain}/request-rules`. A rule has up to five conditions from the firewall-rule builder and redirects to a fixed URL, the same path on another host, or the path with a prefix replaced, with 301, 302, 307, or 308. The edge decides them from the signed snapshot after every security stage, and never sends a redirect to the address a request already has. Presets write the www to apex, apex to www, and moved-path redirects. The access log names the rule that acted (`request_rule`). See the [request rules reference](docs/reference/request-rules.md).
- URL rewrite rules in **Rules > URL rewrites**: the path sent to the origin is kept, set to a fixed path, or has a prefix replaced (an empty new prefix removes it), and the query string is kept, removed, or set. The visitor's URL, the cache key, and URL purge stay on the address the visitor asked for. A path with a `.` or `..` segment, also percent-encoded, is refused on save and never sent by the cell. Presets remove or add a path prefix before the origin.
- Header rules in **Rules > Headers**: set or remove request headers sent to the origin and response headers sent to the visitor, on cache hits too. Every matching rule applies in order, with up to 10 changes per rule and 50 per request. Framing, hop-by-hop, forwarding, encoding, and `X-CDN-`/`X-CDNF-` headers can never be changed. Presets add security headers, hide origin software headers, and allow cross-origin use of static files.
- Cache rules in **Rules > Cache**: bypass the cache, or set the edge TTL, the browser TTL, and whether origin cache headers are respected, for matching requests. The first matching rule applies and its outcome is part of the cache policy. Presets cache static files longer and bypass the cache for admin paths or signed-in visitors.
- A redirect can send a request to the same address over HTTPS, and two more redirect presets write it (**Redirect HTTP to HTTPS**) and send several hostnames to one host.

### Changed

- Cache path rules moved to cache rules. The upgrade migration turns each stored path rule into a cache rule in the same order (a prefix becomes **Path starts with**, a suffix **Path ends with**), and `PATCH /api/domains/{domain}/cache` now refuses `path_rules`. The cache settings sheet points to **Rules > Cache**.
- The domain page's **Custom rules** tab is now **Firewall rules**, with the same rules and API paths (`/api/domains/{domain}/security/rules`). The documentation and the security dashboard use the new name.
- An edge cell no longer runs ModSecurity inline on requests whose WAF mode is off: domains with the WAF off, requests the scoring step already decided, and requests a `skip_managed` rule exempts. ModSecurity switched its own engine off in phase 1 for them, but libmodsecurity applies that switch only from the next phase, so every remaining phase-1 CRS rule still ran. A cached request with the WAF off now costs about a quarter of the CPU it did. Requests whose score could not be computed are still inspected inline, unchanged.
- An edge cell parses the inline CRS rule set once instead of once per cache location. A cell starts in about 2.6 seconds instead of 7.4, and an idle cell uses about 105 MiB instead of 211 MiB.
- The WAF scoring step skips the CRS response rules: it answers with its own redirect, so no client response ever passed through them. The logging phase still runs, so a detection keeps its sanitized audit summary.
- The edge runtime uses jemalloc instead of musl's allocator. ModSecurity's string handling made allocation about a third of a WAF request's CPU; a WAF request now costs about 30 % less CPU and a cell about 30 MiB less memory.
- The edge access log goes to Vector only. The copy on the container log cost dockerd about half a core at 4,600 requests per second on one cell, and the operational log collector parsed every line only to drop it. `EDGE_ACCESS_LOG_STDOUT=true` restores the copy; a cell that cannot resolve Vector at startup still falls back to it.
- ClickHouse no longer keeps `system.background_schedule_pool_log`, and `system.error_log` and `system.query_metric_log` expire after three days like the query log.
- A production control-plane container builds Laravel's configuration, route and event caches and Filament's component and icon caches when it starts. Every FPM request had started the framework from scratch and scanned the icon sets: a trivial request took about 90 ms of CPU and now takes about 30. A container that cannot build them says so and serves without them.
- The sizing calculator checks whether one cell can carry the busiest domain (`--busiest-domain-rps`, `--cell-cpus`) and uses about 3,000 DNS queries per second per vCPU instead of 8,000: the earlier figure counted DNSdist's empty truncated replies as answers. See the [performance audit](docs/operations/performance-audit-2026-11-21.md).
- The production ClickHouse health check runs the same authenticated `SELECT 1` over the local HTTP interface instead of starting `clickhouse-client` every 10 seconds.

## [2.1.3] - 2026-11-15

Closes edge security gaps: managed-WAF body scoring, per-domain rate-limit budgets, IPv6 prefix counting, and distributed-evidence escalation. See the [release notes](docs/operations/releases/v2.1.3.md).

### Added

- The admin Customers list gains an Owner column and a nameserver verification filter.

### Changed

- Domain pickers in the admin panel list verified domains only, so a name that several users have claimed is no longer listed more than once.

### Fixed

- The browser challenge keeps a visitor's token when their address changes inside an IPv6 prefix or their browser updates. A token and a seed are bound to the client key (an IPv6 address counts under its prefix, as in rate limiting), not the exact address and User-Agent; `EDGE_CHALLENGE_BIND_USER_AGENT=true` restores the stricter binding. The proof-of-work difficulty is configurable per cell with `EDGE_CHALLENGE_BITS` (12 to 24, default 16). Tokens are still per cell.
- The admin edge page shows how many client connections are open across the edge's cells and how many connections the gateway has served since it started, so a gateway active count of zero can be told apart from a gateway that has seen no traffic. A cell no longer counts the agent's own status request as an open connection, so an idle cell reports none.
- Security events from busy cells are reported fairly. A cell reported only the first 20 domain and reason pairs it happened to see, the agent kept the first 20 across all cells, and the control plane refused more than 20, so a noisy domain could keep other domains' events, escalation evidence and alerts out for an hour. A cell now sends up to 100 entries with every recently active domain getting a slot before any domain gets a second, reports how many domains did not fit (`security_domains_dropped`), and the agent sends only entries whose total changed. The control plane accepts up to 200 entries and counts the excess instead of failing the heartbeat.
- **Back up now** on a fresh S3 bucket no longer fails with `repository does not exist: unable to open config file`: the control backup initialises a missing restic repository before its first snapshot, and still refuses to touch one that exists but cannot be opened.
- The Analytics focus filter on the admin Traffic and telemetry page no longer shows "Analytics unavailable" for the Traffic, Cache and DNS focuses. Their ClickHouse queries ordered by a name that is both a stored column and an aggregate alias, which ClickHouse rejects while `prefer_column_name_to_alias` is on.

### Security

- Fixed a managed-WAF bypass: a request body without a `Content-Length` header (an HTTP/1.1 chunked body or an HTTP/2 body) was never read for scoring, so the scoring step saw only the address and headers, returned a clean score, and switched off the inline inspection that would have caught it. The body now comes from Nginx whatever its framing, whether it sits in memory or a temporary file, and inline inspection is switched off only after a score exists for the complete request. A body over the limit is refused with `413` with or without `Content-Length`, and an unreadable or compressed body is refused (`400`, `415`) on a blocking level. If the scoring step fails, the request is inspected inline and recorded as `scoring_failed`. The `waf_body_limit` telemetry field now also reports `inspected`, `no_body`, `unreadable`, `unsupported_enc`, and `scoring_failed`, and the new security reasons are `waf_body_unreadable`, `waf_body_encoding`, and `waf_inspection_failed`. ModSecurity's non-file body limit now matches the 1 MiB inspection limit. See [Managed WAF](docs/guides/managed-waf.md#request-bodies).
- Fixed cross-domain interference in a cell's rate limiting: the counters and mitigations of every domain shared one dictionary, so a flood of distinct client keys against one domain evicted another domain's counters and active blocks. Each domain now has its own entry budget inside `rate_rules` and `traffic_limits` (an equal part of half the dictionary, with a floor), mitigations keep a separate budget from counters, and a domain past its share stops counting extra keys and records the new `rate_limit_state_full` event. Both dictionaries grow from 16 MB to 32 MB per cell. `waf_inspection_failed` and `rate_limit_state_full` never escalate a domain's automatic security state. See [Security](docs/guides/security.md#rate-limit-rules).
- Fixed IPv6 rate-limit evasion: the gateway grouped IPv6 clients by /64, but a cell counted each full /128, so a client could rotate addresses inside its prefix for a fresh allowance. Rate-limit rules, the baseline per-client request and connection limits, the challenge issue limit, and Nginx's own per-client limits now count an IPv6 client under its prefix (64 bits by default), and an address written two ways or as IPv4-mapped IPv6 is one client. `EDGE_IPV6_RATE_PREFIX` sets the prefix length and `EDGE_IPV6_EXACT_CIDRS` lists networks that keep per-address counting. See [Security](docs/guides/security.md#rate-limit-rules).
- Fixed automatic security escalation tightening a domain for every visitor because of one client. Fifty escalating events in five minutes, even from a single address, moved a domain to `suspected` and applied the `protected` limits (half the request rate, a 4 MiB body ceiling, and more) to everyone, and `client_rate_exceeded` fed itself. A cell now contains a client that causes 20 escalating events in a minute with a five-minute local ban (`client_temporarily_blocked`, never itself escalating), and reports how many distinct clients caused the events. The control plane escalates a domain only when the rate threshold is met and at least 10 distinct clients took part. Cells that do not report clients (older agents) give no evidence and never escalate a domain, so upgrade cells with the control plane. The reasons that never escalate now live in `security-event-reasons.json` (`non_escalating`) for both the cell and the control plane. See [Security](docs/guides/security.md#security-state).

## [2.1.2] - 2026-11-14

Limits an unverified domain to DNS records and keeps PostgreSQL small. See the [release notes](docs/operations/releases/v2.1.2.md).

### Added

- `cdnf:usage:compact` sums hourly usage into daily rows after 35 days and daily rows into monthly rows after a year, with the same totals, so `usage_rollups` stops growing by a row per domain per hour.
- `cdnf:history:prune`, `queue:prune-failed`, and `sanctum:prune-expired` run daily: finished edge tasks, cache purges, certificate orders, expired name holds, old failed jobs, and expired tokens no longer accumulate in PostgreSQL. New retention settings control the windows. A migration adds the settings, the `month` granularity, and the supporting indexes.

### Fixed

- Deleting a domain no longer turns Authoritative DNS and DNS deployments degraded while its zone waits for retirement: a pending retirement is the plan, so only failed retirements and real pending deployments count as drift, in the health page and the `cdnfoundry_dns_deployments_drifted` metric.
- The Fleet web Backups form now takes the S3 access key ID and secret access key, which it saves into the vault without showing them again.
- A domain whose nameservers are not verified can only be given DNS records: the WAF, security, cache, TLS, proxy, analytics, and log pages are hidden, the API answers them with `409 domain_not_verified`, and Geo-DNS and proxied records are refused until verification.
- The attack score, action, country, and network breakdowns on the domain Analytics page now include events stored before the `security_hourly` rollup existed (a ClickHouse migration backfills them).
- Next now works on the domain Security events list.
- Analytics breakdown and recent-event tables no longer cut off headings such as "Mitigated share", DNS response names, or client addresses.
- The System DNS identity "Add" buttons read "Add nameserver" and "Add pair" instead of printing the tooltip markup.

## [2.1.1] - 2026-11-14

Fixes an upgrade from 2.0.8 that stopped in `clickhouse-migrate`. See the [release notes](docs/operations/releases/v2.1.1.md).

### Fixed

- A Fleet rollback now runs the health gate on the restored release and reports a node that fails it, instead of
  counting a successful `start.sh` as a rollback. The control gate also checks that the administrator panel answers.
- Fleet validation refuses a host that holds files outside any release (a `compose.*.yml` overlay or a `hotfix`
  directory), because swaps and rollbacks would silently drop them.
- The ClickHouse migration that adds `edge_events.security_rule` now runs before the `security_hourly` view that reads it,
  so upgrading a 2.0.8 database no longer fails with `UNKNOWN_IDENTIFIER`.
- The ClickHouse upgrade qualification starts from the previous release's own schema.

## [2.1.0] - 2026-11-14

Adds notifications, log push, an incident profile, and a typed rule engine with rate limits, managed-WAF tuning,
platform rulesets, leaked-password, sensitive-data, AI-prompt, API-schema, and client-side protections. Domain users get a
traffic dashboard and administrators can log in as a domain user. See the
[release notes](docs/operations/releases/v2.1.0.md).

### Added

- Notifications: one `notifier` container delivers alerts and domain events to Telegram, Discord, Slack, and an
  administrator-only signed webhook. Administrators and, when a platform switch allows it, domain users add their own
  channels, with per-channel rate limits, digests, and automatic pausing after repeated failures.
- Log push: when an administrator allows it, a domain user sends the HTTP requests, security events, and DNS queries of
  their own domains to an HTTPS endpoint or S3-compatible storage. One shared `log-pusher` worker reads each
  destination's own rows from ClickHouse by cursor; nothing runs per domain, and serving and central telemetry are
  unaffected.
- Incident profile: a domain user turns on one time-limited bundle of protections for their own domain (tighter limits,
  firewall blocking, restricted methods and body size, a browser challenge). It expires on its own, ends early in one click,
  travels as a single overlay with no configuration revision, and is audited. The cell enforces every protection, including a
  proof-of-work challenge, and ends the profile by its own clock.
- A private Alertmanager receiver in the control plane. It stores nothing and queues one message per alert group.
- Typed custom security rules: conditions on request fields, five actions, preview and reorder endpoints, presets
  (user agent, hotlink), and per-cell fixed-window rate limits.
- Managed WAF scoring: an attack score on every request event, attack-score rule fields, a catalog of adjustable managed
  rules, and per-domain adjustments applied in the cell.
- Platform rulesets that administrators apply to all domains or a chosen list; they run first and carry their own reasons.
- Security events and analytics: mitigated requests with the rule behind each, a Security events tab with create rule and
  create exception, security analytics, and an alert when mitigated requests reach a domain's threshold.
- Leaked-password check, sensitive-data logging, AI-prompt scoring, API schema checks, and report-only CSP with
  client-side script and connection reports, each stored per domain and edited on the domain page.
- Cache path rules and cookie name prefixes in the domain cache policy, with analytics cookie presets.
- Domain users see traffic, what needs action, and every domain on the dashboard. Administrators can log in as a domain
  user; the session is marked, audited, and cannot create tokens or change passwords.
- Fleet web forms show an example in every input; a browser crawl enforces it.
- Grafana: attack-score, reason, client-report, and custom-rule panels, alert deliveries on the control plane
  dashboard, and fixed ranges for hourly and daily series so no panel is empty on a short range.

### Changed

- Notification channels replace the single alert webhook; see Removed.

### Removed

- `ALERT_WEBHOOK_URL`, the Fleet `alert-webhook` command, and the Fleet web alert webhook field. Add notification
  channels in the panel instead.

### Fixed

- A signed-in administrator who opens `/app` is sent to `/admin` instead of a 403 page.
- The Grafana browser suite scrolls and draws every panel before it checks one, so panels below the first screen are
  no longer skipped.

### Security

- Laravel framework 13.42 clears the task output injection advisory.

## [2.0.8] - 2026-11-12

Locks the control surfaces down by default, separates automatic security state from configuration revisions, shows
download and upload volume, and adds history and liveness detail to the domain and edge screens. See the
[release notes](docs/operations/releases/v2.0.8.md).

### Added

- A default-deny host firewall in front of every internal listener, and management networks that limit who reaches the
  admin panel and admin API (added and removed one entry at a time). The customer panel, customer API, and status page
  stay open.
- A strict Content-Security-Policy; wildcard CORS is refused.
- Automatic security state is delivered to cells as an overlay instead of a configuration revision. Each cell enforces the
  stricter of the snapshot and the overlay.
- A domain History tab of operator and automatic events, and a one-line summary on each configuration revision.
- Download and upload volume by edge, cell, domain, and country, in the API and the usage dashboard.
- Edge screens show when control last heard from an edge and whether it is serving, as two separate facts.
- Gateway handshake failures are reported to telemetry by reason, and ModSecurity verdicts and the raw request path are
  logged.
- Fleet doctor and the panel health page report alerts that have no receiver as a failed check, and a control install
  takes and verifies its first backup before it reports ready.
- Analytics for all of a user's domains, with range and domain filters.

### Changed

- Requests that carry a cookie bypass the cache unless the cookie name is ignored, and repeated query parameters keep the
  client's order in the cache key.
- Security events keep one record per domain, edge, reason, and hour; old events and operations are pruned.

### Security

- The core image is rebuilt on PHP 8.5.12 and ships `docker/php/cdnfoundry.ini`: `expose_php`, `display_errors`, and
  `session.upload_progress.enabled` are off, so no response carries `X-Powered-By` or an inline PHP error. Errors go to
  the container log.
- Public listeners no longer name nginx or PowerDNS versions, every core process runs as `www-data`, and the default
  avatar is drawn locally instead of calling a third-party service.
- The OpenResty and production nginx images upgrade `libxslt` to 1.1.43-r4, and the Go agents and gateway build on
  Go 1.26.11.

### Fixed

- A ClientHello split across TLS records is reassembled, and gateway refusals are counted by reason.
- Edge liveness is recorded before advisory heartbeat entries are checked, so an invalid entry no longer rejects a
  heartbeat.
- A published endpoint stays in DNS while its gateway takes a new revision.
- A domain's own protections no longer count toward an automatic security state change.
- Loki labels keep to a fixed set, and the admin overview no longer overflows phones.

## [2.0.7] - 2026-11-10

Hides edge diagnostic headers by default, lets administrators acknowledge reviewed failures, fixes managed WAF on a
service pool, and makes the admin overview and telemetry drill-downs show real detail. See the
[release notes](docs/operations/releases/v2.0.7.md).

### Added

- Platform setting `proxy_defaults.diagnostic_response_headers` (off by default) controls the `Server` and `X-CDNF-*`
  response headers on proxied responses. The `Server` header no longer carries a version.
- Acknowledge a failed operation (Operations page, bulk action, and `POST /api/admin/operations/{operation}/acknowledge`)
  so a reviewed failure stops raising Degraded. A later success of the same operation type for the same domain also
  resolves it.
- Detail tables behind every dashboard drill-down on Traffic and telemetry (traffic, cache, origin, DNS).
- The admin Overview now also shows a Platform inventory (domains, proxied hostnames, certificates, ready cells, WAF
  coverage, release, nameservers), the traffic and error charts, edge health, cache, DNS, queue lanes, and data freshness.

### Changed

- Timestamps no longer print the timezone offset or name; the platform setting defines the zone.

### Fixed

- The Global traffic and Global DNS tables fit their panel with fixed columns instead of scrolling sideways.
- Admin dashboard charts and totals stopped at the last complete hour, so they trailed real time by up to an hour
  (more with a half-hour timezone). The hour in progress is now charted and labelled "so far".
- The failed-operations tile and `cdnfoundry_operations_failed_recent` counted failures that were already recovered
  or acknowledged.
- Enabling managed WAF on a service pool failed with "The waf runtime version field is required"; the release is now
  filled from the pinned image when the toggle is switched on.

## [2.0.6] - 2026-11-10

Makes Geo-DNS and the Grafana dashboards work on a fresh fleet, and adds automatic nameserver checks, registration
expiry, and a delete action for domains. See the [release notes](docs/operations/releases/v2.0.6.md).

### Fixed

- Geo-DNS always answered the default: production required a verified GeoIP database but Fleet configured no
  checksum, so nodes kept an empty placeholder. The default provider `dbip-npm` verifies the registry's SHA-512.
- Vector exported the `cdnf` metrics as `_cdnf_...`, so the recording rules and most DNS and edge dashboard panels
  were empty. The exporter no longer sets an empty namespace.
- The PoP logs panel failed for All PoPs because its LogQL selector matched only empty values.
- The edge gateway closed an unrouted plain-HTTP connection without an answer, so synthetic probes always failed. It
  now answers `421`.
- The blackbox DNS probe (`probe.cdnfoundry.invalid`) was counted as customer traffic, inflating DNS query and
  REFUSED figures by about half. Vector now drops it from DNS telemetry.
- Solid danger buttons failed contrast in light mode.

### Added

- Delete domain in the domain page menu.
- Scheduled nameserver checks for pending and active domains, with un-verify after three confirmed changes.
- Registration expiry in both panels and the API, with a warning window and reminders.
- A Domain monitoring settings group.

## [2.0.5] - 2026-11-09

Makes a fresh Fleet install complete by itself and fixes the zone transfer, the pair names, and the missing logs
that kept a new fleet from answering DNS. See the [release notes](docs/operations/releases/v2.0.5.md).

### Fixed

- A PowerDNS node could never pull zones from the primary: it sat only on an internal network, so every transfer
  failed with `Network is unreachable`. It now also joins the egress network.
- A customer nameserver pair name typed with capital letters failed the PowerDNS read-back and rolled the whole
  platform DNS identity back. Pair names are now lowercased.
- Central logs stayed off after setup, so Loki and the log collectors were never deployed and Grafana showed no
  logs. The monitoring presets now turn them on.
- The Fleet gate checked ports 80 and 443 on loopback and hung for minutes on a PoP with no placed pool address.
  It now checks the public address once the gateway listens, and prints the reason after each failed attempt.

### Added

- Fleet registers the private PowerDNS primary as a DNS cluster and stores the platform DNS identity after it
  installs the control node. Neither replaces something already set.
- A failed installation in Fleet web offers a Retry button that resumes at the first step not done.
- The DNS identity review lists every customer nameserver pair.

### Removed

- The scheduled off-host restore drill workflow. `make dev-recovery-e2e` still runs it by hand.

## [2.0.4] - 2026-11-09

Fixes a fleet that could not enrol its edges when the Fleet-generated edge identity CA had no
subject key identifier, and makes a failed host start show its cause. See the
[release notes](docs/operations/releases/v2.0.4.md).

### Fixed

- Edge enrolment failed with `Unable to sign the edge identity certificate` when the edge identity CA
  certificate had no Subject Key Identifier. Core now signs with such a CA, and Fleet adds the identifier
  to every CA it generates.
- A signing failure now says why (unreadable CA key, key and certificate that do not match, or the
  OpenSSL error) instead of a bare message.

### Added

- When a host fails to start, the Fleet action shows the last log lines of each failing container.

## [2.0.3] - 2026-11-09

Fleet fixes found by running every CLI command and web page against real hosts, a Fleet web
Config page for monitoring, logs, and backups, and a step-by-step HA guide. See the
[release notes](docs/operations/releases/v2.0.3.md).

### Added

- Fleet web: monitoring, central logs, and backups can be set on the Config page, and the HA form takes
  an SSH user.
- Documentation: [Set up control-plane HA step by step](docs/operations/set-up-control-plane-ha.md) for a
  local network or WireGuard, and the requirements of a dedicated monitoring host.

### Fixed

- `apply-config` compared a render with the previous render and missed saved changes. It compares with the
  bundle each host last ran.
- `control add-standby` failed with `KeyError`, and a standby added without image pins could not be
  promoted.
- ClickHouse could not finish its first start because it lacked the `KILL` capability.
- A failed image pull crashed Fleet with a traceback and hid the reason.
- A finished one-shot container marked a host degraded.
- A monitoring-role node with colocated monitoring rendered a broken bundle.
- Fleet web showed raw Python errors, and form fields overflowed a phone screen.
- The manual Compose guide ran `pull` without a profile, which pulls nothing.

## [2.0.2] - 2026-11-08

Fleet shows what it is doing, installs hosts in parallel, and no longer hangs at
ClickHouse migration. One behavior change outside Fleet: the Alertmanager webhook is
now optional. See the [release notes](docs/operations/releases/v2.0.2.md).

### Added

- Fleet web action page: every step of an action is listed up front, grouped by host,
  and ticked as it finishes, with a progress bar, a live log that follows the end, a
  log filter and download, and **Stop after this step**. A running or finished action
  is announced on every page, and an interrupted install offers **Continue**.
- Fleet inventory: processor, memory, disks, kernel, Docker, time sync, network
  interfaces, and containers of every host, with findings, on a new Inventory page and
  with `cdnfoundry-fleet inventory`.
- Fleet live view: online, degraded, or unreachable state and memory and disk gauges
  on Overview, Nodes, and Inventory, refreshed by a read-only probe, a linked
  topology, a recent-activity feed, container log tails, and `cdnfoundry-fleet watch`.
- Fleet CLI: a step progress bar on a terminal, and a first Ctrl+C that stops before
  the next step.
- Fleet streams host output into the action log while a host starts its services, and
  reports a step that has been quiet for 30 seconds.
- `cdnfoundry-fleet alert-webhook`, and an alert webhook field at setup, on Deploy,
  and on Config.

### Changed

- Fleet connects to, prepares, and pulls images on every host at the same time before
  it installs the first one (up to 6 hosts and 4 images per host at once).
- The Alertmanager webhook (`ALERT_WEBHOOK_URL`) is optional. With no value,
  Alertmanager starts with receivers that send nothing; alerts still fire and show in
  Prometheus. A value that is not an `https://` URL is still refused.

### Fixed

- A Fleet install hung at ClickHouse migration: host commands inherited the operator's
  terminal as standard input, and `clickhouse-client` waits for extra rows on it.
- Pinning several hosts at once could drop host keys from the known-hosts file.

## [2.0.1] - 2026-11-08

Fleet is easier to run. No change to the control plane, DNS, or edge runtime.
See the [release notes](docs/operations/releases/v2.0.1.md).

### Changed

- Fleet builds and signs the release itself: it reads the release your checkout is
  on, looks up the published image digests, and signs the manifest with a key kept
  in the encrypted vault. `set-release` and `upgrade` no longer need `--manifest`.
  Operators who sign releases themselves still pin their key and pass a manifest.
- Fleet web has a new layout on the CDNFoundry theme: grouped navigation, a page
  header with a one-line description, and bordered tables and forms.
- `scripts/fleet-web.py` restarts under Python 3.13 to 3.10 when the default Python
  is newer than the tested range, and installs PyYAML without a prebuilt wheel.

### Fixed

- A first install uses the release chosen at setup, not the tag of the checkout.
- The release lookup verifies the registry with the certifi bundle, so it works on
  Python builds without system root certificates (python.org builds on macOS).
- The Backups page no longer scrolls sideways on a phone.
- The Fleet browser suite no longer fails when its projects share fixture state.

## [2.0.0] - prepared 2026-11-05, not yet tagged

v2.0.0 is a breaking release with no upgrade from 1.x. See the
[release notes](docs/operations/releases/v2.0.0.md).

### Breaking changes

- No upgrade path or data migration from 1.x. Rebuild from scratch.
- Migrations are squashed into a PostgreSQL and a SQLite baseline.
- The edge agent requires `EDGE_RUNTIME_DIR` and has one activation path. Agents
  accept artifacts for agent versions 2.0.0 to 2.99.0.
- The platform zone goes to the hidden DNS primary, and
  `platform_dns_settings.cluster_targets` is removed.
- `EDGE_PROXY_SECRET` and `METRICS_TOKEN` are no longer read from the
  environment; use `EDGE_PROXY_SECRET_FILE` and `METRICS_TOKEN_FILE`.
- Every documented tunable is passed to the control plane through `.env.prod`.

### Added

- Documentation rebuilt around tasks: six sections, a Fleet web guide, a Grafana
  guide by team, panel tours, installation options, incident response, health
  probes, reports, a glossary, a FAQ, and generated references for the Fleet
  CLI, Grafana dashboards, and alerts.
- Generated documentation screenshots, a design-token match with the product
  theme, executable documentation blocks, and `llms.txt`.

- Phase 6 (optional control-plane high availability): an optional warm standby
  control node with `cdnfoundry-fleet control add-standby`, `switchover`,
  `demote`, `promote`, `rejoin`, `remove-standby`, `status`, and `check`; a
  monotonic `control_epoch` that fences a returning old node (start guard,
  scheduler gate, `503 standby` from edge-control); edge agents that dial an
  ordered list of control addresses from signed configuration and ignore a
  lower epoch; DNS nodes that follow both control nodes as primaries; HA
  alerts, a **Standby node** health check, and `ha: none` as a warning in the
  qualification report; ClickHouse usage rollups in the control backup. A
  single node stays supported. There is no floating address and no automatic
  failover. See [Control-plane high availability](docs/operations/control-plane-high-availability.md).
- Phase 2 (control-plane faults): PoPs leave DNS only on a positive signal and
  pools keep their last published set; PoPs probe each other's listeners; edge
  identity certificates renew over mTLS; the agent rejects a bad artifact for
  one domain only; placements promote by quorum; Alertmanager sends to a
  required webhook with an always-firing `Watchdog`; every long-running
  service has a health check; origins see the real client address. See the
  [roadmap](maintainers/roadmap.md) completion gate.
- Coding-agent tooling: rewritten project skills with front matter, real file
  paths, commands, tests, and known traps, plus a new `cdnf-codebase-map`
  skill; `.claude/skills` links to `.agents/skills`; `.mcp.json` registers the
  local CodeGraph MCP server (pinned 1.6.2, telemetry off). See
  `docs/development/coding-agents.md`.

### Fixed

- Signing in at `/admin/login` or `/app/login` no longer fails with "The password field
  is required" on a development stack whose published Filament assets were older than the
  installed package: the password field's script returned `404`, which broke the form. The
  development entrypoint now republishes the assets when it starts.
- A new control node's first start no longer fails when its databases report healthy
  before they accept TCP connections (the migration and PowerDNS runtime step wait).
- Fleet control bundles now contain the `pdns-migrate` tool their `start.sh`
  runs; a generated control node could not previously finish its first start.

### Changed

- The documentation site footer and the archived README and CONTRIBUTING
  pages state the Apache License 2.0; CONTRIBUTING records that contributions
  are licensed under the same terms.
- `maintainers/roadmap.md` is now the active platform rebuild roadmap: audit finding
  register from a code audit, and risk-ordered phases toward a breaking 2.0.
- `maintainers/roadmap.md` merges the 2026-10-30 codebase audit
  (`maintainers/audit/2026-10-30-codebase-audit.md`): findings A1–A46 join the
  register, every A item is assigned to a phase with updated exit criteria,
  a "Before Phase 1" list holds date-bound and disclosure work, stale code
  references are corrected, and M11 moves to Phase 2.

## [1.2.1]

v1.2.1 is a zero-state release: deploy it from scratch. There is no supported
upgrade path from 0.x. Entries below cover everything since `v0.9.9`.

### Added

- Root `VERSION` file with `make version-check` (CI-enforced) and
  `make check-no-screenshots`.
- Control-plane and DNS-API host protection: these hosts are rejected as proxied origins.
- Safe public service status snapshots and a rendered public health page.
- Verification of authoritative ACME challenges with PowerDNS readback; probes of
  authoritative DNS and verified edge serving paths.
- Expiry and replay rejection for edge artifact deliveries.
- Bounded telemetry buffers that prioritize security events, bounded edge shared
  memory and cache-refresh admission, single-flight cache refresh.
- Edge cells keep serving when the Vector DNS name is unavailable.
- `NOTICE` file and Apache-2.0 license metadata.
- `SUPPORT.md`, supported-version table in `SECURITY.md`.

### Changed

- The project is licensed under Apache-2.0.
- Edge headers are renamed to the `X-CDNF` prefix across runtime and Fleet.
- Edge private keys stay in memory with encrypted recovery state.
- Upstream software runs from pinned upstream images only; Alpine package pins are
  minimum-version floors; Go services are built with Go 1.26.10.
- API error envelope and proxy scheme aligned; fleet dry run and start activation hardened.
- Edge agent, edge gateway, fleet generator, API contract and release manifest
  all report the single project version.
- The staged roadmap is finished and removed from the tree.

### Fixed

- Domain-user panel returns 403 for a revoked domain in open Livewire requests.
- Origin peer checks and cache refresh bounds hardened.
- Edge referrer queries are redacted before fallback logging.
- Vector startup bounds and buffer sizes use supported minimums.
- Legacy DNS settings stay readable in persistent development state.
- CI supply-chain, topology and E2E gates; image revision verification;
  signing the GHCR digest; accepting an already-recorded transparency entry.

### Security

- Dependency advisories cleared for PHP, Node and Go toolchains; Alpine and BIND
  package floors raised for HIGH/CRITICAL advisories.
- Expired and replayed edge artifacts are rejected.

### Removed

- Staging-era handoff, audit and per-phase evidence reports.

### Documentation

- Current docs aligned to the project; stale and unrelated pages removed.
- Release notes: [v1.2.1](docs/operations/releases/v1.2.1.md).

## Earlier releases

`v0.4.0` to `v0.9.9` are published as GitHub releases.
