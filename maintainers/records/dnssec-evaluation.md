---
title: DNSSEC evaluation
description: What a prototype showed about signing zones, with measured answer sizes and query rates, and the recommendation.
---

# DNSSEC evaluation (FEAT-42)

**Recommendation: signing is possible, but only with the five conditions [below](#conditions) in place.** The owner admitted it on
1 January 2027 as [FEAT-44](../roadmap.md#feat-44), after 2.15.0. Nothing in the product signs a zone today, and this page changes nothing for users.

**What DNSSEC does.** The owner of a domain publishes a fingerprint of a key (a DS record) at the registrar. From then on, resolvers
that check signatures refuse every answer for that domain that the key did not sign. For example, a forged address for
`shop.example.com` is refused. So is the true address, if the nameserver lost the key.

Measured on 1 January 2027 on the development machine with PowerDNS 5.1.8 and DNSdist 2.1.4, in the repository's own configuration.
One ECDSA P-256 key per zone.

## Where the signing has to happen

| Design | Result |
| --- | --- |
| The hidden primary signs, nodes copy the signatures | **Not possible.** Plain records validate. A Geo DNS name and a proxied apex come back as "this does not exist", correctly signed, because the node chooses these answers at query time. Every validating resolver would believe it |
| Every node signs as it answers | **Works** for every case below, through DNSdist, with both ways of distributing zones |

With node signing, every DNS node holds the private key of every signed zone. Today a stolen node leaks no secret of a domain.

| Distribution | How the key reaches a node |
| --- | --- |
| Lightning Stream | By itself, with the zone: both nodes had it 1.8 seconds later. The private key is then also in the object store, in every snapshot |
| Signed transfers | Not at all. A transfer never carries a private key, so the agent on each node would need a new, encrypted way to get it, like certificate keys have |

## What validated, and the size of each answer

Checked with `delv` from a trust anchor, and the answers that depend on the country with dnspython. Both ways gave the same sizes.

| Question | Unsigned | Signed |
| --- | --- | --- |
| Proxied apex, visitor in the United States | 74 bytes | 190 bytes |
| Geo DNS, visitor in Asia | 78 | 194 |
| Wildcard | 70 | 348 |
| Geo DNS behind a wildcard | 83 | 362 |
| Proxied name (CNAME) | 85 | 201 |
| IPv6 address | 80 | 196 |
| MX with the mail server's addresses | 112 | 458 |
| DKIM key (TXT) | 490 | 606 |
| A type that does not exist | 112 | 388 |
| A name that does not exist | 115 | 568 |
| The zone's key | 107 | 243 |

No answer passed 1,232 bytes, the size that travels safely in one UDP packet. Larger answers help an attacker who forges the
sender: a signed "does not exist" is five times larger than an unsigned one.

## Queries per second

`tests/e2e/dns_benchmark.py --signed`, 1,000 zones, 2 CPUs for PowerDNS, 2 for DNSdist, 12 seconds per run, source limits lifted.
The clients ask with the DNSSEC bit. The host also ran other work, so compare the columns and do not read them as a capacity.

| Questions | Unsigned | Signed (NSEC) | Signed (NSEC3 narrow) |
| --- | --- | --- | --- |
| Names that exist, as fast as possible | 18,157 | 18,177 | 17,936 |
| Names that do not exist, 10,000 offered per second | 7,752 answered | 2,550 answered | 2,304 answered |
| Size of a "does not exist" answer | 104 bytes | 514 bytes | 762 bytes |

Ordinary traffic costs nothing measurable, because PowerDNS keeps finished signatures. A flood of random names is the weak point:
**a node answers about a third as many**, so the same attack needs a third of the traffic. NSEC also lets anyone list all
names of a zone; narrow NSEC3 prevents that and costs a little more.

Not measured: nodes with the LMDB store, and a mix of signed and unsigned zones under a flood.

## Changing nameservers without an outage

The parent keeps the DS record during the whole change, so the new nodes must sign with a key the parent already knows.

| The new node | What a validating resolver sees |
| --- | --- |
| Has the zone but no key yet | The domain is down ("broken trust chain") |
| Made its own key | The domain is down |
| Has the same key | Everything validates, on the old and the new node |

After the key was added, the node needed 18.8 seconds to serve it, because PowerDNS caches the keys of a zone. So the safe order is: key
first, then check every new node with a validator, then change the delegation. To stop signing, or to leave CDNFoundry, the DS record goes
first, and the key only after the DS record has expired everywhere.

## Conditions before building it {#conditions}

1. **Optional per zone, off by default**, and refused for a zone while one of its nodes cannot sign.
2. **Key delivery** to transfer nodes, encrypted for one node like certificate keys, and encrypted private keys in the object store and in backups.
   A lost key is an outage that no rollback fixes.
3. **A validator in the loop.** Each node's answer is validated before the DS record is shown to the user, and regularly after that, with an alert.
4. **A guard on every path that can break the chain**: nameserver change, moving a zone, deleting a domain, adding or restoring a DNS node. Each waits until
   the DS record is gone or the key is present.
5. **A limit for random names** in DNSdist per zone, measured again with the LMDB store.

## Run it again

```bash
CDNF_LIGHTNING_STREAM_IMAGE=<image> python3 tests/e2e/dnssec_evaluation.py --record results.json
python3 tests/e2e/dns_benchmark.py --signed nsec --dnssec-ok --lift-source-limit --lift-global-limit --profiles positive,nxdomain
```
