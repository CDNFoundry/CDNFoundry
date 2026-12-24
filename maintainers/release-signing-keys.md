# Release signing keys

How a maintainer rotates the keys that sign release tags. Not published with the documentation.

Release tags are signed with SSH keys listed in `security/allowed_signers`: `release-owner` for every release, and
`security-patches` for security patches only (see [Who signs a release tag](../docs/operations/security-patches.md#signers)). Fleet pins the
file in its vault and accepts a changed file only from a release whose tag verifies against the pinned one.

1. Generate the new key on a trusted machine. For the machine user, add the public key to its GitHub account as a
   signing key. For the owner, add it to the owner's account.
2. In a pull request into `main`, add the new key to `security/allowed_signers` with the same principal, and keep the
   old key. Publish a normal release signed with a key that is already listed.

   Expected result: Fleet machines that install this release pin the new file.
3. Start signing with the new key. For the machine user, replace `SECURITY_PATCHES_SIGNING_KEY` in the
   `security-release` environment.
4. In a later normal release, remove the old key from `security/allowed_signers`, then remove it from the GitHub
   account.


If a key is exposed, remove it from the GitHub account and the environment secret at once, and publish a release that
removes it from `security/allowed_signers`. A Fleet machine that has not installed that release still trusts the old
key: tell operators to upgrade.
