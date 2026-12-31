# Server counts of the Fleet design templates

Status: **confirmed by the owner on 2026-12-25**, including a Test design below the review rules (marked as not for production) and
Many domains without a control standby. These are the counts `topology suggest` uses
(`scripts/cdnfoundry_fleet/design_templates.json`). A correction is a change of that file only; the schema check and
`tests/fleet/test_design.py` refuse a count the topology review rejects. While `status` in the file is `proposed`, Fleet says so next to the counts.

`min` is the number of places marked **needed**. `rec` adds the places marked **optional**. "Per city" and "per region"
multiply by the cities or regions the owner names. Edge places are also added when the
[sizing calculator](../scripts/sizing-calculator.py) says the stated traffic needs more (marked as an estimate).

| Template | Role | Min | Rec | Per | Source |
| --- | --- | ---: | ---: | --- | --- |
| Test | control | 1 | 1 | fleet | [Hardware requirements](../docs/operations/hardware-requirements.md) |
| Test | dns-edge | 1 | 2 | fleet | Hardware requirements, smallest useful setup; review rule `dns-node-count` |
| Small production | control | 1 | 1 | fleet | [Reference architecture A](../docs/architecture/production-reference-architectures.md) |
| Small production | dns-edge | 2 | 2 | fleet | Architecture A; review rules `dns-node-count`, `edge-pops`, `nameservers-locations` |
| Small production | monitoring | 0 | 1 | fleet | Place each role (0: shares the control host) |
| One region, HA | control | 1 | 1 | fleet | Place each role |
| One region, HA | control standby | 1 | 1 | fleet | Place each role; review rule `control-standby-location` |
| One region, HA | dns-edge | 2 | 3 | fleet | Review rules `dns-node-count`, `edge-pops`; third is N+1 ([capacity formulas](records/completed-items-2-12.md#capacity-formulas)) |
| One region, HA | monitoring | 0 | 1 | fleet | Place each role |
| Several regions | control, control standby | 1 + 1 | 1 + 1 | fleet | Place each role; review rule `control-standby-location` |
| Several regions | dns | 2 | 3 | fleet | Review rules `dns-node-count`, `nameservers-locations`; third lets a shared address lose one |
| Several regions | edge | 1 | 2 | city (at least 2 cities) | Architecture C: 2 or more PoPs; N+1 per PoP |
| Several regions | hub | 2 | 2 | region | Review rule `hub-per-region` |
| Several regions | monitoring | 1 | 1 | fleet | Place each role: not on an edge |
| Many domains | control | 1 | 1 | fleet | Place each role |
| Many domains | dns | 2 | 3 | fleet | Review rules `dns-node-count`, `nameservers-locations` |
| Many domains | edge | 1 | 2 | city (at least 3 cities) | Architecture C; N+1 per PoP |
| Many domains | database standby, witness | 1 + 1 | 1 + 1 | fleet | [Database failover](../docs/operations/database-failover.md) |
| Many domains | application | 2 | 4 | fleet | **Estimate**; roadmap sizing for 1,000,000 domains (3 and 1 spare) |
| Many domains | object-store | 3 | 4 | fleet | [The object store](../docs/operations/object-store.md); roadmap sizing |
| Many domains | clickhouse | 2 | 4 | fleet | Review rule `clickhouse-spare`; 2 shards x 2 replicas (**estimate**, roadmap sizing) |
| Many domains | clickhouse-keeper | 3 | 3 | fleet | [ClickHouse cluster](../docs/operations/clickhouse-cluster.md) |
| Many domains | monitoring | 1 | 1 | fleet | Telemetry on a dedicated host |
| Anycast | control | 1 | 1 | fleet | Place each role |
| Anycast | control standby | 0 | 1 | fleet | Place each role |
| Anycast | dns-edge | 2 | 3 | fleet | Review rule `shared-address-locations`; `MINIMUM_SHARED_SERVERS` = 2 others |
| Anycast | monitoring | 0 | 1 | fleet | Place each role |
| DNS only | control | 1 | 1 | fleet | Place each role |
| DNS only | control standby | 0 | 1 | fleet | Place each role |
| DNS only | dns | 2 | 3 | fleet | Review rules `dns-node-count`, `nameservers-locations` |
| DNS only | monitoring | 0 | 1 | fleet | Place each role |
| Expand | (from the running fleet) | | | | Topology review findings, plus a control standby |

Totals with the default two cities (`eu:frankfurt,amsterdam`): Test 2 / 3, Small 3 / 4, One region HA 4 / 6.
Several regions with 3 cities in one region: 10 / 14. Many domains with 3 cities: 19 / 28.

## Decisions for the owner

1. **The counts above**, in particular application, ClickHouse and object-store counts, which are estimates.
2. **The Test template does not pass the review at its minimum size** (one DNS node, one PoP). It is marked not for
   production, and names the three rules it accepts. The other templates pass at both sizes.
3. **DNS only** has no PoPs, so the review rule `edge-pops` does not apply while no edge host exists.
4. **Many domains has no control standby.** Fleet refuses a two-node control plane together with database failover. The
   roadmap example "two control nodes, three database members" cannot be built; the design uses one control node, a
   database standby, and a witness.
5. **Regional hubs** are only in "Several regions".
