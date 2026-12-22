---
title: Automated security patches
description: How the latest release gets automatic security patches, and how Fleet verifies the tag signer and the CI-signed manifest before it signs a release.
---

# Automated security patches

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
  last version number and the digest changed (for example `18.6-alpine3.22` to `18.7-alpine3.22`, never `18` to `19`);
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
| `release-owner` | The owner's SSH signing key | Every release tag. Normal releases are tagged on `main`. |
| `security-patches` | The project machine user's SSH signing key | Only security patch tags on `autopatch/X.Y`, whose release notes record the patch and its base. |

The `security-patches` line stays commented out until the owner completes the one-time setup. Until then no security
patch release verifies.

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

## Branch names {#branches}

Every branch the automation owns starts with `autopatch/`, so it never looks like human release work:

| Branch | Holds | Lifetime |
| --- | --- | --- |
| `autopatch/X.Y` | The patches of series X.Y. Patch tags `vX.Y.Z` are signed on it | Created from a release tag, never deleted |
| `autopatch/forward/vX.Y.Z-YYYYMMDD` | The pull request that forwards patch `vX.Y.Z` to `dev`. The date is the UTC day the patch was tagged | Deleted after the merge |
| `autopatch/status` | The status feed, one `status.json` | Permanent |

Patches tagged before this naming were released from `security/X.Y`. Those branches and tags stay; the release tag
check still accepts them. Keep the `security-status` branch too: Fleet 2.8.4 and earlier read the feed there.

## The daily run {#daily-run}

`.github/workflows/security-patches.yml` runs every day at 03:23 UTC, after every successful CI run of a release tag,
and on demand. It always runs the code of the default branch, with a read-only token and no secrets.

1. **Find the latest release.** It applies the rules at the top of this page to the highest stable tag. If that tag
   fails a check, the run reports `blocked` with the reason and patches nothing.
2. **Plan its security branch.** The branch of the latest series is `autopatch/X.Y`:

   | State | What the run does |
   | --- | --- |
   | The branch does not exist | Plans "create from tag vX.Y.Z". A missed release event is caught the next day. |
   | The branch already holds the latest tag | Nothing. |
   | A newer normal release of the series moved past the branch | Plans "advance to tag vX.Y.Z" only if that release already carries every fix released from the branch (the same version or higher, the same image or a later one in its tag line). Otherwise the series is `blocked` and the report names each missing fix. |

   Branches of older series are reported as superseded and left alone. Nothing is ever deleted.
3. **Detect fixes.** It reads what the latest tag ships: the packages in `core/composer.lock` (without development
   packages), the shipped packages in `core/package-lock.json`, the modules in both `go.mod` files, every pinned image in
   `compose.prod.yml` and the Dockerfiles, and the eight project images of the verified release manifest. It asks the
   GitHub Advisory Database, OSV and Packagist about every package, and scans every image with the Trivy image CI pins.
4. **Decide.** A fix qualifies when its severity is at or above the repository variable `SECURITY_PATCH_MIN_SEVERITY`
   (default `HIGH`) and a fixed version exists in the same major version, or a newer image exists in the same tag line
   (a rebuilt project image counts when a newer base image digest removes the finding). When the sources disagree on the
   first fixed version, the later one is used. All of a day's fixes go into one candidate.

   CI refuses more than the minimum severity: `composer audit` fails on any advisory Packagist lists, also for a
   development package, and `npm audit` fails from moderate up. Such an advisory never starts a patch on its own, but it
   joins a patch that has a qualifying fix, because the patch could not pass CI without it. If it has no fix in the same
   major version, or Packagist or the GitHub Advisory Database does not answer, no candidate is pushed and the run
   reports why.
5. **Prepare the candidate.** A second job, also without a token, applies the smallest change on the base tag:
   `composer update <package> --with-dependencies --no-install --no-scripts --no-plugins` (only the packages that moved are
   kept from the new lockfile, because a newer Composer also rewrites the metadata of the others),
   `npm install <package>@<version> --package-lock-only --ignore-scripts --no-save`, `go get <module>@<version>` then
   `go mod tidy`, or an image reference change. It writes the release notes, regenerates the release index with the base
   release's own generator, and runs the patch content check. Each fix is recorded with its advisory id, package or
   image, the shipped and fixed version or digest, the sources and a link.

A day without a qualifying fix changes no branch, tag, or release.

### Results {#results}

