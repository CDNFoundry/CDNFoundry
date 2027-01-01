---
title: Replace the identity authority
description: Replace the certificate authority behind edge, hub, and DNS node identities while every host stays enrolled.
---

# Replace the identity authority

Every edge, hub, and DNS node proves who it is with a certificate. One certificate authority signs all of them: the **edge identity authority**. You will replace that authority while every host keeps its enrollment and keeps serving.

Think of a building that changes its badge printer. First the doors learn to accept both kinds of badge. Then everyone gets a new badge. Only when nobody carries an old badge do the doors stop accepting it.

**When you need it:** the authority's private key may have leaked, or the authority comes near its end date (ten years after Fleet created it). **When a step goes wrong:** hosts keep serving what they have, and you can go back at any time before the last step.

This is not the artifact signing key. That one has [its own rotation](signing-key-rotation.md). If both may have leaked, rotate the signing key first: agents accept the new authorities only because that key signed the list.

## Before you start

- The control plane and every host run a release that has this feature. An agent of an older release keeps working, but it cannot follow. Fleet names it and waits.
- With [two control nodes](control-plane-high-availability.md), the standby is healthy.
- No other change is waiting to be deployed.

## Replace it with Fleet {#with-fleet}

Each step changes the plan. `apply-config` deploys it. The panels and the connection between hosts and the control plane pause for a few seconds each time; visitors notice nothing.

<div class="steps">

1. **Trust both authorities.**

   ```bash
   cdnfoundry-fleet identity-authority start
   cdnfoundry-fleet apply-config
   ```

   Fleet creates the next authority. Every host receives a signed list that names both. No identity changes yet.

2. **Wait until every host has the list.**

   ```bash
   cdnfoundry-fleet identity-authority status
   ```

   `waiting_for` names the hosts that have not confirmed it. Agents ask every few seconds. Example: `"waiting_for": ["edge-fra-1"]`.

3. **Issue from the next authority.**

   ```bash
   cdnfoundry-fleet identity-authority issue
   cdnfoundry-fleet apply-config
   ```

   Every agent sees the change and renews its identity by itself. In the Admin panel, **Infrastructure > Edges** shows the column **Identity authority** while this runs: **Old** becomes **New**.

4. **Wait until no host is left on the old authority.** Run `status` again. `on_current` lists the ones that are.

5. **Remove the old authority.**

   ```bash
   cdnfoundry-fleet identity-authority finish
   cdnfoundry-fleet apply-config
   ```

   Expected result: `status` shows `"step": "none"`, and an identity from the old authority opens nothing. **This step cannot be undone.** Fleet keeps the old certificate and key in its vault, under `pki/retired`.

</div>

In Fleet web the same steps are on the **Secrets** page. Deploy the changes after each one.

## A host is offline {#offline-hosts}

Fleet refuses `issue` and `finish` while a host has not followed, and names it. You have three choices:

| Choice | When |
| --- | --- |
| Wait | The host comes back soon. Both authorities work for as long as you like |
| Disable or delete the edge | The host is gone for good. Disabled edges are not counted |
| `--leave-behind` | You cannot wait, for example after a leak. The host loses its identity and has to be [enrolled again](../guides/edges.md) |

A host that comes back between steps 3 and 5 renews by itself.

## Go back {#go-back}

```bash
cdnfoundry-fleet identity-authority back
cdnfoundry-fleet apply-config
```

`back` undoes one step. After step 3, new identities come from the old authority again, and the hosts that had moved return by themselves. Run `back` a second time to drop the next authority. Fleet refuses that while a host still holds an identity from it.

## Without Fleet {#without-fleet}

On a manual installation you make the same three changes in the control node's files. Run the status command between them:

```bash
docker compose --env-file .env.prod exec core php artisan cdnf:edge-identity:status
```

It prints `not_informed`, `on_current`, and `on_next`: the hosts that lack the list, and the hosts on each authority.

<div class="steps">

1. Create the next authority. Its name must differ from the current one: two authorities with one name cannot be told apart.

   ```bash
   openssl ecparam -name prime256v1 -genkey -noout -out edge-identity-next-ca.key
   openssl req -x509 -new -sha256 -key edge-identity-next-ca.key -out edge-identity-next-ca.crt -days 3650 \
     -subj "/CN=CDNFoundry Edge Identity CA 2" \
     -addext "basicConstraints=critical,CA:TRUE,pathlen:0" -addext "keyUsage=critical,keyCertSign,cRLSign"
   chown root:82 edge-identity-next-ca.key && chmod 0640 edge-identity-next-ca.key
   ```

2. Keep a copy of the certificate file named by `EDGE_IDENTITY_CA_CERTIFICATE`. Then append the new certificate to it, below the current one. Set `EDGE_IDENTITY_NEXT_CA_PRIVATE_KEY` to the path of the new key. Recreate `core`, `horizon`, `scheduler`, and `edge-control`:

   ```bash
   docker compose --env-file .env.prod --profile control up -d --force-recreate --no-deps core horizon scheduler edge-control
   ```

   Wait until `not_informed` is empty.

3. Set `EDGE_IDENTITY_ISSUER=next` and recreate the same services. Wait until `on_current` is empty.

4. Leave only the new certificate in the certificate file, point `EDGE_IDENTITY_CA_PRIVATE_KEY` at the new key, and clear `EDGE_IDENTITY_NEXT_CA_PRIVATE_KEY` and `EDGE_IDENTITY_ISSUER`. Recreate the services.

5. Copy the new certificate file to every edge, hub, and DNS node, to the path in `EDGE_IDENTITY_CA_CERTIFICATE`. Running agents do not need it. A host that you enroll again later does.

</div>

To go back before step 4, set `EDGE_IDENTITY_ISSUER=current` and recreate the services.

Both authority keys belong to the secrets you back up. See [Backup and recovery](backup-and-recovery.md).

## What the agents accept {#what-agents-accept}

The control plane serves the list of authorities over the [edge agent API](../reference/api/edge-agent.md), signed with the artifact signing key. An agent refuses a list that has a wrong signature, more than two authorities, or a certificate that is not an authority. It then keeps the list it has and logs `identity_authorities_rejected`. Hubs use the same list to decide which agents may connect.
