# CDNFoundry

[![CI](https://github.com/CDNFoundry/CDNFoundry/actions/workflows/ci.yml/badge.svg)](https://github.com/CDNFoundry/CDNFoundry/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/CDNFoundry/CDNFoundry?display_name=tag)](https://github.com/CDNFoundry/CDNFoundry/releases)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/18072/badge)](https://www.bestpractices.dev/projects/18072)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-0f6f8f.svg)](LICENSE)
[![PHP 8.3+](https://img.shields.io/badge/PHP-8.3%2B-777bb4.svg)](core/composer.json)
[![Go 1.24+](https://img.shields.io/badge/Go-1.24%2B-00add8.svg)](edge-agent/go.mod)
[![Documentation website](https://img.shields.io/badge/docs-VitePress-1c9a7d.svg)](https://cdnfoundry.github.io/CDNFoundry/)

**Your own CDN, DNS, and web firewall, on your own servers.**

CDNFoundry is an open-source platform that delivers websites from servers you control, close to your visitors. It brings the DNS,
the certificates, the cache, the firewall, the panels, and the tool that installs it all. Traffic, logs, and keys stay with you.
It is for ISPs, hosting providers, enterprises, and anyone who must keep data on their own network.

[**Website**](https://cdnfoundry.github.io/) · [**Documentation**](https://cdnfoundry.github.io/CDNFoundry/) · [**Try it on one machine**](docs/getting-started/try-locally.md) · [**Releases**](https://github.com/CDNFoundry/CDNFoundry/releases) · [**Paid support**](mailto:cdnfoundry@gmail.com)

![An open domain in the domain panel with its status, DNS, delivery, protection, TLS and cache cards, using seeded test data.](docs/public/screenshots/light/app-domain-overview.png#gh-light-mode-only)![An open domain in the domain panel with its status, DNS, delivery, protection, TLS and cache cards, using seeded test data.](docs/public/screenshots/dark/app-domain-overview.png#gh-dark-mode-only)

## What you get

| Tool | Who uses it | What it is for |
| --- | --- | --- |
| **Domain panel** | Your customers | Run a domain: DNS, origins, HTTPS, cache, security, traffic |
| **Admin panel** | You | Run the platform: locations, pools, users, limits, settings, audit |
| **API** | Both | Automate either panel with tokens that keep the same permissions |
| **Assistant** | Both | Ask about the documentation, platform health, or your own domains |
| **Fleet** | Your operators | Install, upgrade, back up, and restore hosts, in a local web page or a command line |
| **Grafana** | Your teams | Dashboards and alerts for operations, security, support, and business |

Features marked *optional* wait until you or a domain turn them on. [Optional features](docs/reference/optional-features.md)
lists every default and the reason for it.

### Deliver

| Feature | What it does |
| --- | --- |
| [DNS](docs/guides/dns.md) | Hosts the zone, with import, export, wildcard records, and [answers by country](docs/guides/geo-dns.md) |
| [HTTPS](docs/guides/tls.md) | Issues and renews certificates by itself, or serves the one you upload. Can [tell browsers to use only HTTPS](docs/guides/tls.md#hsts), and offers a [post-quantum key exchange](docs/operations/key-exchange.md) that falls back by itself |
| [Cache](docs/guides/cache.md) | Keeps files close to visitors, purges one URL or everything, and compresses with gzip and Brotli |
| [Origin pools](docs/guides/proxy-and-origins.md) (*optional*) | Balances load over several origins by weight or country, with health checks |
| [Verified origins](docs/guides/proxy-and-origins.md#verify-the-origin-certificate) | Tests the certificate of your server before you save it, and says what is wrong in plain words |
| [Request rules](docs/guides/request-rules.md) | Redirects, URL rewrites, header changes, and cache rules, with ready presets |
| [Error pages](docs/guides/proxy-and-origins.md#pages-the-edge-writes-itself) | Clear pages with the visitor's address and a reference, in English or the language of the visitor's country |

### Protect

| Feature | What it does |
| --- | --- |
| [Firewall rules](docs/guides/security.md) | Allow, block, or challenge by address, country, network, path, and more, with ready presets |
| [Managed WAF](docs/guides/managed-waf.md) | Checks requests with ModSecurity and the OWASP Core Rule Set |
| [Rate limits and browser checks](docs/guides/security.md) | Slows floods, and tells browsers from simple bots; **under attack** mode checks everyone |
| [Bots, listed networks, known vulnerabilities](docs/guides/security.md) (*optional*) | Lets real search crawlers in, acts on hijacked networks, and spots requests for known holes |
| [Upload scanning](docs/guides/upload-scanning.md) (*optional*) | Checks uploaded files for malware before they reach your origin |
| [Account protection](docs/guides/account-protection.md) (*optional*) | Two-factor sign-in, a fresh confirmation for dangerous actions, and a freeze that stops every change |

### See what happens

| Feature | What it does |
| --- | --- |
| [Analytics](docs/guides/analytics.md) | Traffic, errors, cache, and response times, compared with the period before |
| [Request logs](docs/guides/logs.md) | Finds one request among millions, and exports to CSV or NDJSON |
| [Investigate](docs/guides/investigate.md) | One search shows what an address, network, or URL did, and offers to block it |
| [Internet Intelligence](docs/guides/internet-intelligence.md) | Tells whether the server or the network on the way is the problem |
| [Origin health](docs/guides/proxy-and-origins.md) | Shows which origin is down, and for how long |
| [Notifications](docs/guides/notifications.md) and [log push](docs/guides/log-push.md) | Alerts you, and sends logs to your own systems, also as OpenTelemetry |

### Operate safely

| Feature | What it does |
| --- | --- |
| [Safe changes](docs/concepts/revisions-and-operations.md) | Every change is checked first; a bad one never replaces the working one, and you can roll back |
| [Quiet upgrades](docs/operations/fleet-engine.md#pops-leave-dns) | Takes each location out of DNS before it restarts, so visitors do not meet a closed door |
| [Safeguards](docs/operations/safeguards.md) | Refuses a change that would leave a domain without a server, until you confirm it by name |
| [Security patches](docs/operations/security-patches.md) | Builds signed patch releases when a dependency gets a fix; you choose when to install |
| [Backup and recovery](docs/operations/backup-and-recovery.md) | Backs up the platform; *optional*: [return to a chosen minute](docs/operations/database-recovery.md) |
| [Users and limits](docs/guides/users-and-access.md) | Each user sees only their domains, within the limits you set, and every action is in the audit log |

### Grow

Start with three servers. Add these when you need them; all are *optional*.

| Need | What to add |
| --- | --- |
| More traffic in one place | [A shared cache for the servers of a location](docs/operations/peer-cache.md), or [a faster network mode with HTTP/3](docs/operations/edge-host-network.md) |
| Less load on origins | [A regional cache tier](docs/operations/cache-tier.md) that fetches a file once per region |
| Survive a lost control server | [Database failover](docs/operations/database-failover.md) and [more panel servers](docs/operations/application-nodes.md) |
| Many regions | [Regional hubs](docs/operations/regional-hubs.md), [private links between servers](docs/operations/node-connections.md), and [upgrades in waves](docs/operations/fleet-waves.md) |
| Long log history | [A ClickHouse cluster](docs/operations/clickhouse-cluster.md) and [an object store](docs/operations/object-store.md) |

Limits protect each server, but an attack larger than your uplink needs help from your network provider. See
[what the security features do not cover](docs/operations/security-limitations.md).

## See the product

| Traffic of a domain | Firewall rules |
| --- | --- |
| ![The analytics page of a domain, with seeded test data.](docs/public/screenshots/light/app-analytics.png#gh-light-mode-only)![The analytics page of a domain, with seeded test data.](docs/public/screenshots/dark/app-analytics.png#gh-dark-mode-only) | ![The firewall rules of a domain, with seeded test data.](docs/public/screenshots/light/app-firewall-rules.png#gh-light-mode-only)![The firewall rules of a domain, with seeded test data.](docs/public/screenshots/dark/app-firewall-rules.png#gh-dark-mode-only) |
| **Who was blocked, and why** | **Dashboards in Grafana** |
| ![The Investigate page of the admin panel, with seeded test data.](docs/public/screenshots/light/admin-investigate-summary.png#gh-light-mode-only)![The Investigate page of the admin panel, with seeded test data.](docs/public/screenshots/dark/admin-investigate-summary.png#gh-dark-mode-only) | ![The global traffic dashboard in Grafana, with seeded test data.](docs/public/screenshots/light/grafana-global-traffic.png#gh-light-mode-only)![The global traffic dashboard in Grafana, with seeded test data.](docs/public/screenshots/dark/grafana-global-traffic.png#gh-dark-mode-only) |

The [Domain User handbook](docs/handbook/domain-user/index.md) and the [Admin handbook](docs/handbook/admin/index.md) show every screen.

## How it works

```mermaid
flowchart LR
    Operator["Panels or API"] --> Control["Laravel control plane"]
    Control --> State[("PostgreSQL desired state")]
    Control --> Workers["Background workers"]
    Workers --> Primary["Hidden PowerDNS primary"]
    Workers --> Agent["Edge agents"] --> Cells["OpenResty cells"]
    Secondary["PowerDNS secondary"] -->|"TSIG-signed AXFR"| Primary
    Resolver["DNS resolver"] --> DNSdist["Public DNSdist"] --> Secondary
    Visitor["HTTP or HTTPS visitor"] --> Gateway["Edge gateway"] --> Cells
    Cells --> Origin["Validated origin"]
    Cells -.-> Vector["Vector"] --> Analytics[("ClickHouse")]
    DNSdist -.-> Vector
```

1. **You change something** in a panel or the API. The control plane checks it and stores it.
2. **Workers send it out.** Each server checks the change again and keeps the last good configuration if something is wrong.
3. **Visitors never wait for the control plane.** DNS and web traffic are answered by your own locations (PoPs), also while the control
   plane is down.

Read [the four flows](https://cdnfoundry.github.io/CDNFoundry/concepts/the-four-flows)
for the DNS, HTTP, configuration, and telemetry paths.

## How it compares

| | CDNFoundry | Hosted CDNs (Cloudflare, CloudFront, Fastly, Akamai, bunny.net, Gcore, Azure Front Door, Google Cloud CDN) | Open source caches (Varnish, Traffic Server, Nginx, Caddy) | Private CDN platforms (OpenResty Edge, CDNCA) |
| --- | --- | --- | --- | --- |
| A complete CDN: DNS, panel, API, certificates, analytics | Yes | Yes | No, caching components | A control plane; DNS and the rest vary |
| Runs on your own servers | Yes | No | Yes | Yes |
| Source code | Apache-2.0, all of it | Closed | Open source | Closed, or open core |
| Traffic and logs stay on your network | Yes | No | Yes | Yes |
| Free to use | Yes | Free plans with limits | Yes | Paid or paid features |
| Points of presence | Yours, in the regions you choose | The vendor's network | Yours | Yours |

Apache Traffic Control, the best-known open source CDN control plane, was discontinued in 2025. CDNFoundry gives you the
control and the privacy, and you supply the servers. Read the
[full comparison](https://cdnfoundry.github.io/CDNFoundry/concepts/compared-with-other-cdns), including when another option fits better, and its sources.

## Pick your setup

| You want | Servers | Start here |
| --- | --- | --- |
| To try it | 1 machine with Docker | [Try it locally](https://cdnfoundry.github.io/CDNFoundry/getting-started/try-locally) |
| A first real CDN | 3: one control node and two PoPs | [Choose an installation method](https://cdnfoundry.github.io/CDNFoundry/deployment/) |
| More regions and traffic | 3 to about 10, added one at a time | [Scaling](https://cdnfoundry.github.io/CDNFoundry/operations/scaling) |
| A control plane that survives a lost host | Any layout plus a standby | [High availability](https://cdnfoundry.github.io/CDNFoundry/operations/control-plane-high-availability) |
| A large or multi-region network | 15 or more | [Multi-region quick start](https://cdnfoundry.github.io/CDNFoundry/deployment/production-quick-start-multi-region) |

There is no single-server production install. See
[Choose your installation](https://cdnfoundry.github.io/CDNFoundry/deployment/choose-installation)
for all options, including installing by hand without Fleet. Before sending customer
traffic, [qualify your own fleet](https://cdnfoundry.github.io/CDNFoundry/operations/production-qualification)
and practice [backup and recovery](https://cdnfoundry.github.io/CDNFoundry/operations/backup-and-recovery).
Use the [hardware requirements](docs/operations/hardware-requirements.md)
as a starting point, then measure your own workload.

## Install with Fleet web

Fleet web is a local page that installs and manages your hosts. It runs on your own
computer (Windows, macOS, or Linux). Install Git, OpenSSH, and Python first
(Python 3.10 to 3.13; 3.12 or 3.13 is recommended).

![A rolling upgrade in Fleet web: per-host steps from prepull to gate, with a live, filterable log.](docs/public/screenshots/light/fleet-rolling-upgrade.png#gh-light-mode-only)
![A rolling upgrade in Fleet web: per-host steps from prepull to gate, with a live, filterable log.](docs/public/screenshots/dark/fleet-rolling-upgrade.png#gh-dark-mode-only)

```sh
git clone https://github.com/CDNFoundry/CDNFoundry.git
cd CDNFoundry
python3 scripts/fleet-web.py      # Windows: py scripts\fleet-web.py
```

The first run creates a private Python environment and installs what Fleet needs, then
opens `http://127.0.0.1:8765` in your browser. Everything else happens in the browser: the
page asks you to choose the vault passphrase, enter your domains, release, and hosts, and it
lets you review the plan and deploy a signed release with digest-pinned images from `ghcr.io/cdnfoundry`. On later runs it asks for the passphrase to unlock. Use `--port 9000` to pick another port. Fleet web listens on your own machine only; to
use it on a remote workstation, open an SSH tunnel.

Its **Design** page compares up to three topologies for what you want to run, keeps the one you choose, and says which place a
new server fits best. Its **Security** page installs a verified security patch of the running release, now or every day in a
maintenance window you set. Automatic installs are off until you turn them on. Its **Rollout** page chooses
between serial upgrades and health-gated waves. A field with help shows a question mark beside its label; hover it or
focus the field to read the help.

After a host reboot, Fleet restores the edge keys before Docker starts. An older fleet gets this with one command:
see [Recover after a host reboot](docs/operations/fleet-engine.md#recover-after-a-host-reboot).

Run the script from the repository root, or by its full path. Do not run files inside
`scripts/cdnfoundry_fleet/` directly: they are a Python package, not scripts.

A guided install has already registered the DNS primary, seeded the platform DNS identity, and enrolled the edges. Create
the first administrator, then [verify and hand over](https://cdnfoundry.github.io/CDNFoundry/deployment/verify-and-handoff).
The [Fleet web guide](https://cdnfoundry.github.io/CDNFoundry/operations/fleet-web) covers the rest. To install from bundles
you copy and start yourself, use the [production quick start](https://cdnfoundry.github.io/CDNFoundry/deployment/production-quick-start) instead.

## Read the docs

| You are | Start with | Then |
| --- | --- | --- |
| New here | [What is in CDNFoundry](https://cdnfoundry.github.io/CDNFoundry/getting-started/whats-in-the-box) | [Your path through the docs](https://cdnfoundry.github.io/CDNFoundry/getting-started/journeys) |
| Installing | [Production guide](https://cdnfoundry.github.io/CDNFoundry/deployment/production-guide) | [Verify and hand over](https://cdnfoundry.github.io/CDNFoundry/deployment/verify-and-handoff) |
| Planning servers | [Choose and build a topology](docs/operations/choose-and-build-a-topology.md) | [Scaling](https://cdnfoundry.github.io/CDNFoundry/operations/scaling) |
| Managing a domain | [Domain User handbook](https://cdnfoundry.github.io/CDNFoundry/handbook/domain-user/) | [Domains](https://cdnfoundry.github.io/CDNFoundry/guides/domains) |
| Running the platform | [Admin handbook](https://cdnfoundry.github.io/CDNFoundry/handbook/admin/) | [Fleet web guide](https://cdnfoundry.github.io/CDNFoundry/operations/fleet-web) |
| Reading dashboards | [Using Grafana](https://cdnfoundry.github.io/CDNFoundry/handbook/grafana) | [Alert reference](https://cdnfoundry.github.io/CDNFoundry/reference/alerts) |
| Fixing a problem | [Troubleshoot by symptom](https://cdnfoundry.github.io/CDNFoundry/troubleshooting/by-symptom) | [Runbooks](https://cdnfoundry.github.io/CDNFoundry/operations/runbooks) |
| Automating | [API reference](https://cdnfoundry.github.io/CDNFoundry/reference/api/explorer) | [API conventions](https://cdnfoundry.github.io/CDNFoundry/reference/api/) |
| Developing | [Developer setup](https://cdnfoundry.github.io/CDNFoundry/development/) | [Testing](https://cdnfoundry.github.io/CDNFoundry/development/testing) |

Version-specific compatibility belongs in the
[upgrade guide](https://cdnfoundry.github.io/CDNFoundry/deployment/upgrade) and
[release notes](https://cdnfoundry.github.io/CDNFoundry/operations/releases/).

## Report a bug or contribute

Found a bug or have a question? [Open an issue](https://github.com/CDNFoundry/CDNFoundry/issues). Include reproducible steps and sanitized diagnostics.

To change the code, read [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md) first. Report
security problems as described in [SECURITY.md](SECURITY.md). Follow the
[code of conduct](CODE_OF_CONDUCT.md). For paid support, or anything that does not fit an issue, email <cdnfoundry@gmail.com>.

## Support CDNFoundry

Help keep CDNFoundry independent, open source, and actively maintained.

| Sponsorship tier | Description | Amount |
| --- | --- | ---: |
| **Buy Me a Beer** | Show your appreciation. | [$10](https://nowpayments.io/payment/?iid=6197093183) |
| **Support Development** | Support ongoing updates and maintenance. | [$100](https://nowpayments.io/payment/?iid=4356260277) |
| **Sponsor a Feature** | Propose and fund a new feature. | [$1,000](https://nowpayments.io/payment/?iid=5697188206) |

*Feature sponsorship is subject to technical review and roadmap alignment.*

## License

CDNFoundry is licensed under [Apache-2.0](LICENSE).
