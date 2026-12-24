"""How zones reach the DNS nodes, and the DNSdist packet cache.

`axfr` (the default) is the catalog zone with TSIG-signed transfers from a PostgreSQL-backed primary. `lightning_stream` stores
the primary's zones in LMDB and copies the database to every node through the object store with PowerDNS Lightning Stream: a
change reaches a node as one snapshot, with no NOTIFY and no transfer per zone. It is optional and off by default, and Fleet
refuses it unless the object store is reachable from the DNS nodes (a distributed or an external store). The DNSdist packet
cache applies in both modes and is off until `packet_cache_entries` is positive.

This module holds the pure rules; rendering is in `render`.
"""
from __future__ import annotations

from typing import Any

from . import object_store as store_module
from .common import ValidationError

DNS_DISTRIBUTION_MODES = {"axfr", "lightning_stream"}
# Rendered while a Lightning Stream endpoint is not in use, because Compose refuses an empty required value.
UNUSED_ENDPOINT = "http://object-store:8333"
BUCKET = "cdnfoundry-dns-lightning"
# Written by the object store service (Fleet generates them) or supplied by the operator for an external store. A DNS node
# gets the reader pair, which can list and read the DNS bucket and write nothing, so a stolen node cannot change any zone.
READER_SECRETS = ("dns-lightning-reader-access-key", "dns-lightning-reader-secret-key")
EXTERNAL_READER_NOTE = "an external object store: create a key that can only list and read the bucket for the nodes"
MAX_PACKET_CACHE_ENTRIES = 5_000_000
DEFAULT_PACKET_CACHE_MAX_TTL = 3


def entry(state: dict[str, Any]) -> dict[str, Any]:
    section = state.get("features", {}).get("dns_distribution", {})
    return {
        "mode": section.get("mode", "axfr"),
        "packet_cache_entries": int(section.get("packet_cache_entries", 0)),
        "packet_cache_max_ttl": int(section.get("packet_cache_max_ttl", DEFAULT_PACKET_CACHE_MAX_TTL)),
    }


def lightning_enabled(state: dict[str, Any]) -> bool:
    return entry(state)["mode"] == "lightning_stream"


def normalize(config: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """The stored settings; every field not given keeps its previous value."""
    mode = config.get("mode", previous.get("mode", "axfr"))
    if mode not in DNS_DISTRIBUTION_MODES:
        raise ValidationError(f"Invalid DNS distribution mode: {mode!r}. Use {' or '.join(sorted(DNS_DISTRIBUTION_MODES))}")
    entries = config.get("packet_cache_entries", previous.get("packet_cache_entries", 0))
    max_ttl = config.get("packet_cache_max_ttl", previous.get("packet_cache_max_ttl", DEFAULT_PACKET_CACHE_MAX_TTL))
    if isinstance(entries, bool) or not isinstance(entries, int) or not 0 <= entries <= MAX_PACKET_CACHE_ENTRIES:
        raise ValidationError(f"packet_cache_entries must be a whole number from 0 (off) to {MAX_PACKET_CACHE_ENTRIES}")
    if isinstance(max_ttl, bool) or not isinstance(max_ttl, int) or not 1 <= max_ttl <= 30:
        raise ValidationError("packet_cache_max_ttl must be a whole number of seconds from 1 to 30")
    return {"mode": mode, "packet_cache_entries": entries, "packet_cache_max_ttl": max_ttl}


def validate_state(state: dict[str, Any]) -> None:
    section = state.get("features", {}).get("dns_distribution")
    if section is None:
        return
    normalize(section, {})
    if not lightning_enabled(state):
        return
    kind = store_module.kind(state)
    if kind not in {"distributed", "external"}:
        raise ValidationError(
            "The Lightning Stream DNS distribution copies the zone database through the object store, and the DNS nodes must reach it. "
            "Configure a distributed or an external object store first (configure-object-store --mode distributed or external); "
            f"the object store is currently {kind}")
    if not any(node.get("role") == "control" and node.get("enabled", True) for node in state.get("nodes", {}).values()):
        raise ValidationError("The Lightning Stream DNS distribution needs an enabled control node for the primary")


def store_endpoint_for_nodes(state: dict[str, Any]) -> str:
    """The address a DNS node reaches the object store at. A distributed store has no balancer on a DNS node, so the node
    uses the first serving store node; the S3 gateway presents a certificate for that address, issued by the fleet CA."""
    kind = store_module.kind(state)
    if kind == "external":
        return str(store_module.entry(state)["endpoint"])
    serving = store_module.serving_nodes(state)
    if kind != "distributed" or not serving:
        raise ValidationError("No object store node is available for the DNS nodes to read from")
    from .network import store_address  # network reads this module

    return f"https://{store_address(state, serving[0])}:{store_module.S3_PORT}"


def store_endpoint_for_primary(state: dict[str, Any]) -> str:
    """The primary is on the control node, where the balancer (distributed) or the service address (external) is the same one the control plane uses."""
    return "http://object-store:8333" if store_module.kind(state) == "distributed" else str(store_module.entry(state)["endpoint"])


def needs_agent(state: dict[str, Any], node: dict[str, Any]) -> bool:
    """A DNS-only host whose zones arrive by transfer: an agent gives it the transfer key, the catalog zone and each change.

    A dns-edge host has its PoP agent for that, and with Lightning Stream the object store carries the zones.
    """
    return node["role"] == "dns" and not lightning_enabled(state)


def agent_runs(state: dict[str, Any], node: dict[str, Any]) -> bool:
    """The agent starts only once the control plane has given the node an identity."""
    return needs_agent(state, node) and bool(node.get("extra_env", {}).get("EDGE_ID"))
