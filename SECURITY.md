# Security policy

Report suspected vulnerabilities privately through
[GitHub Security Advisories](https://github.com/CDNFoundry/CDNFoundry/security/advisories/new).
Do not open a public issue. If you cannot use the advisory form, email
<cdnfoundry@gmail.com> with the subject "Security report" and we will open a
private advisory for you.

Include the exact affected version, minimal reproduction, impact, topology, and
sanitized evidence. Never include customer data, tokens, passwords, database
dumps, certificate private keys, CA keys, signing keys, backup credentials, or
raw telemetry.

## Supported versions

| Version | Supported |
| --- | --- |
| The latest release | Yes. Security patches are published automatically. |
| Earlier 2.x releases | No. Upgrade to the latest release. |
| 1.x | No. v2.0.0 is a breaking release; deploy it from scratch. |
| 0.x | No |

The latest release is the highest stable `vX.Y.Z` tag with a published, verified GitHub release. Each day CI checks it
for fixed advisories in its dependencies and images. When a qualifying fix exists, CI publishes a patch release
`vX.Y.(Z+1)` that changes only dependencies, image versions within the same tag line, and digests, with no database or
configuration change. Fleet can install these patches unattended when the operator turns that on. See
[Automated security patches](docs/operations/security-patches.md) for what is patched and what is not.

Reporting is unchanged: there is no fixed response SLA for reported vulnerabilities in CDNFoundry's own code.

See the full [security reporting guide](docs/security/reporting.md),
[deployment hardening](docs/security/hardening.md), and the
[compliance evidence](docs/security/compliance.md) for SOC 2 and ISO 27001 reviews.
