---
title: Automated security patches
description: How the latest release gets automatic security patches, and how Fleet verifies the tag signer and the CI-signed manifest before it signs a release.
---

# Automated security patches

For example, a serious flaw is published in a library that the latest release uses, and a fixed version exists. The project's daily run can publish it as a patch release such as `v2.9.1`, and you install it from Fleet. If no fix can be installed yet, the run reports the finding and publishes nothing for it. Everyone who runs the latest release benefits. Installing by itself is off until you turn it on.

Only the latest release receives security patches. The latest release is the highest stable tag `vX.Y.Z` (numeric order,
no prerelease suffix) whose GitHub release is published, whose tag is a signed annotated tag that GitHub shows as
**Verified** and that an allowed signer signed, and whose `release-manifest.json`, `release-manifest.sigstore.json`, and
every image digest in that manifest exist. If the highest stable tag fails any of these checks, nothing is patched and
the reason is reported. An older release is never patched instead.

## What a patch may change {#patch-content}

Patch numbers belong to security patches. From 2.9.0 on, a normal release from `main` is always a new minor or major,
`vX.Y.0`, so a patch never competes with a normal release for a number.

A security patch `vX.Y.(Z+1)` changes, relative to its base tag, only:

- `core/composer.lock`, `core/package-lock.json`, `edge-agent/go.mod`, `edge-agent/go.sum`, `edge-gateway/go.mod` and
  `edge-gateway/go.sum`, and in them only the packages its recorded advisories name, plus the dependencies the package
  manager moves with them;
- `image:` values in `compose.prod.yml` and `FROM` lines in Dockerfiles: the same repository and tag line, with only the
  last version number and the digest changed (for example `18.6-alpine3.22` to `18.7-alpine3.22`, never `18` to `19`).
  ClickHouse names a release line by year and month, so there the last two numbers may change (`26.8.7.19` to `26.8.83.3`);
- `compose.dev.yml` and the scripts in `tests/e2e/`, and in them only the same image moves, character for character.
  CI requires the development stack and the e2e scripts to run the production images, so the patch updates them too.
  A line that changes in any other way is refused;
- one new file, its release notes `docs/operations/releases/vX.Y.(Z+1).md`, and the regenerated release index.

A fix to an OS package inside a project image, such as `busybox` in `cdnfoundry-core`, is recorded with the ecosystem
`rebuild` and changes no file: CI rebuilds the project images from the same sources, and the image install step picks up
the fixed package. The release workflow tags the patch only when the scan of the rebuilt images no longer reports it.

`scripts/ci/security_patch_policy.py` refuses anything else: migrations, workflows, scripts, application code, Compose
topology, configuration, settings, and any dependency no advisory names. A patch therefore needs no database or
configuration change, and the `VERSION` file stays at the base release. The images carry the patch tag, so the
panels, edges, and the update API report the patch number, such as 2.8.6, not the base release.

## Who signs a release tag {#signers}

`security/allowed_signers` lists the keys that may sign release tags, in the git SSH allowed signers format:

| Principal | Key | May sign |
| --- | --- | --- |
| `release-owner` | The project's release signing key | Every release tag. Normal releases are tagged on `main`. |
| `security-patches` | The project's security patch signing key | Only security patch tags on `autopatch/X.Y`, whose release notes record the patch and its base. |

While the `security-patches` line is commented out, no security patch release verifies.

## How Fleet verifies a release {#fleet-verification}

Before `set-release`, `upgrade`, or the **Upgrade** page builds and signs a manifest for the release your checkout is
on, Fleet checks two independent proofs:

1. **The tag signer.** The tag must be a signed annotated tag, and `git verify-tag` with the allowed signers file must
   name a principal that may sign that kind of tag. The checkout must be on that tag.
2. **The CI signature.** Fleet downloads `release-manifest.json` and `release-manifest.sigstore.json` from the GitHub
   release of the tag and checks the bundle with the cosign release CI signs with (v3.0.2), for the identity
   `https://github.com/CDNFoundry/CDNFoundry/.github/workflows/ci.yml@refs/tags/<tag>` and the issuer
   `https://token.actions.githubusercontent.com`. The manifest must name the tag and the commit the checkout is on.

Fleet then takes the eight project image digests from that verified manifest, checks that the registry holds each of
them, and builds and signs its own manifest from the checkout. It no longer looks up image digests by tag.

Verification needs no Docker on the Fleet machine. The first time, Fleet downloads the cosign build for its system
(Linux, macOS, or Windows, on x86-64 or ARM64; Windows on x86-64 only) from the cosign release on GitHub into
`~/.cache/cdnfoundry-fleet` (`%LOCALAPPDATA%\cdnfoundry-fleet` on Windows). It checks the file against a SHA-256 pinned
in Fleet before every use and never runs a file that does not match. cosign checks the signature against the Sigstore
trusted root shipped in the checkout (`scripts/cdnfoundry_fleet/sigstore_trusted_root.json`, also pinned by SHA-256),
so it never fetches trust material from the Sigstore content network. The Fleet machine needs HTTPS access to
`api.github.com`, `github.com`, and `ghcr.io`.

Fleet pins the allowed signers file in its vault the first time a release verifies. After that, it reads signers only
from the vault. A release whose own `security/allowed_signers` differs replaces the pinned file only after its tag
verified against the pinned file, so a key rotation reaches Fleet only through a release signed by a key it already
trusts. A checkout that swaps in its own signers file changes nothing.

A manifest you sign yourself and paste or pass with `--manifest` is checked against your pinned key as before; Fleet
does not look it up on GitHub.

### Install a patch {#install}

Fleet installs a patch only after it checks it again on the Fleet machine. For a patch of the running release it
verifies both proofs above for every patch between the running release and the newest one, and runs the patch content
rule on its own copy of the history. The daily status feed never makes a patch trusted.

