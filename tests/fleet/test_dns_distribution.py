"""The DNS distribution: the catalog and transfer default, the optional Lightning Stream copy through the object store, and the DNSdist packet cache."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)
from test_object_store_cluster import cluster, with_store_services  # noqa: F401

from cdnfoundry_fleet import dns_distribution as model
from cdnfoundry_fleet.common import RenderError, ValidationError
from cdnfoundry_fleet.firewall import render_firewall_script
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

REAL = Path(__file__).resolve().parents[2] / "compose.prod.yml"
PRIMARY_LIGHTNING = "launch=lmdb\nlmdb-lightning-stream=yes\napi-key=pdns-dev-api-key\n"
NODE_LIGHTNING = "launch=lmdb,geoip\nlmdb-lightning-stream=yes\napi-key=pdns-dev-api-key\n"


def with_dns_services(repo: Path) -> None:
    """The fixture Compose file gains the real Lightning Stream services and the settings the real DNS services read."""
    with_store_services(repo)
    real = yaml.safe_load(REAL.read_text(encoding="utf-8"))
    path = repo / "compose.prod.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name in ("pdns-lightning-primary", "pdns-lightning-node"):
        compose["services"][name] = real["services"][name]
    compose["services"]["pdns-primary"]["ports"] = real["services"]["pdns-primary"]["ports"]
    compose["services"]["pdns-primary"]["depends_on"] = {"pdns-db": {"condition": "service_started"}}
    compose["services"]["pdns-primary"]["healthcheck"] = real["services"]["pdns-primary"]["healthcheck"]
    compose["services"]["pdns-auth"]["healthcheck"] = real["services"]["pdns-auth"]["healthcheck"]
    compose["services"]["dnsdist"]["environment"] = real["services"]["dnsdist"]["environment"]
    compose["services"]["core"]["environment"]["DNS_DISTRIBUTION"] = "${DNS_DISTRIBUTION:?required}"
    compose.setdefault("networks", {}).update({"dns-private": {"internal": True}})
    compose.setdefault("volumes", {})["pdns-lmdb"] = {}
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
    (repo / "docker/pdns/primary-lightning.conf").write_text(PRIMARY_LIGHTNING, encoding="utf-8")
    (repo / "docker/pdns/pdns-lightning.conf").write_text(NODE_LIGHTNING, encoding="utf-8")
    (repo / "docker/lightning-stream").mkdir(exist_ok=True)
    (repo / "docker/lightning-stream/lightningstream.yaml").write_text("instance: ${LIGHTNING_STREAM_INSTANCE}\n", encoding="utf-8")
    (repo / "docker/lightning-stream/healthcheck.sh").write_text("exit 0\n", encoding="utf-8")


def fleet(store: FleetState) -> None:  # noqa: F811
    cluster(store, 3)
    add(store, node("dns-1", "dns", "192.0.2.31"))
    add(store, node("pop-1", "dns-edge", "192.0.2.41"))


def lightning(store: FleetState, **extra: object) -> None:  # noqa: F811
    with store.locked():
        store.configure_feature(store.load(), "dns_distribution", {"mode": "lightning_stream", **extra})


def render(store: FleetState, repo: Path, tmp_path: Path) -> Path:  # noqa: F811
    with store.locked():
        Renderer(repo, store, tmp_path / "bundles").render(store.load())
    return tmp_path / "bundles"


# -- the model --------------------------------------------------------------------------------------------


def test_the_default_is_the_catalog_and_transfer_path_with_the_packet_cache_off(store: FleetState) -> None:  # noqa: F811
    assert model.entry(store.load()) == {"mode": "axfr", "packet_cache_entries": 0, "packet_cache_max_ttl": 3}
    assert not model.lightning_enabled(store.load())


@pytest.mark.parametrize("settings", [
    {"mode": "gossip"}, {"packet_cache_entries": -1}, {"packet_cache_entries": 5_000_001}, {"packet_cache_entries": True},
    {"packet_cache_max_ttl": 0}, {"packet_cache_max_ttl": 31}, {"packet_cache_entries": "10"},
])
def test_settings_outside_their_bounds_are_refused(store: FleetState, settings: dict[str, object]) -> None:  # noqa: F811
    with store.locked(), pytest.raises(ValidationError):
        store.configure_feature(store.load(), "dns_distribution", settings)


def test_a_setting_not_given_keeps_its_previous_value(store: FleetState) -> None:  # noqa: F811
    with store.locked():
        store.configure_feature(store.load(), "dns_distribution", {"packet_cache_entries": 100000})
        state = store.configure_feature(store.load(), "dns_distribution", {"packet_cache_max_ttl": 5})
    assert state["features"]["dns_distribution"] == {"mode": "axfr", "packet_cache_entries": 100000, "packet_cache_max_ttl": 5}


@pytest.mark.parametrize("mode", ["auto", "enabled", "disabled"])
def test_lightning_stream_is_refused_without_a_distributed_or_external_store(store: FleetState, mode: str) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("hub-1", "hub", "192.0.2.50"))
    with store.locked():
        store.configure_feature(store.load(), "object_store", {"mode": mode})
        with pytest.raises(ValidationError, match="distributed or an external object store"):
            store.configure_feature(store.load(), "dns_distribution", {"mode": "lightning_stream"})


def test_lightning_stream_is_accepted_with_a_distributed_store_and_creates_the_reader_key(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    lightning(store)
    assert model.lightning_enabled(store.load())
    assert store.secret_path(model.READER_SECRETS[0]).exists() and store.secret_path(model.READER_SECRETS[1]).exists()


def test_the_object_store_cannot_be_turned_off_while_the_zones_travel_through_it(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    lightning(store)
    with store.locked(), pytest.raises(ValidationError, match="distributed or an external object store"):
        store.configure_feature(store.load(), "object_store", {"mode": "disabled"})


def test_an_external_store_endpoint_is_used_by_the_nodes_and_the_primary(store: FleetState) -> None:  # noqa: F811
    add(store, node("control-1", "control", "192.0.2.10"))
    with store.locked():
        store.configure_feature(store.load(), "object_store", {"mode": "external", "endpoint": "https://s3.example.net"})
        store.configure_feature(store.load(), "dns_distribution", {"mode": "lightning_stream"})
    state = store.load()
    assert model.store_endpoint_for_nodes(state) == model.store_endpoint_for_primary(state) == "https://s3.example.net"
    assert not store.secret_path(model.READER_SECRETS[0]).exists(), "an external store's reader key is the operator's"


# -- rendering ---------------------------------------------------------------------------------------------


def test_the_default_render_has_no_lightning_service_keeps_the_transfer_port_and_the_cache_off(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    out = render(store, source_repo, tmp_path)
    control = yaml.safe_load((out / "control-1/compose.yml").read_text())
    assert "pdns-lightning-primary" not in control["services"]
    assert control["services"]["pdns-primary"]["ports"], "the transfer port stays published"
    assert (out / "control-1/docker/pdns/primary.conf").read_text().startswith("gpgsql-password=")
    values = env_values(out / "control-1/.env.prod")
    assert values["DNS_DISTRIBUTION"] == "axfr"
    node_env = env_values(out / "dns-1/.env.prod")
    assert node_env["DNSDIST_PACKET_CACHE_ENTRIES"] == "0" and node_env["DNSDIST_PACKET_CACHE_MAX_TTL"] == "3"
    assert "pdns-lightning-node" not in yaml.safe_load((out / "dns-1/compose.yml").read_text())["services"]
    assert env_values(out / "pop-1/.env.prod")["EDGE_DNS_API_URL"] == "http://pdns-auth:8081"
    assert not (out / "dns-1/secrets/dns-lightning-access-key").exists()
    assert "5300" in render_firewall_script(store.load(), store.load()["nodes"]["control-1"])


def test_the_packet_cache_settings_reach_the_dns_nodes_in_either_mode(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    with store.locked():
        store.configure_feature(store.load(), "dns_distribution", {"packet_cache_entries": 250000, "packet_cache_max_ttl": 4})
    out = render(store, source_repo, tmp_path)
    values = env_values(out / "dns-1/.env.prod")
    assert (values["DNSDIST_PACKET_CACHE_ENTRIES"], values["DNSDIST_PACKET_CACHE_MAX_TTL"]) == ("250000", "4")


def test_the_primary_stores_zones_in_lmdb_and_publishes_no_transfer_port(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    lightning(store)
    out = render(store, source_repo, tmp_path)
    control = yaml.safe_load((out / "control-1/compose.yml").read_text())
    services = control["services"]
    assert "pdns-lightning-primary" in services and "pdns-lightning-node" not in services
    assert "ports" not in services["pdns-primary"], "no transfer port, IPv4 or IPv6"
    assert "pdns-db" not in services["pdns-primary"].get("depends_on", {})
    config = (out / "control-1/docker/pdns/primary.conf").read_text()
    assert "launch=lmdb" in config and "gpgsql" not in config and "api-key=" in config and "pdns-dev-api-key" not in config
    values = env_values(out / "control-1/.env.prod")
    assert values["DNS_DISTRIBUTION"] == "lightning_stream"
    assert values["DNS_LIGHTNING_PRIMARY_ENDPOINT"] == "http://object-store:8333"
    assert values["DNS_LIGHTNING_BUCKET"] == model.BUCKET
    assert values["CDNF_LIGHTNING_STREAM_IMAGE"].startswith("ghcr.io/cdnfoundry/cdnfoundry-lightning-stream:")
    # The primary writes with the object store's own key pair.
    assert (out / "control-1/secrets/dns-lightning-access-key").read_text() == store.read_secret("object-store-access-key")
    assert "dns-lightning-primary" in (out / "control-1/start.sh").read_text()
    assert "5300" not in render_firewall_script(store.load(), store.load()["nodes"]["control-1"])


def test_a_dns_node_receives_through_a_read_only_key_and_its_agent_runs_no_transfer_loop(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    lightning(store)
    out = render(store, source_repo, tmp_path)
    for name in ("dns-1", "pop-1"):
        services = yaml.safe_load((out / name / "compose.yml").read_text())["services"]
        assert "pdns-lightning-node" in services and "pdns-lightning-primary" not in services
        config = (out / name / "docker/pdns/pdns.conf").read_text()
        assert "launch=lmdb,geoip" in config and "pdns-dev-api-key" not in config
        values = env_values(out / name / ".env.prod")
        assert values["DNS_LIGHTNING_NODE_ENDPOINT"] == "https://192.0.2.21:8333"
        assert values["DNS_LIGHTNING_INSTANCE"] == name
        reader = store.read_secret(model.READER_SECRETS[0])
        assert (out / name / "secrets/dns-lightning-access-key").read_text() == reader
        assert reader != store.read_secret("object-store-access-key"), "a node never holds the writing key"
        assert "dns-lightning-node" in (out / name / "start.sh").read_text()
    assert env_values(out / "pop-1/.env.prod").get("EDGE_DNS_API_URL", "") == "", "the agent has no local DNS API to drive"


def test_the_store_has_a_second_identity_that_can_only_list_and_read_the_dns_bucket(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    lightning(store)
    out = render(store, source_repo, tmp_path)
    identities = json.loads((out / "store-1/secrets/object-store-s3.json").read_text())["identities"]
    assert [item["name"] for item in identities] == ["cdnfoundry", "dns-node-reader"]
    reader = identities[1]
    assert reader["actions"] == [f"Read:{model.BUCKET}", f"List:{model.BUCKET}"]
    assert reader["credentials"][0]["accessKey"] == store.read_secret(model.READER_SECRETS[0])


def test_without_lightning_stream_the_store_has_one_identity(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    out = render(store, source_repo, tmp_path)
    assert len(json.loads((out / "store-1/secrets/object-store-s3.json").read_text())["identities"]) == 1


def test_an_external_store_without_the_reader_key_stops_the_render_of_a_node(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    add(store, node("control-1", "control", "192.0.2.10"))
    add(store, node("dns-1", "dns", "192.0.2.31"))
    with store.locked():
        store.configure_feature(store.load(), "object_store", {"mode": "external", "endpoint": "https://s3.example.net"})
        store.configure_feature(store.load(), "dns_distribution", {"mode": "lightning_stream"})
        store.ensure_secret("object-store-external-access-key", value="control-key")
        store.ensure_secret("object-store-external-secret-key", value="control-secret")
        with pytest.raises(RenderError, match="can only list and read"):
            Renderer(source_repo, store, tmp_path / "bundles").render(store.load(), node_name="dns-1")
        store.ensure_secret(model.READER_SECRETS[0], value="reader-key")
        store.ensure_secret(model.READER_SECRETS[1], value="reader-secret")
        Renderer(source_repo, store, tmp_path / "bundles").render(store.load(), node_name="dns-1")
    assert (tmp_path / "bundles/dns-1/secrets/dns-lightning-access-key").read_text() == "reader-key"


def test_prometheus_scrapes_lightning_stream_only_in_that_mode_and_endpoints_are_never_empty(store: FleetState, source_repo: Path, tmp_path: Path) -> None:  # noqa: F811
    with_dns_services(source_repo)
    fleet(store)
    renderer = Renderer(source_repo, store, tmp_path / "bundles")
    state = store.load()
    monitor = state["nodes"]["control-1"]
    assert renderer._prometheus_dns_lightning_targets(state, monitor) == "[]\n"
    out = render(store, source_repo, tmp_path)
    for name in ("control-1", "dns-1", "pop-1"):
        values = env_values(out / name / ".env.prod")
        assert values.get("DNS_LIGHTNING_PRIMARY_ENDPOINT", "set") and values.get("DNS_LIGHTNING_NODE_ENDPOINT", "set"), "Compose refuses an empty required value"
    lightning(store)
    state = store.load()
    targets = yaml.safe_load(renderer._prometheus_dns_lightning_targets(state, state["nodes"]["control-1"]))
    by_node = {group["labels"]["node"]: group for group in targets}
    assert by_node["control-1"]["targets"] == ["pdns-lightning-primary:8500"] and by_node["control-1"]["labels"]["role"] == "dns-primary"
    assert by_node["dns-1"]["targets"] == ["192.0.2.31:8500"] and by_node["pop-1"]["labels"]["role"] == "dns-edge"
    assert "8500" in render_firewall_script(state, state["nodes"]["dns-1"])