| Result | Meaning |
| --- | --- |
| `no-fix` | Every source answered and nothing qualifies. |
| `fix-available` | A candidate was planned. |
| `not-fully-checked` | A source did not answer. It is never reported as a day without fixes. |
| `blocked-fixes` | Findings qualify by severity but cannot be fixed automatically, or an open advisory makes CI refuse every patch. |
| `blocked` | The latest release failed a check, or its series conflicts with a newer normal release. |
| `published` | Set by the release workflow when a patch tag, its release, both assets, and every image are confirmed. |
| `publish-failed` | Set by the release workflow when that confirmation fails. The run summary names what is missing. |

### The status feed {#status-feed}

A live run writes its result to `status.json` on the `autopatch/status` branch. The branch holds only that file, and each
run adds one commit on top, without force. Fleet 2.8.4 and earlier read the feed from the `security-status` branch, so
every live run publishes the same `status.json` there too. The release workflow updates the same file after it confirms a patch, and
records the patch as `latest_patch`. A later daily run keeps `latest_patch` until a newer patch replaces it.

Fleet reads the feed from the GitHub contents API and shows it on the Fleet web Security page. The feed is information
only. It can say a run is overdue (no run for more than 3 days), a series is blocked, or a release is superseded. It
never makes a release trusted: Fleet checks every patch itself, as described in [How Fleet verifies](#fleet-verification).
A dry run writes no feed.

### Blocked fixes {#blocked-fixes}

These are reported in the run summary, never skipped silently:

- the fix exists only in a new major version;
- an advisory without a fix in the same major version makes the dependency audit of CI refuse every patch;
- there is no upstream fix, or no newer image in the same tag line fixes it;
- the candidate needs a change the patch content rule forbids (the prepare job fails and names the rule).

A High or Critical finding without a fix would also fail the image scan gate of CI. For that case only, the owner can add
a time-limited exception to `security/patch-exceptions.yaml` on the default branch: the advisory id, an expiry at most
90 days ahead, the evidence that it cannot be exploited, and who approved it. The finding is then listed as accepted in
the release notes of every patch published until the expiry. Expired or incomplete entries are ignored and reported.
There is no permanent ignore.

### Run it by hand {#dry-run}

In GitHub, open **Actions → Security patches → Run workflow**. **Dry run** is selected by default: the run plans and
prepares the candidate, shows the report in the run summary, and writes nothing. The same steps run locally against a
fixture file, with no network access and no remote writes:

```sh
python3 scripts/ci/security_patches.py plan --fixture world.json --out /tmp/patch-run
python3 scripts/ci/security_patches.py prepare --fixture world.json --out /tmp/patch-run --lockfile-only-fixture
python3 scripts/ci/security_patches.py status --fixture world.json --out /tmp/patch-run
```

`tests/ci/test_security_patches.py` shows the shape of the fixture file.

## Qualify and publish {#publish}

A live run (not a dry run) continues after the candidate is prepared:

1. **Push the branch.** The `push` job of `security-patches.yml` checks the candidate again with the default branch's
   checker and pushes one commit to `autopatch/X.Y` with a GitHub App token that can write only `autopatch/` branches.
   It never force-pushes. Creating the branch pushes the release tag's commit. Advancing it pushes a merge commit whose
   tree is the newer release, so the branch keeps the patches released from it. The candidate's tree goes on top as a
   new commit. A concurrency group per series keeps two runs from pushing at once.
2. **Qualify.** The push starts `ci.yml` on `autopatch/X.Y`, with the same jobs as every release: PHP, Go, the image
   builds and scans, the Compose runtime checks (authoritative DNS through DNSdist, proxying, uploaded TLS, caching and
   purge), the full backend end-to-end run, the scale run, the docs gate, and provenance. CI runs from the branch, so it
   is the workflow of the base release.
3. **Tag.** `security-release.yml` starts when that CI run succeeds. It runs default-branch code in the
   `security-release` environment and reads the candidate with git only. It tags only when all of these hold:
   - CI succeeded for the exact commit, and the commit is still the head of `autopatch/X.Y`;
   - the patch content rule passes again, and every recorded advisory is resolved: each package is at its fixed version
     or later, and each image advisory is gone from the CI run's image scans;
   - the base is still the latest release and the tag is the next free version. If either moved, it stops and the next
     daily run requalifies;
   - no tag of that name exists. If one exists at this commit and an allowed signer signed it, the run resumes without
     creating it again. If it points at another commit, the run is blocked and reports the collision.

   A push that only creates or advances the branch holds a release and nothing else, so the run stops with "nothing
   new to tag". The release notes of earlier patches in that tree are history, not a candidate.

   It then signs the annotated tag `vX.Y.(Z+1)` with the project machine user's SSH key, checks it against
   `security/allowed_signers`, and pushes it with the App token (the workflow token would not start CI).
4. **Publish.** The CI run of the tag publishes the images and the GitHub release exactly as for a normal release. Its
   `publish-images` job checks that GitHub shows the tag as **Verified** and runs the release tag policy.
5. **Confirm.** When that CI run succeeds, the `confirm` job of `security-release.yml` checks that GitHub shows the tag as
   Verified, that the release and both manifest assets exist, and that every image digest is published. Only then is the
   patch recorded as published.

A failed qualification or publication publishes nothing new, and the previous release stays the latest. Nothing is
retried by hand: the next daily run finds the same fixes again.

### Release notes of a patch {#patch-notes}

The candidate writes `docs/operations/releases/vX.Y.(Z+1).md`. Its front matter records the patch under
`security_patch`: the base release and, for each fix, the advisory id, ecosystem, package or image, the shipped and
fixed version or reference, the severity, the sources, and a link. Fleet and the checker read this record. The page
lists the fixed advisories, the changed versions, any accepted finding, "No database migration, no configuration
change", and how to install the patch with Fleet and return from it. The release index row is regenerated; it shows the
date as "Not recorded" because a patch does not change `CHANGELOG.md`.

## Forward every fix to dev {#forward}

After a patch is confirmed, `security-release.yml` brings the same fixes to `dev`, so the next normal release from
`main` already holds them and merges without conflicts:

1. A job without a token checks, for each recorded fix, whether `dev` already has it (the package at the fixed
   version or later, or the image at the patched reference or later in its tag line). A digest-only move keeps the
   tag, so `dev` still on the digest the patch replaced needs the fix, and any other digest of that tag is left as it
   is. It regenerates every missing update on `dev`'s own lockfiles and images with the package managers. It never cherry-picks, so a `dev` that has
   moved on still gets a correct change. It adds the patch's release notes and regenerates the release index with
   `dev`'s own generator.
2. A second job pushes the change to `autopatch/forward/vX.Y.Z-YYYYMMDD` (see [Branch names](#branches)) with the App token and opens one pull request to `dev`
   titled "Security patch vX.Y.Z: forward its fixes to dev". The description links the release and says, per
   advisory, "applied" or "already present on dev" with the evidence (the version or digest `dev` has). A retry
   replaces the branch and updates the same pull request; it never opens a second one.
3. If `dev` already has every fix and the release notes, no pull request is opened. If a fix cannot be applied
   safely, for example because `dev` moved the image to another tag line, the pull request opens as a draft that
   names the conflict, and a maintainer decides.
4. `security-forward-merge.yml` merges the pull request once CI passes, when it is not a draft, comes from the security
   patches app, targets `dev`, and changes only lockfiles, image references (in the production files and their copies in `compose.dev.yml` and
   `tests/e2e/`), the release notes, and the release index. `dev`'s existing rules still apply.

An `autopatch/X.Y` branch is never merged into `dev` or `main`. A failure while forwarding never touches the published
patch.

Routine Dependabot updates on `dev` are unchanged. A Dependabot security update that merges on `dev` still gets a
`<version>-secfix` marker tag. That tag marks the fix on `dev`; it is not a release, does not match `v*`, and never
starts a build. Security releases are the `vX.Y.Z` tags on `autopatch/X.Y`.

## One-time setup {#setup}

The workflows are inert until the project owner finishes these steps in GitHub. Until `SECURITY_PATCHES_LIVE` is
`true`, every run is a dry run that writes nothing.

<div class="steps">

1. **Machine user.** Create a GitHub user account used only for signing security patch tags. Turn on two-factor
   authentication. Give it a verified email address. Generate an Ed25519 SSH key pair for it on a trusted machine and
   add the public key to the account as a **Signing key** (Settings → SSH and GPG keys). The account needs no access
   to the repository: it never pushes.
2. **Allowed signers.** Put the machine user's public key in `security/allowed_signers` as
   `security-patches namespaces="git" ssh-ed25519 <public key>`, through a pull request into `main`, and publish it in a
   normal release signed with the owner's key. Fleet learns the new signer only from a release it already trusts.
3. **GitHub App.** Create a GitHub App owned by the organization, with no webhook, and with these repository
   permissions only: **Contents** read and write, **Pull requests** read and write, and **Metadata** read. Install it on
   this repository only. Generate a private key.
4. **Environment.** Create the environment `security-release` (Settings → Environments). Limit its deployment branches
   to the default branch. Add the secrets `SECURITY_PATCHES_APP_KEY` (the App's private key) and
   `SECURITY_PATCHES_SIGNING_KEY` (the machine user's private SSH signing key).
5. **Variables.** Add these repository variables (Settings → Secrets and variables → Actions → Variables):

   | Variable | Value |
   | --- | --- |
   | `SECURITY_PATCHES_APP_ID` | The App's ID |
   | `SECURITY_PATCHES_APP_LOGIN` | The App's bot login, `<app-slug>[bot]` |
   | `SECURITY_PATCHES_SIGNER_NAME` | The machine user's name, used as the tagger |
   | `SECURITY_PATCHES_SIGNER_EMAIL` | The machine user's verified email. GitHub shows the tag as **Verified** only when it matches |
   | `SECURITY_PATCH_MIN_SEVERITY` | Optional. `CRITICAL`, `HIGH` (default), `MODERATE`, or `LOW` |
   | `SECURITY_PATCHES_LIVE` | Leave unset until step 8 |

6. **Rulesets.** Add repository rulesets (Settings → Rules → Rulesets):

   | Target | Rules | Bypass |
   | --- | --- | --- |
   | Branches `autopatch/[0-9]*` | Restrict creations, updates, and deletions; block force pushes | The App |
   | Branch `autopatch/status` | Restrict creations, updates, and deletions; block force pushes | The App |
   | Branches `security/*`, which hold patches tagged before 2.8.5 | Restrict creations, updates, and deletions; block force pushes | The App |
   | Branch `security-status` | Restrict creations, updates, and deletions; block force pushes | The App |
   | Branches `autopatch/forward/**` | Restrict creations and updates. Leave deletions allowed: the merge workflow deletes the branch after merging | The App |
   | Tags `v*` | Restrict creations, updates, and deletions | The owner and the App |

   The App appears under **Add bypass** only after it is installed on the repository (step 3), so install it first.
   If the App cannot be added, leave these rulesets out: a restriction without the App on the bypass list stops the
   workflows. The App pushes the patch tags, so the `v*` ruleset must let it create tags. The forward pull request is merged with
   the workflow token: if `dev` requires an approving review, the pull request waits for a maintainer instead.
7. **Images.** Make each `ghcr.io/cdnfoundry` package public: open the organization's **Packages** tab, open the
   package, then **Package settings → Change visibility → Public**. If public is not offered, an organization owner first
   allows public packages under organization **Settings → Packages**. Fleet checks image digests and downloads release
   assets without credentials.
8. **First runs.** Open **Actions → Security patches → Run workflow** with **Dry run** selected, and read the summary.
   When it reports the latest release and a result you expect, set `SECURITY_PATCHES_LIVE` to `true`. The next daily
   run, or the next normal release, creates `autopatch/X.Y`.

</div>

Fleet needs no setup beyond a release that carries the `security-patches` signer. Operators turn on automatic installs
on their own Fleet machine; see [Fleet web: Security patches](fleet-web.md#security-patches).

## When something goes wrong {#recovery}

| Symptom | Cause and action |
| --- | --- |
| The daily run reports `not-fully-checked` | A source did not answer. The next run tries again. Nothing was published. |
| The daily run reports `blocked` for a series | A newer normal release lacks fixes released from `autopatch/X.Y`. Publish a normal release that carries them; the next run advances the branch. |
| The prepare job fails and names a rule | The fix needs a change the patch content rule forbids. Ship it in a normal release. |
| CI fails on `autopatch/X.Y` | Nothing is tagged. Read the failed job. The next daily run prepares the candidate again; a fix that needs code goes into a normal release. |
| The tag job reports a collision | A tag of that name points at another commit. Nothing is pushed. Pick the fix up in the next normal release; never move a pushed tag. |
| The status feed says `publish-failed` | The release, an asset, or an image is missing. Fleet refuses the tag. Publish a new patch or a normal release; do not repair the release by hand. |
| The forward pull request is a draft | A fix could not be applied on `dev` safely. A maintainer applies it in a normal pull request and closes the draft. |
| The machine user's key may be exposed | Remove the key from the account and from `SECURITY_PATCHES_SIGNING_KEY` at once, then follow [Release tag signing keys](signing-key-rotation.md#release-tag-keys). |

A security patch that is already installed is removed like any release: install a newer release, or use **Rollback** in
Fleet, which returns to the previous release.

## Handover and the six-month check {#handover}

Whoever takes over the project needs access to the App, the machine user, and the `security-release` environment.
Every six months, and at every handover:

- run the workflow by hand in dry run mode and read the summary;
- check that the App's permissions and installation are unchanged, and rotate its private key;
- check that the machine user still has two-factor authentication and only the one signing key;
- check that `security/patch-exceptions.yaml` holds no expired entry;
- check that the rulesets above are unchanged;
- read the last forward pull requests and confirm each was merged or closed.