- **By hand:** the **Security** page of Fleet web, or `cdnfoundry-fleet patches check` and
  `cdnfoundry-fleet patches install`. See [Fleet web: Security patches](fleet-web.md#security-patches).
- **Automatically:** off by default. `cdnfoundry-fleet patches auto on --window 02:00-04:00 --passphrase-file FILE`
  installs a systemd user timer (or prints a cron line) that runs `patches auto run` once a day. It installs only a
  verified patch of the running series, never a normal release, and only when every host is online. It takes the Fleet
  lock, so it never overlaps a manual action, and pauses itself after a failed install until
  `cdnfoundry-fleet patches auto resume`. It is unavailable when you pinned your own release key.

Each install is recorded in the Fleet history and in `releases/patches.json` in the vault (the last 20 runs), and
reported to the Admin panel under **Security and access → Security updates**. A report that cannot reach the control
node changes nothing about the install.

### Releases published before verification {#unverified-releases}

Releases published before these checks existed can lack a signed tag, the source commit in the
manifest, or the release assets. Fleet stops with one error that names everything missing, for example:

```text
Release v2.6.0 cannot be verified because it lacks: a signed annotated tag. ...
```

Upgrade to a newer release when you can. To accept such a release anyway, give a reason:

```sh
cdnfoundry-fleet upgrade --accept-unverified-release "installed before verified releases; checked by hand"
```

`set-release` takes the same option. Fleet then uses the evidence that exists and looks up any digest the release
does not provide in the registry, as before. The reason is recorded in Fleet **History** as `unverified-release`. The
override covers only proofs that are missing. A signature from a key that is not allowed, a manifest built from another
commit, a CI signature for another identity, a draft or prerelease, or an unpublished image always stops Fleet.

### Fleet cannot run the signature check {#verifier-unavailable}

When Fleet cannot download or start cosign, it stops with:

```text
Fleet cannot check the CI signature of release v2.8.0 on this machine: cosign v3.0.2 could not be downloaded: ...
```

The release is not at fault, and `--accept-unverified-release` does not skip this check. Fix the cause the message
names, then retry. See
[Fleet cannot verify a release](../troubleshooting/by-symptom.md#fleet-cannot-verify-a-release).

## Findings with and without a fix {#without-a-fix}

The checks act on what can be fixed. A finding nobody can fix yet is shown, and it stops nothing. Nobody writes an
ignore entry for it.

For example, a package at version 4.32.0 has an advisory that covers every release up to 5.16.0. There is no fixed 4.x
release, so CI prints a warning, lists it in the run summary as "fixed only in the new major version 5", and passes. The
day a fixed 4.x release appears, the same CI check fails until the package is updated, and the daily run makes the patch.

| Check | Fails on | Only reports |
| --- | --- | --- |
| PHP dependency audit (every advisory) | A newer stable version in the same major version is not affected | No such release |
| JavaScript dependency audits (moderate and up for the application, high and up for the documentation) | npm can install a fix without a major version change | No fix, or only with a major version change |
| Image scan (High and Critical) | A fixed operating system package, or a fixed version of a library in the same major version | No fixed version, or only in a new major version |

When a check cannot run, or a registry does not answer, the CI check fails and says so. It never reports "clean". An
abandoned package and an end-of-life base system also still fail.

On a security patch branch `autopatch/X.Y` and on a patch tag, the dependency audits and the image scan only report.
Those revisions hold what the daily run could install, and every other test must still pass.

This has a cost: a High or Critical finding without a fix no longer stops a release. Read the warnings in the run
summary. Operators who must not run such a component have to decide that themselves.

## How a patch is made {#how-patches-are-made}

A daily run in the project's CI looks for fixed advisories in what the latest release ships: the PHP, JavaScript, and Go
dependencies and every pinned image. When a fix of high severity or above exists in the same major version or image tag
line, the run applies the smallest change on the release tag, qualifies it with the full release CI, and tags the patch
`vX.Y.(Z+1)` on the branch `autopatch/X.Y`. The same fixes are then forwarded to the next normal release. A day without a
qualifying fix publishes nothing.

The run ends successfully when there is nothing it can fix. A finding without a fix stays in the feed as blocked. A fix
the package manager cannot install beside the other requirements is left out, listed as blocked, and the other fixes are
still patched. When any source or registry does not answer, the run publishes no patch and reports `not-fully-checked`.
It tries again the next day. Fixes that other sources did report wait as well, because a patch is released as one checked
set. The run fails on a real error, such as a patch that breaks the content rule above, and also when it ends
`not-fully-checked` or `blocked`, so that nobody reads a release that was not checked as a safe one.

### The status feed {#status-feed}

Each run writes its result to `status.json` on the `autopatch/status` branch, and Fleet shows it on the Fleet web
Security page. The feed is information only. It can say a run is overdue (no run for more than 3 days), a series is
blocked, or a release is superseded. It never makes a release trusted: Fleet checks every patch itself, as described in
[How Fleet verifies](#fleet-verification).

| Result | Meaning |
| --- | --- |
| `no-fix` | Every source answered and nothing qualifies. |
| `fix-available` | A candidate was planned. |
| `not-fully-checked` | A source did not answer. It is never reported as a day without fixes. |
| `blocked-fixes` | Findings qualify by severity but cannot be fixed automatically. They stay listed until a fix can be installed. |
| `blocked` | The latest release failed a check, or its series conflicts with a newer normal release. |
| `published` | A patch tag, its release, both assets, and every image are confirmed. |
| `publish-failed` | That confirmation failed. Fleet refuses the tag. |

A security patch that is already installed is removed like any release: install a newer release, or use **Rollback** in
Fleet, which returns to the previous release.
