"""Monitoring members: what each bundle holds, the split of targets and rules, every plan and refusal, and rollback."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import monitoring_cluster as cluster, node_lifecycle as node_plans, topology
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.monitoring_cluster_ops import MonitoringOps
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]


def member(name: str, role: str, last: int, region: str = "global", **extra) -> dict:
    return {**node(name, role, f"192.0.2.{last}"), "region": region, "location": region, "private_address": f"10.20.0.{last}", **extra}


def fleet(store: FleetState) -> None:  # noqa: F811
    add(store, member("control-1", "control", 10))
    add(store, member("obs-1", "observability", 20))
    add(store, member("obs-2", "observability", 21))
    add(store, member("hub-eu", "hub", 30, "eu"))
    add(store, member("obs-eu", "observability", 31, "eu"))
    add(store, member("edge-eu", "edge", 40, "eu"))
    add(store, member("edge-ap", "edge", 41, "ap"))
    add(store, member("dns-ap", "dns", 42, "ap"))
    store.configure_feature(store.load(), "monitoring", {"mode": "colocated"})
    store.configure_feature(store.load(), "logs", {"mode": "centralized", "host": "control-1"})


def configure(store: FleetState, **config) -> None:  # noqa: F811
    store.configure_feature(store.load(), cluster.FEATURE, config)


def full(store: FleetState) -> None:  # noqa: F811
    fleet(store)
    configure(store, central=["obs-1"], alertmanager=["obs-1", "obs-2"], loki=["obs-2"], regions={"eu": ["hub-eu", "obs-eu"]})


def render(store: FleetState, tmp_path: Path, name: str = "bundles") -> Path:  # noqa: F811
    output = tmp_path / name
    Renderer(ROOT, store, output).render(store.load())
    return output


def compose(bundles: Path, name: str) -> dict:
    return yaml.safe_load((bundles / name / "compose.yml").read_text(encoding="utf-8"))["services"]


def read(bundles: Path, name: str, path: str):
    return yaml.safe_load((bundles / name / path).read_text(encoding="utf-8"))


def names(groups: list) -> set[str]:
    return {g["labels"].get("node") or g["labels"].get("pop") for g in groups}


def test_a_fleet_without_members_renders_as_before(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    before = render(store, tmp_path, "before")
    configure(store)
    assert cluster.FEATURE not in store.load()["features"], "an empty section is not stored"
    after = render(store, tmp_path, "after")
    for bundle in ("control-1", "edge-eu", "hub-eu"):
        files = {p.relative_to(before / bundle) for p in (before / bundle).rglob("*") if p.is_file()}
        assert files == {p.relative_to(after / bundle) for p in (after / bundle).rglob("*") if p.is_file()}
        for file in files:
            if not str(file).startswith("pki"):
                assert (before / bundle / file).read_bytes() == (after / bundle / file).read_bytes(), file
    control = compose(after, "control-1")
    assert "--storage.tsdb.retention.time=30d" in control["prometheus"]["command"]
    assert not (after / "control-1/generated/monitoring").exists()
    assert "monitoring-member" not in (after / "hub-eu/start.sh").read_text()


def test_a_regional_pair_scrapes_its_region_and_the_centre_everything_else(store, tmp_path) -> None:  # noqa: F811
    full(store)
    bundles = render(store, tmp_path)
    for name in ("hub-eu", "obs-eu"):
        services = compose(bundles, name)
        assert {"prometheus", "blackbox", "node-exporter"} <= set(services)
        assert "--storage.tsdb.retention.time=15d" in services["prometheus"]["command"]
        assert "--storage.tsdb.retention.size=50GB" in services["prometheus"]["command"]
        assert services["prometheus"]["mem_limit"] == "4096m"
        assert f"10.20.0.{30 if name == 'hub-eu' else 31}:9090:9090/tcp" in services["prometheus"]["ports"]
        assert "monitoring-member" in (bundles / name / "start.sh").read_text()
        targets = read(bundles, name, "generated/prometheus-node-targets.yml")
        assert names(targets) == {"hub-eu", "edge-eu"}, "obs-eu is infrastructure the centre watches"
        assert names(read(bundles, name, "generated/prometheus-probe-targets.yml")) == {"edge-eu"}
        config = read(bundles, name, "generated/monitoring/prometheus.yml")
        assert config["rule_files"] == ["/etc/prometheus/rules/rules.yml"]
        assert len(config["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"]) == 3
    central = read(bundles, "control-1", "generated/prometheus-node-targets.yml")
    assert names(central) == {"control-1", "obs-1", "obs-2", "obs-eu", "edge-ap", "dns-ap"}
    assert names(read(bundles, "control-1", "generated/prometheus-probe-targets.yml")) == {"edge-ap", "dns-ap"}


def test_the_two_members_of_a_pair_label_every_target_alike(store, tmp_path) -> None:  # noqa: F811
    """Different labels would make one alert two notifications."""
    full(store)
    bundles = render(store, tmp_path)
    for file in ("node", "control", "edge", "vector", "probe", "log", "dns"):
        path = f"generated/prometheus-{file}-targets.yml"
        for left, right in (("control-1", "obs-1"), ("hub-eu", "obs-eu")):
            labels = [sorted(yaml.safe_dump({k: v for k, v in g["labels"].items() if not k.startswith("__")}) for g in read(bundles, n, path)) for n in (left, right)]
            assert labels[0] == labels[1], (file, left, right)
    statics = []
    for name in ("control-1", "obs-1"):
        config = read(bundles, name, "generated/monitoring/prometheus.yml")
        statics.append({job["job_name"]: sorted((e.get("labels") or {}).get("instance", "") for e in job["static_configs"])
                        for job in config["scrape_configs"] if "static_configs" in job and not job["job_name"].startswith("federate")})
    assert statics[0] == statics[1]


def test_the_centre_federates_every_region_member_and_no_raw_regional_series(store, tmp_path) -> None:  # noqa: F811
    full(store)
    bundles = render(store, tmp_path)
    for name in ("control-1", "obs-1"):
        config = read(bundles, name, "generated/monitoring/prometheus.yml")
        job = next(j for j in config["scrape_configs"] if j["job_name"] == "federate-eu")
        assert job["params"]["match[]"] == ['{__name__=~"fed:.*"}'] and job["honor_labels"] is True and job["sample_limit"]
        assert [s["labels"] for s in job["static_configs"]] == [{"federated": "eu", "replica": "hub-eu"}, {"federated": "eu", "replica": "obs-eu"}]
        rules = sorted(p.name for p in (bundles / name / "generated/monitoring/rules").iterdir())
        assert "federation-rules.yml" in rules and "cluster-alerts.yml" in rules
    assert "--storage.tsdb.retention.time=30d" in compose(bundles, "obs-1")["prometheus"]["command"]


def test_an_alertmanager_cluster_of_three_and_its_fallback(store, tmp_path) -> None:  # noqa: F811
    full(store)
    store.write_secret(cluster.FALLBACK_SECRET, "https://alerts.example.com/hook")
    bundles = render(store, tmp_path)
    for name, address in (("control-1", "10.20.0.10"), ("obs-1", "10.20.0.20"), ("obs-2", "10.20.0.21")):
        services = compose(bundles, name)
        ports = services["alertmanager"]["ports"]
        assert f"{address}:9094:9094/tcp" in ports and f"{address}:9094:9094/udp" in ports
        start = (bundles / name / "generated/monitoring/alertmanager-start.sh").read_text()
        assert f"--cluster.advertise-address={address}:9094" in start and start.count("--cluster.peer=") == 2
        config = read(bundles, name, "generated/monitoring/alertmanager.yml")
        assert config["route"]["routes"][0] == {"receiver": "independent", "continue": True, "matchers": ["alertname != Watchdog"]}
        assert (bundles / name / "secrets/alert-fallback-url").read_text() == "https://alerts.example.com/hook"
        assert "./secrets/alert-fallback-url:/run/secrets/alert-fallback-url:ro" in compose(bundles, name)["alertmanager"]["volumes"]
        assert "chown 0:82 secrets/alert-fallback-url" in (bundles / name / "validate.sh").read_text() + (bundles / name / "start.sh").read_text()
    assert compose(bundles, "control-1")["alertmanager"]["environment"]["ALERT_RECEIVER_URL"] == "http://web:8080/internal/alertmanager"
    assert compose(bundles, "obs-1")["alertmanager"]["environment"]["ALERT_RECEIVER_URL"] == "https://control.ops.example.com/internal/alertmanager"
    firewall = (bundles / "obs-1/firewall.sh").read_text()
    assert '-p udp -m conntrack --ctorigdstport "9094" --ctdir ORIGINAL -s "10.20.0.21" -j RETURN' in firewall
    assert '-p tcp -m conntrack --ctorigdstport "9093" --ctdir ORIGINAL -j DROP' in firewall
    assert '--ctorigdstport "9094" --ctdir ORIGINAL -s "192.0.2.40"' not in firewall, "no edge reaches the gossip port"


def test_loki_copies_receive_every_line_from_every_collector(store, tmp_path) -> None:  # noqa: F811
    full(store)
    bundles = render(store, tmp_path)
    services = compose(bundles, "obs-2")
    assert {"loki", "loki-gateway"} <= set(services)
    assert services["loki-gateway"]["ports"] == ["${HOST_BIND_IPV4}:8444:8444/tcp"]
    remote = read(bundles, "edge-ap", "generated/monitoring/loki-copies.yaml")["sinks"]["loki_obs_2"]
    assert remote["endpoint"] == "https://obs-2.ops.example.com:8444" and remote["tls"]["ca_file"] and remote["inputs"] == ["redact"]
    local = read(bundles, "obs-2", "generated/monitoring/loki-copies.yaml")["sinks"]["loki_obs_2"]
    assert local["endpoint"] == "http://loki:3100"
    assert "max_size: ${LOG_BUFFER_BYTES}\n" in (bundles / "edge-ap/generated/monitoring/loki-copies.yaml").read_text()
    assert "/etc/vector/loki-copies.yaml" in compose(bundles, "edge-ap")["log-collector"]["command"]
    assert "8444/tcp" in (bundles / "obs-2/firewall.sh").read_text()
    datasources = read(bundles, "control-1", "generated/monitoring/grafana-datasources.yml")["datasources"]
    assert any(source["uid"] == "loki-obs-2" for source in datasources)


@pytest.mark.parametrize("config, message", [
    ({"alertmanager": ["obs-1", "obs-2", "obs-eu"]}, "At most 2 extra alertmanager"),
    ({"central": ["edge-ap"]}, "runs on an observability node"),
    ({"regions": {"eu": ["obs-1"]}}, "is in the region global"),
    ({"regions": {"ap": ["edge-ap"]}}, "runs on a hub or an observability node"),
    ({"alertmanager": ["control-1"]}, "runs on an observability node"),
    ({"regional_retention_days": 0}, "regional_retention_days must be"),
    ({"surprise": 1}, "Unknown monitoring cluster setting"),
])
def test_refused_member_lists(store, config, message) -> None:  # noqa: F811
    fleet(store)
    with pytest.raises(ValidationError, match=message):
        configure(store, **config)


def test_a_member_needs_a_private_address_and_cannot_be_removed_from_the_plan(store) -> None:  # noqa: F811
    fleet(store)
    add(store, node("obs-3", "observability", "192.0.2.23"))
    with pytest.raises(ValidationError, match="has no private address"):
        configure(store, alertmanager=["obs-3"])
    configure(store, alertmanager=["obs-1"])
    with pytest.raises(ValidationError, match="monitoring remove"):
        store.remove_node(store.load(), "obs-1")
    with pytest.raises(ValidationError):
        store.update_node(store.load(), "obs-1", {"private_address": "10.20.0.10"})


def test_a_monitoring_host_the_stack_moved_away_from_runs_no_stack(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    add(store, member("mon-1", "monitoring", 50))
    store.configure_feature(store.load(), "monitoring", {"mode": "colocated", "retire": "mon-1"})
    services = compose(render(store, tmp_path), "mon-1")
    assert "node-exporter" in services and not {"prometheus", "clickhouse", "grafana", "loki", "telemetry-gateway"} & set(services)
    store.configure_feature(store.load(), "monitoring", {"mode": "colocated"})
    assert store.load()["features"]["monitoring"]["retired"] == ["mon-1"], "a later setting keeps it"
    store.remove_node(store.load(), "mon-1")
    assert "retired" not in store.load()["features"]["monitoring"]


# -- the lifecycle -----------------------------------------------------------------------------------------

class Fleet:
    """Records what the lifecycle does on hosts; `down` names nodes that do not answer."""

    def __init__(self, store: FleetState, work: Path) -> None:  # noqa: F811
        self.store, self.events, self.down, self.fail_apply = store, [], set(), 0
        self.ops = MonitoringOps(store, work, run=self.run, push=lambda n: self.events.append(("push", n)), apply_config=self.apply,
                                 installed=lambda: set(store.load()["nodes"]), say=lambda _: None, sleep=lambda _: None, now=self.tick)
        self.clock = 0.0

    def tick(self) -> float:
        self.clock += 400
        return self.clock

    def run(self, node: str, command: str) -> str:
        if node in self.down:
            raise FleetError("unreachable")
        self.events.append(("run", node, command))
        return ""

    def apply(self) -> None:
        self.events.append(("apply", cluster.alertmanagers(self.store.load())))
        if self.fail_apply:
            self.fail_apply -= 1
            raise FleetError("a host failed")

    def stopped(self, node: str) -> str:
        return " ".join(e[2] for e in self.events if e[0] == "run" and e[1] == node and "docker rm" in e[2])


def test_a_member_serves_before_anything_points_at_it(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    hosts = Fleet(store, tmp_path)
    assert hosts.ops.add("alertmanager", "obs-1") == {"added": "obs-1", "service": "alertmanager"}
    order = [e[0] if e[0] != "run" else ("start" if "start.sh" in e[2] else "ready" if "/-/ready" in e[2] else "run") for e in hosts.events]
    assert order == ["push", "start", "ready", "apply"]
    hosts.ops.add("alertmanager", "obs-2")
    assert cluster.alertmanagers(store.load()) == ["control-1", "obs-1", "obs-2"]


def test_removing_a_member_keeps_a_working_pair_and_quorum(store, tmp_path) -> None:  # noqa: F811
    full(store)
    hosts = Fleet(store, tmp_path)
    hosts.down = {"obs-eu"}
    with pytest.raises(ValidationError, match="Only 0 other prometheus"):
        hosts.ops.remove("prometheus", "hub-eu")
    hosts.down = {"obs-1", "control-1"}
    with pytest.raises(ValidationError, match="Only 0 other alertmanager|Only 1 other alertmanager"):
        hosts.ops.remove("alertmanager", "obs-2")
    hosts.down = set()
    hosts.ops.remove("alertmanager", "obs-2")
    assert "label=com.docker.compose.service=alertmanager" in hosts.stopped("obs-2")
    with pytest.raises(ValidationError, match="leaves one Alertmanager"):
        hosts.ops.remove("alertmanager", "obs-1")
    hosts.ops.remove("prometheus", "hub-eu")
    with pytest.raises(ValidationError, match="last Prometheus of the region eu"):
        hosts.ops.remove("prometheus", "obs-eu")
    hosts.ops.disable("prometheus", region="eu")
    assert cluster.regions(store.load()) == {}
    hosts.ops.disable("alertmanager")
    assert cluster.alertmanagers(store.load()) == ["control-1"]


def test_a_replacement_starts_the_new_member_first_and_a_failure_restores_the_inventory(store, tmp_path) -> None:  # noqa: F811
    full(store)
    add(store, member("obs-3", "observability", 22))
    hosts = Fleet(store, tmp_path)
    hosts.fail_apply = 1
    with pytest.raises(FleetError, match="previous state is active again"):
        hosts.ops.replace("alertmanager", "obs-2", "obs-3")
    assert cluster.members(store.load(), "alertmanager") == ["obs-1", "obs-2"]
    assert "service=alertmanager" in hosts.stopped("obs-3") and not hosts.stopped("obs-2")
    hosts.events.clear()
    hosts.ops.replace("alertmanager", "obs-2", "obs-3")
    assert cluster.members(store.load(), "alertmanager") == ["obs-1", "obs-3"]
    assert [e[0] for e in hosts.events].index("push") < [e[0] for e in hosts.events].index("apply")
    # obs-2 still holds a Loki copy, so only its Alertmanager stops.
    assert "service=alertmanager" in hosts.stopped("obs-2") and "service=loki" not in hosts.stopped("obs-2")


def test_an_unfinished_change_holds_the_next_one(store, tmp_path) -> None:  # noqa: F811
    full(store)
    hosts = Fleet(store, tmp_path)
    hosts.fail_apply = 2
    with pytest.raises(FleetError, match="rollback did not finish"):
        hosts.ops.remove("alertmanager", "obs-2")
    assert "monitoring rollback" in hosts.ops.plan("remove", "loki", "obs-2").refusal
    assert hosts.ops.rollback()["rolled_back"] == "remove"
    assert cluster.members(store.load(), "alertmanager") == ["obs-1", "obs-2"]


def test_a_member_cannot_leave_the_fleet_through_node_commands(store) -> None:  # noqa: F811
    full(store)
    for name in ("obs-1", "hub-eu"):
        assert "monitoring member" in node_plans.plan_remove(store.load(), name).refusal


# -- the rules of both layouts -----------------------------------------------------------------------------

def test_every_alert_is_evaluated_in_one_place_in_both_layouts() -> None:
    source = ROOT / "docker/prometheus"
    documents = cluster.rule_documents(source)
    originals = {}
    for name in (*cluster.CENTRAL_RULE_FILES, "cluster-alerts.yml"):
        for group in yaml.safe_load((source / name).read_text())["groups"]:
            originals.update({r["alert"]: r["expr"] for r in group["rules"] if "alert" in r})
    central = {r["alert"]: r["expr"] for key, d in documents.items() if key.startswith("central/") for g in d["groups"] for r in g["rules"] if "alert" in r}
    regional = {r["alert"]: r["expr"] for g in documents["regional/rules.yml"]["groups"] for r in g["rules"] if "alert" in r}
    assert set(central) == set(originals), "the centre keeps every alert, for the hosts it scrapes"
    assert set(regional) == cluster.HOST_ALERTS
    for name, expr in originals.items():
        if name in cluster.HOST_ALERTS:
            assert regional[name] == expr
            assert 'federated=""' in central[name], f"{name} would be evaluated twice"
        else:
            assert central[name] == expr
    assert "Watchdog" not in regional


def test_what_the_centre_reads_is_either_scraped_there_or_federated() -> None:
    """Dashboards, global alerts and panel queries must find every metric of a regional host under its usual name."""
    host_prefixes = re.compile(r"\b(?:node_[a-z_A-Z]+|cdnf_[a-z_A-Z]+|vector_[a-z_]+|dnsdist_[a-z0-9_]+|lightningstream_[a-z_]+|probe_[a-z_]+|cdnfoundry_operational_log_events)\b")
    texts = [p.read_text() for p in (ROOT / "docker/grafana/dashboards").rglob("*.json")] + [p.read_text() for p in (ROOT / "docker/grafana/library-panels").glob("*.json")]
    texts += [(ROOT / "docker/prometheus" / name).read_text() for name in cluster.CENTRAL_RULE_FILES]
    texts += [(ROOT / "core/app/Support" / name).read_text() for name in ("TelemetryMetrics.php", "SystemHealth.php", "Reports/OperationsReport.php")]
    used = set()
    for text in texts:
        for expression in re.findall(r'"(?:expr|query|definition)": "((?:[^"\\]|\\.)*)"', text) or [text]:
            used.update(host_prefixes.findall(expression))
    # Not from a regional host: recording rule names, the control plane's gauges, and label names or words of the prose.
    ignored = {"node_log", "vector_"}
    missing = sorted(name for name in used - set(cluster.FEDERATED) - ignored if not name.startswith(("cdnf_edge_latency",)))
    assert missing == [], missing


def test_no_federation_rule_lets_an_unlisted_label_leave_the_region() -> None:
    rules = cluster.federation_groups()[0]["rules"]
    for rule in rules:
        if rule["record"] == "fed:ALERTS":
            continue
        by = set(re.match(r"sum by \(([^)]*)\)", rule["expr"]).group(1).split(", "))
        assert not by & {"domain", "domain_id", "hostname", "client", "cpu", "device"}, rule


def test_the_review_names_a_pair_or_cluster_without_a_spare(store) -> None:  # noqa: F811
    fleet(store)
    assert "monitoring-pair" not in {f["rule"] for f in topology.review(store.load())["findings"]}
    configure(store, regions={"eu": ["hub-eu"]}, alertmanager=["obs-1"])
    found = [f["message"] for f in topology.review(store.load())["findings"] if f["rule"] == "monitoring-pair"]
    assert any("region eu has 1 member" in m for m in found) and any("Alertmanager cluster has 2 member" in m for m in found)
