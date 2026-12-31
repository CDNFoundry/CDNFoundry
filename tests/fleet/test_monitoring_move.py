"""Moving the monitoring host: the plan, every refusal, the order of the steps, an interrupted run, and rollback."""
from __future__ import annotations

import copy
import os
import subprocess
from pathlib import Path

import pytest

from test_fleet import add, source_repo, store  # noqa: F401  (fixtures)
from test_monitoring_cluster import ROOT, compose, configure, fleet, member, render

from cdnfoundry_fleet import monitoring_cluster as cluster, node_lifecycle as node_plans
from cdnfoundry_fleet.cli import parser
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.monitoring_cluster_ops import MonitoringOps
from cdnfoundry_fleet.state import FleetState

DATABASE = {"GRAFANA_POSTGRES_HOST": "10.20.0.10"}


def spare_hosts(store: FleetState) -> None:  # noqa: F811
    """Colocated monitoring on control-1, and two monitoring nodes that could take it."""
    fleet(store)
    for name, last in (("mon-1", 50), ("mon-2", 51)):
        add(store, member(name, "monitoring", last, extra_env=DATABASE))


class Hosts:
    def __init__(self, store: FleetState, work: Path) -> None:  # noqa: F811
        self.store, self.events, self.down, self.fail_apply, self.dns_ok, self.certificate = store, [], set(), 0, True, True
        self.installed: set[str] = {"control-1"}
        self.clock = 0.0
        self.ops = MonitoringOps(store, work, run=self.run, push=lambda n: self.events.append(("push", n)), apply_config=self.apply,
                                 installed=lambda: self.installed, say=lambda _: None, sleep=lambda _: None, now=self.tick,
                                 install=self.install, reachable=lambda: set(store.load()["nodes"]), check_dns=self.dns, held=lambda: False)

    def tick(self) -> float:
        self.clock += 400
        return self.clock

    def install(self, name: str) -> None:
        self.events.append(("install", name))
        self.installed.add(name)

    def dns(self) -> dict[str, tuple[bool, str]]:
        return {f"{n}.ops.example.com": (self.dns_ok, "points elsewhere") for n in ("grafana", "telemetry")}

    def run(self, node: str, command: str) -> str:
        if node in self.down or ("s_client" in command and not self.certificate):
            raise FleetError("unreachable")
        self.events.append(("run", node, command))
        return ""

    def apply(self) -> None:
        self.events.append(("apply", cluster.monitoring_host(self.store.load())))
        if self.fail_apply:
            self.fail_apply -= 1
            raise FleetError("a host failed")

    def stopped(self, node: str) -> str:
        return " ".join(e[2] for e in self.events if e[0] == "run" and e[1] == node and "docker rm" in e[2])

    def order(self) -> list[str]:
        kinds = []
        for event in self.events:
            if event[0] != "run":
                kind = event[0]
            elif "docker rm" in event[2]:
                kind = f"stop {event[1]}"
            elif "start.sh" in event[2]:
                kind = f"start {event[1]}"
            else:
                kind = f"check {event[1]}"
            if not kinds or kinds[-1] != kind:
                kinds.append(kind)
        return kinds


def monitoring(store: FleetState) -> dict:  # noqa: F811
    return store.load()["features"]["monitoring"]


