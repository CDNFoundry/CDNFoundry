"""The ClickHouse cluster and hub telemetry: unchanged bundles while off, what each host runs, plans and refusals."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)
from test_monitoring_cluster import compose, fleet, member, read, render

from cdnfoundry_fleet import clickhouse_cluster as cluster, hub_telemetry as hubs, network
from cdnfoundry_fleet.checks import clickhouse_checks
from cdnfoundry_fleet.clickhouse_cluster_ops import ClickHouseOps
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]


def hosts(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    add(store, member("hub-ap", "hub", 32, "ap"))
    add(store, member("ch-1", "clickhouse", 50))
    add(store, member("ch-2", "clickhouse", 51))
    add(store, member("ck-1", "clickhouse-keeper", 61))
    add(store, member("ck-2", "clickhouse-keeper", 62))
    add(store, member("ck-3", "clickhouse-keeper", 63))


def configure(store: FleetState, feature: str, config: dict) -> None:  # noqa: F811
    store.configure_feature(store.load(), feature, config)


def clustered(store: FleetState, replicas: dict | None = None, **extra) -> None:  # noqa: F811
    hosts(store)
    configure(store, cluster.FEATURE, {
        "seed": "control-1", "replicas": replicas or {"control-1": 1, "ch-1": 1},
        "keepers": {"ck-1": 1, "ck-2": 2, "ck-3": 3}, **extra,
    })


def files(bundles: Path, name: str) -> dict:
    return {p.relative_to(bundles / name): p.read_bytes() for p in (bundles / name).rglob("*")
            if p.is_file() and not str(p.relative_to(bundles / name)).startswith("pki")}


def test_a_fleet_without_the_sections_renders_as_before(store, tmp_path) -> None:  # noqa: F811
    hosts(store)
    before = render(store, tmp_path, "before")
    configure(store, cluster.FEATURE, {})
    configure(store, hubs.FEATURE, {"mode": "disabled"})
    features = store.load()["features"]
    assert cluster.FEATURE not in features and hubs.FEATURE not in features
    after = render(store, tmp_path, "after")
    for name in ("control-1", "edge-eu", "hub-eu", "dns-ap"):
        assert files(before, name) == files(after, name)
    assert "init.sql" in str(compose(after, "control-1")["clickhouse"]["volumes"])
    assert "telemetry-relay" not in compose(after, "edge-eu")


def test_edges_send_to_the_hubs_of_their_region_first(store, tmp_path) -> None:  # noqa: F811
    hosts(store)
    configure(store, hubs.FEATURE, {"mode": "enabled"})
    bundles = render(store, tmp_path)
    edge = compose(bundles, "edge-eu")
    assert "generated/telemetry/vector.yaml" in str(edge["vector"]["volumes"])
    assert "telemetry-relay" in edge
    sinks = read(bundles, "edge-eu", "generated/telemetry/vector.yaml")["sinks"]
    assert {s["type"] for n, s in sinks.items() if n in hubs.PORTS} == {"vector"}
    assert all(s["buffer"]["type"] == "disk" for n, s in sinks.items() if n in hubs.PORTS)
    relay = (bundles / "edge-ap" / "generated/telemetry/relay.conf").read_text()
    assert "server 10.20.0.32:6441 max_fails=1 fail_timeout=10s;" in relay
    assert "server 10.20.0.30:6441 max_fails=1 fail_timeout=10s backup;" in relay
    hub = read(bundles, "hub-eu", "generated/telemetry/hub.yaml")
    assert set(hub["sinks"]) == set(hubs.PORTS) | {"prometheus"}
    assert all(s["tls"]["verify_certificate"] for n, s in hub["sources"].items() if n != "internal_metrics")
    collector = compose(bundles, "hub-eu")["telemetry-hub"]
    assert collector["ports"][:-1] == [f"10.20.0.30:{port}:{port}/tcp" for port in hubs.PORTS.values()]
    assert collector["ports"][-1].endswith(":9598")
    assert "EDGE_STATUS_TOKEN" not in collector["environment"]
    assert (bundles / "hub-eu" / "pki/telemetry/server.key").exists()
    assert (bundles / "edge-eu" / "pki/telemetry/client.key").exists()
    firewall = (bundles / "hub-eu" / "firewall.sh").read_text()
    assert "6441" in firewall and "10.20.0.40" in firewall


def test_the_relay_never_resumes_a_session_with_a_hub(store, tmp_path) -> None:  # noqa: F811
    hosts(store)
    configure(store, hubs.FEATURE, {"mode": "enabled"})
    relay = (render(store, tmp_path) / "edge-eu/generated/telemetry/relay.conf").read_text()
    assert relay.count("proxy_ssl_session_reuse off;") == relay.count("proxy_ssl on;") == len(hubs.PORTS)


def test_hub_telemetry_needs_a_hub(store) -> None:  # noqa: F811
    add(store, member("control-1", "control", 10))
    store.configure_feature(store.load(), "monitoring", {"mode": "colocated"})
    with pytest.raises(ValidationError, match="needs a hub"):
        configure(store, hubs.FEATURE, {"mode": "enabled"})


def test_each_host_of_a_cluster_gets_its_part(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    bundles = render(store, tmp_path)
    seed = compose(bundles, "control-1")
    assert "clickhouse" in seed and "clickhouse-router" in seed
    assert "init.sql" in str(seed["clickhouse"]["volumes"])
    replica = compose(bundles, "ch-1")
    assert "clickhouse" in replica and "init.sql" not in str(replica["clickhouse"]["volumes"])
    assert "clickhouse-keeper" in compose(bundles, "ck-1")
    assert "10.20.0.51" not in str(replica["clickhouse"]["ports"])
    assert "10.20.0.50:9009:9009/tcp" in replica["clickhouse"]["ports"]
    config = (bundles / "ch-1" / "generated/clickhouse/cluster.xml").read_text()
    assert "<shard>01</shard>" in config and "ck-2.keeper.internal" in config
    users = (bundles / "ch-1" / "generated/clickhouse/users.d/telemetry.xml").read_text()
    assert "edge_events_local" in users
    env = env_values(bundles / "control-1" / ".env.prod")
    assert env["CLICKHOUSE_URL"] == "http://clickhouse-router:8123"
    assert seed["clickhouse-migrate"]["environment"]["CLICKHOUSE_NODES"].startswith("1:control-1.clickhouse.internal")
    router = (bundles / "control-1" / "generated/clickhouse/router.conf").read_text()
    assert "10.20.0.50:8123" in router
    assert "9009" in (bundles / "ch-1" / "firewall.sh").read_text()


def test_a_server_that_left_the_cluster_is_not_started_on_the_monitoring_host(store, tmp_path) -> None:  # noqa: F811
    clustered(store, replicas={"ch-1": 1, "ch-2": 1}, seed="ch-1")
    bundles = render(store, tmp_path)
    assert "clickhouse" not in compose(bundles, "control-1")
    assert "--no-deps clickhouse-migrate" in (bundles / "control-1" / "start.sh").read_text()


@pytest.mark.parametrize("config, message", [
    ({"seed": "control-1", "replicas": {"control-1": 1}, "keepers": {"ck-1": 1, "ck-2": 2}}, "Keeper"),
    ({"seed": "control-1", "replicas": {"control-1": 1, "ch-1": 3}, "keepers": {"ck-1": 1, "ck-2": 2, "ck-3": 3}}, "shard"),
    ({"seed": "control-1", "replicas": {"control-1": 1, "edge-eu": 1}, "keepers": {"ck-1": 1, "ck-2": 2, "ck-3": 3}}, "clickhouse node"),
])
def test_an_unsafe_cluster_is_refused(store, config, message) -> None:  # noqa: F811
    hosts(store)
    with pytest.raises(FleetError, match=f"(?i){message}"):
        configure(store, cluster.FEATURE, config)


def test_turning_hub_telemetry_off_drains_the_hubs_first(store, tmp_path) -> None:  # noqa: F811
    hosts(store)
    configure(store, hubs.FEATURE, {"mode": "enabled"})
    with pytest.raises(FleetError, match="draining first"):
        configure(store, hubs.FEATURE, {"mode": "disabled"})
    configure(store, hubs.FEATURE, {"mode": "draining"})
    bundles = render(store, tmp_path)
    assert "telemetry-relay" not in compose(bundles, "edge-eu")
    assert "telemetry-hub" in compose(bundles, "hub-eu")
    configure(store, hubs.FEATURE, {"mode": "disabled"})
    assert hubs.FEATURE not in store.load()["features"]


def networked(store: FleetState) -> None:  # noqa: F811
    """What `network apply` records: a path for every pair that talks, each node with its own address on it."""
    state = store.load()
    numbers = {name: index + 1 for index, name in enumerate(sorted(state["nodes"]))}
    state["features"]["network"] = {"enabled": True}
    links = {pair: {"path": "private", "groups": sorted(want.groups), "addresses": {name: f"10.7.0.{numbers[name]}" for name in pair.split("|")}}
             for pair, want in network.wanted(state).items()}
    state["features"]["network"] = {"enabled": True, "links": links, "nodes": {}, "next_index": 1}
    store._write(state)


def cluster_with_hubs(store: FleetState) -> None:  # noqa: F811
    configure(store, cluster.FEATURE, {"seed": "control-1", "replicas": {"control-1": 1, "ch-1": 1}, "keepers": {"ck-1": 1, "ck-2": 2, "ck-3": 3}})
    configure(store, hubs.FEATURE, {"mode": "enabled"})


def without_private_addresses(store: FleetState) -> None:  # noqa: F811
    state = store.load()
    for entry in state["nodes"].values():
        entry.pop("private_address", None)
    store._write(state)


def test_the_private_network_lists_the_pairs_of_the_cluster_and_of_the_hubs(store) -> None:  # noqa: F811
    hosts(store)
    before = network.wanted(store.load())
    cluster_with_hubs(store)
    wants = network.wanted(store.load())
    assert {(8123, "tcp"), (9000, "tcp"), (9009, "tcp")} <= wants["ch-1|control-1"].accepts["ch-1"]
    assert (9234, "tcp") in wants["ck-1|ck-2"].accepts["ck-2"]
    assert (9181, "tcp") in wants["ch-1|ck-1"].accepts["ck-1"]
    assert (8123, "tcp") in wants["ch-1|hub-eu"].accepts["ch-1"]
    assert (6441, "tcp") in wants["edge-eu|hub-eu"].accepts["hub-eu"]
    assert not any((6441, "tcp") in ports or (9009, "tcp") in ports for want in before.values() for ports in want.accepts.values())


def test_a_networked_cluster_and_hubs_need_no_entered_address(store, tmp_path) -> None:  # noqa: F811
    hosts(store)
    without_private_addresses(store)
    state = store.load()
    state["features"]["network"] = {"enabled": True, "links": {}, "nodes": {}, "next_index": 1}
    store._write(state)
    cluster_with_hubs(store)
    networked(store)
    bundles = render(store, tmp_path)
    numbers = {name: f"10.7.0.{index + 1}" for index, name in enumerate(sorted(store.load()["nodes"]))}
    replica = compose(bundles, "ch-1")["clickhouse"]
    assert f"control-1.clickhouse.internal:{numbers['control-1']}" in replica["extra_hosts"]
    assert f"{numbers['ch-1']}:9009:9009/tcp" in replica["ports"]
    assert f"server {numbers['ch-1']}:8123" in (bundles / "control-1/generated/clickhouse/router.conf").read_text()
    assert f"server {numbers['hub-eu']}:6441" in (bundles / "edge-eu/generated/telemetry/relay.conf").read_text()
    assert f"{numbers['hub-eu']}:6441:6441/tcp" in compose(bundles, "hub-eu")["telemetry-hub"]["ports"]


def test_without_the_network_a_missing_address_still_refuses_the_cluster(store) -> None:  # noqa: F811
    hosts(store)
    without_private_addresses(store)
    with pytest.raises(ValidationError, match="network apply"):
        cluster_with_hubs(store)


class Lifecycle:
    """The lifecycle against recorded commands. `break_at` fails the first command or activation that holds the text."""

    def __init__(self, store: FleetState, work: Path, break_at: str = "") -> None:  # noqa: F811
        self.store, self.break_at, self.log = store, break_at, []
        self.ops = ClickHouseOps(store, work, run=self.run, push=lambda name: None, apply_config=self.activate,
                                 installed=lambda: set(store.load()["nodes"]), say=self.note, sleep=lambda seconds: None)

    def note(self, message: str) -> None:
        self.log.append(message.strip())
        if message.strip().startswith("activating: "):
            self.check(message.strip())

    def check(self, text: str) -> None:
        if self.break_at and self.break_at in text:
            self.break_at = ""
            raise FleetError("broken on purpose")

    def run(self, node: str, command: str) -> str:
        self.log.append(f"{node}: {command}")
        self.check(command)
        return "imok" if "ruok" in command else ""

    def activate(self) -> None:
        return None

    def ran(self, *parts: str) -> bool:
        return any(all(part in line for part in parts) for line in self.log)


def test_a_new_server_that_fails_before_it_is_listed_is_taken_away_again(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    life = Lifecycle(store, tmp_path, break_at="sync")
    with pytest.raises(FleetError, match="previous state is active again"):
        life.ops.add("ch-2")
    assert cluster.replicas(store.load()) == {"ch-1": 1, "control-1": 1}
    assert not cluster.joining(store.load())
    assert life.ran("ch-2:", "com.docker.compose.service=clickhouse")
    assert life.ran("cluster.sh drop-replica ch-2")


def test_a_new_shard_that_may_hold_rows_is_kept_when_a_later_step_fails(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    life = Lifecycle(store, tmp_path, break_at="the hosts read and write ch-2")
    with pytest.raises(FleetError, match="past its point of no return"):
        life.ops.add("ch-2", shard=2)
    assert cluster.replicas(store.load())["ch-2"] == 2
    assert not life.ran("drop-replica")
    assert life.ops.last_change()["status"] == "done"


def test_a_removal_is_finished_once_keeper_is_about_to_forget_the_server(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    life = Lifecycle(store, tmp_path, break_at="drop-replica")
    with pytest.raises(FleetError, match="past its point of no return"):
        life.ops.remove("ch-1")
    assert cluster.replicas(store.load()) == {"control-1": 1}
    assert not cluster.joining(store.load())


def test_a_removal_that_cannot_copy_the_rows_keeps_the_server(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    life = Lifecycle(store, tmp_path, break_at="cluster.sh wait")
    with pytest.raises(FleetError, match="previous state is active again"):
        life.ops.remove("ch-1")
    assert cluster.replicas(store.load()) == {"ch-1": 1, "control-1": 1}
    assert not life.ran("drop-replica")


def keeper_host(store: FleetState) -> None:  # noqa: F811
    clustered(store)
    add(store, member("ck-4", "clickhouse-keeper", 64))


def test_a_keeper_replacement_that_fails_leaves_the_quorum_it_started_with(store, tmp_path) -> None:  # noqa: F811
    keeper_host(store)
    life = Lifecycle(store, tmp_path, break_at="reconfig add")
    with pytest.raises(FleetError, match="previous state is active again"):
        life.ops.replace("ck-1", "ck-4")
    assert cluster.keepers(store.load()) == {"ck-1": 1, "ck-2": 2, "ck-3": 3}
    assert life.ran("reconfig remove", "4")
    # The id is spent, so a second attempt starts on a new volume.
    assert cluster.section(store.load())["next_keeper_id"] == 5


def test_a_dead_keeper_is_disabled_before_anything_is_activated(store, tmp_path) -> None:  # noqa: F811
    keeper_host(store)
    life = Lifecycle(store, tmp_path)
    life.ops.replace("ck-1", "ck-4", failed=True)
    assert cluster.keepers(store.load()) == {"ck-2": 2, "ck-3": 3, "ck-4": 4}
    assert store.load()["nodes"]["ck-1"]["enabled"] is False
    assert not life.ran("ck-1:")
    disabled = life.log.index("ck-1 is marked failed: it is disabled and not contacted")
    assert disabled < next(index for index, line in enumerate(life.log) if line.startswith("activating: "))


def test_a_dead_server_leaves_without_being_contacted(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    life = Lifecycle(store, tmp_path)
    life.ops.remove("ch-1", failed=True)
    assert cluster.replicas(store.load()) == {"control-1": 1}
    assert store.load()["nodes"]["ch-1"]["enabled"] is False
    assert not life.ran("ch-1:")
    assert life.ran("control-1:", "drop-replica ch-1")


def test_a_second_shard_refuses_the_way_back_to_one_server(store, tmp_path) -> None:  # noqa: F811
    clustered(store, replicas={"control-1": 1, "ch-1": 2})
    life = Lifecycle(store, tmp_path)
    with pytest.raises(ValidationError, match="point of no return"):
        life.ops.disable()
    assert not life.log


def test_private_addresses_of_the_second_family_are_published_and_dialled(store, tmp_path) -> None:  # noqa: F811
    hosts(store)
    state = store.load()
    for index, name in enumerate(sorted(state["nodes"])):
        state["nodes"][name]["private_address"] = f"2001:db8:1::{index + 1:x}"
    store._write(state)
    cluster_with_hubs(store)
    bundles = render(store, tmp_path)
    addresses = {name: node["private_address"] for name, node in store.load()["nodes"].items()}
    assert f"[{addresses['ch-1']}]:9009:9009/tcp" in compose(bundles, "ch-1")["clickhouse"]["ports"]
    assert f"server [{addresses['ch-1']}]:8123" in (bundles / "control-1/generated/clickhouse/router.conf").read_text()
    assert f"server [{addresses['hub-eu']}]:6441" in (bundles / "edge-eu/generated/telemetry/relay.conf").read_text()
    assert f"[{addresses['hub-eu']}]:6441:6441/tcp" in compose(bundles, "hub-eu")["telemetry-hub"]["ports"]


def test_a_server_keeper_still_sees_as_active_is_forgotten_a_moment_later(store, tmp_path) -> None:  # noqa: F811
    clustered(store)
    life = Lifecycle(store, tmp_path)
    answers = ["Code: 305. Can't drop replica: ch-1, because it's active."]
    run = life.ops.run

    def refused_once(node: str, command: str) -> str:
        output = run(node, command)
        if "drop-replica" in command and answers:
            raise FleetError(answers.pop())
        return output

    life.ops.run = refused_once
    life.ops.remove("ch-1")
    assert cluster.replicas(store.load()) == {"control-1": 1}
    assert sum("drop-replica ch-1" in line for line in life.log) == 2


@pytest.mark.parametrize("answer, ok", [
    ('{"tables":27,"readonly":"0","queue":"0","incomplete":"0"}', True),
    ('{"tables":27,"readonly":"0","queue":"3","incomplete":"2"}', False),
    ("", False),
])
def test_doctor_reads_the_replication_state_of_a_server(store, answer, ok) -> None:  # noqa: F811
    clustered(store)

    class Transport:
        def run(self, target, command):
            return SimpleNamespace(ok=True, stdout=answer)

    found = clickhouse_checks(Transport(), SimpleNamespace(name="ch-1"), store.load())
    assert [check.ok for check in found] == [ok]


def test_cluster_accounts_get_the_local_tables_and_only_the_writer_reads_whole_system_tables() -> None:
    source = (ROOT / "docker/clickhouse/users.d/telemetry.xml").read_text(encoding="utf-8")
    users = cluster.cluster_users(source)
    reader = users.split("<cdnf_reader>")[-1].split("</cdnf_reader>")[0]
    writer = users.split("<cdnf_zones>")[1].split("</cdnf_zones>")[0]
    assert "GRANT SELECT ON cdnf.rule_matches_hourly_local<" in reader
    assert "system." not in reader and "ON *.*" not in reader
    assert "GRANT SELECT ON system.disks<" in writer and "GRANT SELECT ON system.parts<" in writer
    assert "SELECT ON cdnf." not in writer
    assert "GRANT ALTER DELETE ON cdnf.edge_events_local<" in writer
    # One server keeps the narrow column grants.
    assert "GRANT SELECT(name, free_space, total_space) ON system.disks<" in source
