# Security patch pipeline

How the project's security patch automation runs, and how a maintainer sets it up and keeps it healthy. This is
maintainer material and is not published with the documentation. What a patch may change, who may sign a release tag,
and how Fleet verifies and installs a patch are described for operators in
[Automated security patches](../docs/operations/security-patches.md).

## Branch names {#branches}

Every branch the automation owns starts with `autopatch/`, so it never looks like human release work:

| Branch | Holds | Lifetime |
| --- | --- | --- |
| `autopatch/X.Y` | The patches of series X.Y. Patch tags `vX.Y.Z` are signed on it | Created from a release tag. Deleted by the owner once a newer normal release replaced the series; its released patches stay as tags |
| `autopatch/forward/vX.Y.Z-YYYYMMDD` | The pull request that forwards patch `vX.Y.Z` to `dev`. The date is the UTC day the patch was tagged | Deleted after the merge |
| `autopatch/status` | The status feed, one `status.json` | Permanent |

Patches tagged before this naming were released from `security/X.Y`. Those branches and tags stay; the release tag
check still accepts them. Keep the `security-status` branch too: Fleet 2.8.4 and earlier read the feed there.

## The daily run {#daily-run}

`.github/workflows/security-patches.yml` runs every day at 03:23 UTC, after every successful CI run of a release tag,
and on demand. It runs the code of the default branch, with a read-only token and no secrets. Only a
manual dry run uses the branch it is started from, so a change to the checker can be tried before it is merged.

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

   CI insists on more than the minimum severity: `scripts/ci/dependency_audit.py` fails on any Composer advisory with a
   fix, also for a development package, and on npm advisories from moderate up
   ([rule](../docs/operations/security-patches.md#without-a-fix)). Such a fix never starts a patch on its own, but it
   joins a patch that has a qualifying fix. CI and the run ask the same function
   (`Packagist.releases_without` in `security_patch_sources.py`) whether a Composer range has a fixed release, also for a
   range that ends in `<=`. A `rebuild` fix is claimed only when it is the whole patch, because a rebuild cannot be
   proved before CI has built the images. If any source does not answer, no candidate is pushed.
5. **Prepare the candidate.** A second job, also without a token, applies the smallest change on the base tag:
   `composer update <package> --with-dependencies --no-install --no-scripts --no-plugins` (only the packages that moved are
   kept from the new lockfile, because a newer Composer also rewrites the metadata of the others),
   `npm install <package>@<version> --package-lock-only --ignore-scripts --no-save`, `go get <module>@<version>` then
   `go mod tidy`, or an image reference change. It writes the release notes, regenerates the release index with the base
   release's own generator, and runs the patch content check. A fix the package manager cannot install is undone and
   reported as blocked; without any installable fix there is no candidate. Composer runs with
   `COMPOSER_NO_SECURITY_BLOCKING=1`, because Composer 2.9 and later otherwise refuse to resolve a set that holds an
   open advisory, even one without a fix. `composer install` from the lock is not affected. A developer who meets that
   refusal adds `--no-blocking` to `composer update`; the CI audit still judges the result. Each fix is recorded with its advisory id, package or
   image, the shipped and fixed version or digest, the sources and a link.

A day without a qualifying fix changes no branch, tag, or release.

### What turns a run red {#red-runs}

Only a real error: a candidate that breaks the patch content rule, a package manager failure that is neither a silent
registry nor an impossible version, a branch or tag push that is refused, a missing app token or signing key, a
publication that cannot be confirmed, or a failed test in the qualification run.

A live run that ends `not-fully-checked` or `blocked` is also red, because the latest release was not checked and no
patch can follow. The status feed is published first. One red day can be a source that was down; the same reason on two
days needs a maintainer. A dry run stays green. A rebuild that does not clear its finding is not tagged and does not fail.
Candidates qualify with `CDNF_SECURITY_REPORT_ONLY` set by `ci.yml`, so audits and image scans report there without
failing. Branches made from releases older than this rule run their own older `ci.yml`.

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
never makes a release trusted: Fleet checks every patch itself, as described in [How Fleet verifies](../docs/operations/security-patches.md#fleet-verification).
A dry run writes no feed.

### Blocked fixes {#blocked-fixes}

These are reported in the run summary, never skipped silently:

- the fix exists only in a new major version;
- the package manager cannot install the fix beside the other requirements;
- a rebuild finding beside other fixes, which the patch does not claim;
- there is no upstream fix, or no newer image in the same tag line fixes it;
- the candidate needs a change the patch content rule forbids (the prepare job fails and names the rule).

A finding without a fix fails no check and needs no entry anywhere. The owner may still record an accepted High or
Critical finding in `security/patch-exceptions.yaml` on the default branch: the advisory id, an expiry at most 90 days
ahead, the evidence that it cannot be exploited, and who approved it. It is then listed as accepted, not blocked, and
named in the release notes of every patch until the expiry. Expired or incomplete entries are ignored and reported.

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


Fleet needs no setup beyond a release that carries the `security-patches` signer. Operators turn on automatic installs
on their own Fleet machine; see [Fleet web: Security patches](../docs/operations/fleet-web.md#security-patches).

## When something goes wrong {#recovery}

| Symptom | Cause and action |
| --- | --- |
| The daily run is red and reports `not-fully-checked` | A source did not answer; the summary names it. The next run tries again, and nothing was published. If the same source is named again, fix the cause. For example, a registry that is missing from `Registry.TOKENS` in `scripts/ci/security_patch_sources.py` is never read. |
| The daily run reports `blocked` for a series | A newer normal release lacks fixes released from `autopatch/X.Y`. Publish a normal release that carries them; the next run advances the branch. |
| The prepare job fails and names a rule | The fix needs a change the patch content rule forbids. Ship it in a normal release. |
| CI fails on `autopatch/X.Y` | Nothing is tagged. Read the failed job. The next daily run prepares the candidate again; a fix that needs code goes into a normal release. |
| The tag job reports a collision | A tag of that name points at another commit. Nothing is pushed. Pick the fix up in the next normal release; never move a pushed tag. |
| The status feed says `publish-failed` | The release, an asset, or an image is missing. Fleet refuses the tag. Publish a new patch or a normal release; do not repair the release by hand. |
| The forward pull request is a draft | A fix could not be applied on `dev` safely. A maintainer applies it in a normal pull request and closes the draft. |
| The machine user's key may be exposed | Remove the key from the account and from `SECURITY_PATCHES_SIGNING_KEY` at once, then follow [Release tag signing keys](release-signing-keys.md). |

A security patch that is already installed is removed like any release: install a newer release, or use **Rollback** in
Fleet, which returns to the previous release.

The run on 1 January 2027 from `dev` was the first complete one for 2.12.0: it read every source, found 256 findings with a fix in seven
images, and prepared a `v2.12.1` that passed the patch content rule. Before that, the check called these findings unfixable, because
it read only the first 1,000 tags of an image and refused tags that start with `v`.

A patch also fails when a test expects a fixed version number. Tests read the version from the pinned image instead.

## Handover and the six-month check {#handover}

Whoever takes over the project needs access to the App, the machine user, and the `security-release` environment.
Every six months, and at every handover:

- run the workflow by hand in dry run mode and read the summary;
- check that the App's permissions and installation are unchanged, and rotate its private key;
- check that the machine user still has two-factor authentication and only the one signing key;
- check that `security/patch-exceptions.yaml` holds no expired entry;
- check that the rulesets above are unchanged;
- read the last forward pull requests and confirm each was merged or closed.