def test_the_plan_says_which_history_stays_behind(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    text = "\n".join(Hosts(store, tmp_path).ops.plan_move("mon-1").describe())
    for wanted in ("history is NOT copied", "Prometheus", "Grafana's own database", "Loki", "ClickHouse", "volumes on control-1",
                   "telemetry.ops.example.com", "install and start"):
        assert wanted in text
    assert monitoring(store)["mode"] == "colocated", "a plan changes nothing"


def test_the_new_host_serves_and_is_checked_before_the_old_one_stops(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    result = hosts.ops.move("mon-1")
    assert result == {"moved_to": "mon-1", "from": "control-1", "history_copied": False, "history_kept_on": "control-1"}
    assert hosts.order() == ["install", "check mon-1", "apply", "check mon-1", "stop control-1"]
    assert monitoring(store) == {"mode": "dedicated", "host": "mon-1"}
    assert store.load()["features"]["logs"]["host"] == "mon-1"
    stop = hosts.stopped("control-1")
    assert "loki" in stop and "clickhouse" in stop and "docker rm $ids" in stop
    assert "volume" not in stop and " -v" not in stop, "no data is deleted"


def test_the_host_commands_reach_the_shell_as_written(store, tmp_path) -> None:  # noqa: F811
    """The check and stop commands run on a real shell, with stand-ins for Compose, Docker and openssl."""
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.ops.move("mon-1")
    tools = tmp_path / "bin"
    tools.mkdir()
    log = tmp_path / "calls"
    for name, body in {
        "docker": 'case "$1 $2" in "compose --env-file") shift 5; printf "%s\\n" "$@" >>"$LOG";; "ps -aq") echo c1;; *) echo "$@" >>"$LOG";; esac',
        "openssl": 'echo "-----BEGIN CERTIFICATE-----"',
    }.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "LOG": str(log), "CLICKHOUSE_PASSWORD": "secret"}
    commands = {e[2] for e in hosts.events if e[0] == "run" and "start.sh" not in e[2]}
    for command in commands:
        subprocess.run(["sh", "-c", command], env=env, check=True, cwd=tmp_path)
    calls = log.read_text().splitlines()
    assert 'wget -qO- --header "X-ClickHouse-User: cdnf" --header "X-ClickHouse-Key: $CLICKHOUSE_PASSWORD" "http://127.0.0.1:8123/?query=SELECT%201"' in calls
    assert "/tools/busybox" in calls and "stop -t 60 c1" in calls and "rm c1" in calls
    assert not [c for c in calls if c.startswith("volume") or " -v" in c]


def test_a_move_between_monitoring_nodes_leaves_the_old_one_idle_and_removable(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.ops.move("mon-1")
    hosts.ops.move("mon-2")
    assert monitoring(store) == {"mode": "dedicated", "host": "mon-2", "retired": ["mon-1"]}
    services = compose(render(store, tmp_path), "mon-1")
    assert not {"clickhouse", "prometheus", "loki", "grafana", "telemetry-gateway"} & set(services) and "node-exporter" in services
    assert node_plans.plan_remove(store.load(), "mon-1").refusal is None
    store.remove_node(store.load(), "mon-1")
    assert "retired" not in monitoring(store)


def test_moving_back_to_the_control_node_renders_with_the_old_node_still_in_the_plan(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    store.remove_node(store.load(), "mon-2")
    hosts.ops.move("mon-1")
    hosts.ops.move("control-1")
    assert monitoring(store) == {"mode": "colocated", "host": None, "retired": ["mon-1"]}
    bundles = render(store, tmp_path)
    assert "clickhouse" in compose(bundles, "control-1") and "clickhouse" not in compose(bundles, "mon-1")


def test_the_names_must_point_at_the_new_host_before_anything_else_changes(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.dns_ok = False
    hosts.installed.add("obs-1")
    result = hosts.ops.move("mon-1")
    assert "point grafana.ops.example.com and telemetry.ops.example.com at 192.0.2.50" in result["waiting"]
    assert not [e for e in hosts.events if e[0] == "apply"] and not hosts.stopped("control-1")
    assert "monitoring move --member mon-1" in hosts.ops.plan("add", "alertmanager", "obs-1").refusal
    assert "monitoring move --member mon-1" in hosts.ops.plan_move("mon-2").refusal
    hosts.dns_ok = True
    assert hosts.ops.move("mon-1")["moved_to"] == "mon-1"
    assert hosts.ops.last_change()["status"] == "done" and "control-1" in {e[1] for e in hosts.events if e[0] == "run"}


def test_a_missing_certificate_waits_and_dns_ready_skips_only_the_public_lookup(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.dns_ok, hosts.certificate = False, False
    assert "certificate for telemetry.ops.example.com" in hosts.ops.move("mon-1", dns_ready=True)["waiting"]
    assert not hosts.stopped("control-1")
    hosts.certificate = True
    assert hosts.ops.move("mon-1", dns_ready=True)["moved_to"] == "mon-1"


def test_a_failed_switch_returns_to_the_old_host_and_checks_it_before_the_new_one_stops(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    before = copy.deepcopy(store.load()["features"])
    hosts = Hosts(store, tmp_path)
    hosts.fail_apply = 1
    with pytest.raises(FleetError, match="control-1 is the monitoring host again"):
        hosts.ops.move("mon-1")
    after = store.load()["features"]
    assert after["logs"] == before["logs"] and after["monitoring"]["mode"] == "colocated"
    order = hosts.order()
    assert order.index("start control-1") < order.index("stop mon-1")
    assert not hosts.stopped("control-1")
    render(store, tmp_path)  # the monitoring node the move made a host stays renderable
    assert hosts.ops.last_change()["status"] == "rolled-back"


def test_an_interrupted_move_continues_when_run_again(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    real = hosts.ops.apply_config

    def killed() -> None:
        raise KeyboardInterrupt

    hosts.ops.apply_config = killed
    with pytest.raises(KeyboardInterrupt):
        hosts.ops.move("mon-1")
    assert hosts.ops.last_change()["status"] == "running" and not hosts.stopped("control-1")
    store.update_node(store.load(), "mon-2", {"region": "ap"})  # an unrelated edit in between is kept
    hosts.ops.apply_config = real
    assert hosts.ops.move("mon-1")["from"] == "control-1"
    assert store.load()["nodes"]["mon-2"]["region"] == "ap" and "clickhouse" in hosts.stopped("control-1")


def test_an_interrupted_move_can_be_rolled_back(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.dns_ok = False
    hosts.ops.move("mon-1")
    assert hosts.ops.rollback() == {"rolled_back": "move", "node": "mon-1", "monitoring_host": "control-1"}
    assert monitoring(store)["mode"] == "colocated" and "clickhouse" in hosts.stopped("mon-1")


def test_a_rollback_that_cannot_finish_holds_further_changes(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.fail_apply = 2
    with pytest.raises(FleetError, match="rollback did not finish"):
        hosts.ops.move("mon-1")
    assert not hosts.stopped("mon-1"), "nothing is stopped while the old host may not be served yet"
    assert hosts.ops.plan("add", "alertmanager", "mon-2").refusal
    assert hosts.ops.rollback()["monitoring_host"] == "control-1"


def test_a_dead_monitoring_host_is_left_alone(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.ops.move("mon-1")
    hosts.events.clear()
    hosts.down = {"mon-1"}
    assert hosts.ops.move("mon-2", failed=True)["moved_to"] == "mon-2"
    assert store.load()["nodes"]["mon-1"]["enabled"] is False
    assert not [e for e in hosts.events if e[0] == "run" and e[1] == "mon-1"]


def test_a_failure_with_a_dead_host_is_not_rolled_back_to_it(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    hosts.ops.move("mon-1")
    hosts.fail_apply = 1
    with pytest.raises(FleetError, match="run the same command again"):
        hosts.ops.move("mon-2", failed=True)
    assert monitoring(store)["host"] == "mon-2"
    assert hosts.ops.move("mon-2", failed=True)["moved_to"] == "mon-2"


def test_a_stale_log_host_is_repointed_without_moving_anything(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    store.configure_feature(store.load(), "logs", {"mode": "centralized", "host": "mon-2"})
    hosts = Hosts(store, tmp_path)
    assert "monitoring move" in node_plans.plan_remove(store.load(), "mon-2").refusal
    assert hosts.ops.move("control-1") == {"moved_to": "control-1", "from": "control-1", "stacks": "unchanged"}
    assert store.load()["features"]["logs"]["host"] == "control-1" and hosts.order() == ["apply"]


@pytest.mark.parametrize("target,prepare,message", [
    ("nobody", None, "not in the plan"),
    ("edge-eu", None, "not on the edge node"),
    ("control-1", None, "already the monitoring host"),
    ("obs-1", None, "not on the observability node"),
    ("mon-1", "off", "Monitoring is off"),
    ("mon-1", "disabled", "is disabled"),
    ("mon-1", "database", "could not be rendered"),
])
def test_refused_moves(store, tmp_path, target, prepare, message) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    if prepare == "off":
        store.configure_feature(store.load(), "monitoring", {"mode": "disabled"})
    elif prepare == "disabled":
        store.update_node(store.load(), "mon-1", {"enabled": False})
    elif prepare == "database":
        def fails(_state) -> None:
            raise FleetError("Dedicated monitoring requires an externally reachable control PostgreSQL endpoint")
        hosts.ops.check_render = fails
    assert message in hosts.ops.plan_move(target).refusal
    with pytest.raises(ValidationError):
        hosts.ops.move(target)
    assert not hosts.events


def test_other_refusals(store, tmp_path) -> None:  # noqa: F811
    spare_hosts(store)
    hosts = Hosts(store, tmp_path)
    assert "No SSH login" in cluster.plan_move(store.load(), "mon-1", installed=set(), reachable={"control-1"}).refusal
    assert "No SSH login is saved for control-1" in cluster.plan_move(store.load(), "mon-1", installed=set(), reachable={"mon-1"}).refusal
    hosts.ops.held = lambda: True
    assert "rollout in waves is held" in hosts.ops.plan_move("mon-1").refusal
    hosts.ops.held = lambda: False
    assert "dead control node" in hosts.ops.plan_move("mon-1", failed=True).refusal
    state = store.load()
    state["features"]["clickhouse_cluster"] = {"replicas": {"control-1": 1}}
    assert "clickhouse replace" in cluster.plan_move(state, "mon-1", installed=set(), reachable=set(state["nodes"])).refusal
    state["features"]["clickhouse_cluster"] = {"replicas": {"ch-1": 1}}
    text = "\n".join(cluster.plan_move(state, "mon-1", installed=set(), reachable=set(state["nodes"])).describe())
    assert "it is not moved" in text and "ClickHouse (request" not in text
    add(store, member("obs-9", "observability", 60))
    configure(store, alertmanager=["obs-9"])
    assert "monitoring member" not in (hosts.ops.plan_move("mon-1").refusal or "")


def test_the_real_renderer_refuses_a_dedicated_host_that_cannot_reach_the_control_database(store, tmp_path) -> None:  # noqa: F811
    from cdnfoundry_fleet.render import Renderer

    spare_hosts(store)
    Renderer(ROOT, store, tmp_path / "dry", dry_run=True).render(cluster.moved(store.load(), "mon-1"))
    add(store, member("mon-3", "monitoring", 52))
    with pytest.raises(FleetError, match="externally reachable control PostgreSQL"):
        Renderer(ROOT, store, tmp_path / "dry", dry_run=True).render(cluster.moved(store.load(), "mon-3"))


def test_the_command_line_takes_a_move() -> None:
    args = parser().parse_args(["monitoring", "move", "--member", "mon-1", "--failed", "--dns-ready"])
    assert args.failed and args.dns_ready
    assert parser().parse_args(["monitoring", "plan", "--change", "move", "--member", "mon-1"]).change == "move"


def test_the_engine_wires_the_plan_to_a_real_render(store, tmp_path) -> None:  # noqa: F811
    from cdnfoundry_fleet.engine import FleetEngine

    spare_hosts(store)
    add(store, member("mon-3", "monitoring", 52))
    engine = FleetEngine(store.state_dir, ROOT, tmp_path / "bundles", transport=object(), say=lambda _: None)
    ops = engine.monitoring_ops()
    ops.reachable = lambda: set(store.load()["nodes"])
    refusal = ops.plan_move("mon-3").refusal
    assert "externally reachable control PostgreSQL" in refusal, refusal
    store.remove_node(store.load(), "mon-3")
    assert ops.plan_move("mon-1").refusal is None, ops.plan_move("mon-1").refusal
