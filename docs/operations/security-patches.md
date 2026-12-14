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

A security patch `vX.Y.(Z+1)` changes, relative to its base tag, only:

- `core/composer.lock`, `core/package-lock.json`, `edge-agent/go.mod`, `edge-agent/go.sum`, `edge-gateway/go.mod` and
  `edge-gateway/go.sum`, and in them only the packages its recorded advisories name, plus the dependencies the package
  manager moves with them;
- `image:` values in `compose.prod.yml` and `FROM` lines in Dockerfiles: the same repository and tag line, with only the
  last version number and the digest changed (for example `18.6-alpine3.22` to `18.7-alpine3.22`, never `18` to `19`);
- one new file, its release notes `docs/operations/releases/vX.Y.(Z+1).md`, and the regenerated release index.

`scripts/ci/security_patch_policy.py` refuses anything else: migrations, workflows, scripts, application code, Compose
topology, configuration, settings, and any dependency no advisory names. A patch therefore needs no database or
configuration change, and the `VERSION` file stays at the base release.

## Who signs a release tag {#signers}

`security/allowed_signers` lists the keys that may sign release tags, in the git SSH allowed signers format:

| Principal | Key | May sign |
| --- | --- | --- |
| `release-owner` | The owner's SSH signing key | Every release tag. Normal releases are tagged on `main`. |
| `security-patches` | The project machine user's SSH signing key | Only security patch tags on `security/X.Y`, whose release notes record the patch and its base. |

The `security-patches` line stays commented out until the owner completes the one-time setup. Until then no security
patch release verifies.

## How Fleet verifies a release {#fleet-verification}

Before `set-release`, `upgrade`, or the **Upgrade** page builds and signs a manifest for the release your checkout is
on, Fleet checks two independent proofs:

1. **The tag signer.** The tag must be a signed annotated tag, and `git verify-tag` with the allowed signers file must
   name a principal that may sign that kind of tag. The checkout must be on that tag.
2. **The CI signature.** Fleet downloads `release-manifest.json` and `release-manifest.sigstore.json` from the GitHub
   release of the tag and checks the bundle with the same pinned cosign image CI signs with, for the identity
   `https://github.com/CDNFoundry/CDNFoundry/.github/workflows/ci.yml@refs/tags/<tag>` and the issuer
   `https://token.actions.githubusercontent.com`. The manifest must name the tag and the commit the checkout is on.

Fleet then takes the seven project image digests from that verified manifest, checks that the registry holds each of
them, and builds and signs its own manifest from the checkout. It no longer looks up image digests by tag. Verification
needs Docker on the Fleet machine, to run the cosign image, and HTTPS access to `api.github.com` and `ghcr.io`.

Fleet pins the allowed signers file in its vault the first time a release verifies. After that, it reads signers only
from the vault. A release whose own `security/allowed_signers` differs replaces the pinned file only after its tag
verified against the pinned file, so a key rotation reaches Fleet only through a release signed by a key it already
trusts. A checkout that swaps in its own signers file changes nothing.

A manifest you sign yourself and paste or pass with `--manifest` is checked against your pinned key as before; Fleet
does not look it up on GitHub.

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
