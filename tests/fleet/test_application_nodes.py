"""Application nodes: what each bundle holds, every plan and refusal, the order of the steps, and rollback."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)
from test_node_lifecycle import make

from cdnfoundry_fleet import application, node_lifecycle as plans
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.render import Renderer
from cdnfoundry_fleet.state import FleetState

ROOT = Path(__file__).resolve().parents[2]
CONTROL = "10.20.0.1"


def control(address: str | None = CONTROL) -> dict:
    return {**node("control-1", "control", "192.0.2.10"), **({"private_address": address} if address else {})}


def app(name: str, last: int, **extra) -> dict:
    return {**node(name, "application", f"192.0.2.{40 + last}"), "private_address": f"10.20.0.{10 + last}", **extra}


def cluster(store: FleetState, value: bool = True) -> None:  # noqa: F811
    state = store.load()
    state["features"]["application"] = {"cluster": value}
    store._write(state)


def render(store: FleetState, tmp_path: Path) -> Path:  # noqa: F811
    output = tmp_path / "bundles"
    Renderer(ROOT, store, output).render(store.load())
    return output


def compose(bundles: Path, name: str) -> dict:
    return yaml.safe_load((bundles / name / "compose.yml").read_text(encoding="utf-8"))["services"]


def test_a_fleet_without_application_nodes_renders_no_listener_and_keeps_one_scheduler(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    bundles = render(store, tmp_path)
    assert "application-listeners" not in compose(bundles, "control-1")
    env = env_values(bundles / "control-1/.env.prod")
    assert env["APPLICATION_NODE_NAME"] == "" and env["APPLICATION_NODE_KIND"] == "control"
    upstreams = (bundles / "control-1/generated/allowlists/application-upstreams.caddy").read_text()
    assert all(line.startswith("#") for line in upstreams.splitlines())
    assert "Listeners admitted" not in (bundles / "control-1/firewall.sh").read_text()


def test_an_application_node_runs_the_release_against_the_control_node(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    assert store.load()["nodes"]["app-1"]["draining"] is True, "a new node gets no request yet"
    bundles = render(store, tmp_path)
    services = compose(bundles, "app-1")
    assert set(services) == {"core", "web", "horizon", "scheduler", "mmdb-updater", "node-exporter"}
    for name in ("core", "horizon", "scheduler"):
        assert {f"control-db={CONTROL}", f"redis={CONTROL}", f"cache={CONTROL}", f"pdns-primary={CONTROL}"} <= set(services[name]["extra_hosts"])
        assert set(services[name]["depends_on"]) == {"mmdb-updater"}
        assert services[name]["environment"]["TRUSTED_PROXIES"].endswith(CONTROL)
    env, controlled = env_values(bundles / "app-1/.env.prod"), env_values(bundles / "control-1/.env.prod")
    assert env["APPLICATION_NODE_NAME"] == "app-1" and env["APPLICATION_NODE_KIND"] == "application"
    assert env["CONTROL_BIND"] == "10.20.0.11:8080" and env["REDIS_CACHE_PORT"] == "6380"
    for key in ("APP_KEY", "EDGE_ARTIFACT_SIGNING_KEY", "DB_PASSWORD" if "DB_PASSWORD" in env else "CONTROL_DB_PASSWORD", "REDIS_PASSWORD", "DB_HOST", "CLICKHOUSE_URL"):
        assert env[key] == controlled[key], key
    assert (bundles / "app-1/pki/edge-identity-ca.key").exists()
    assert (bundles / "app-1/secrets/edge-proxy-secret.conf").read_text() == (bundles / "control-1/secrets/edge-proxy-secret.conf").read_text()

    relay = compose(bundles, "control-1")["application-listeners"]
    assert all(port.startswith(f"{CONTROL}:") for port in relay["ports"]), "published on the private address only"
    config = (bundles / "control-1/generated/application/listeners.conf").read_text()
    assert "listen 6380; set $target cache; proxy_pass $target:6379" in config
    assert "--profile application-listeners" in (bundles / "control-1/start.sh").read_text()
    # A node that is held gets no request; one behind the gateway does.
    assert "10.20.0.11" not in (bundles / "control-1/generated/allowlists/application-upstreams.caddy").read_text()
    store.update_node(store.load(), "app-1", {"draining": False})
    upstreams = (render(store, tmp_path) / "control-1/generated/allowlists/application-upstreams.caddy").read_text()
    assert "to http://10.20.0.11:8080" in upstreams and "health_uri /api/health" in upstreams


def test_each_side_of_the_private_network_admits_only_the_other(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    bundles = render(store, tmp_path)
    firewall = (bundles / "control-1/firewall.sh").read_text()
    assert '--ctorigdstport "5432" --ctdir ORIGINAL -s "10.20.0.11" -j RETURN' in firewall
    assert '--ctorigdstport "6379" --ctdir ORIGINAL -j DROP' in firewall
    firewall = (bundles / "app-1/firewall.sh").read_text()
    assert f'--ctorigdstport "8080" --ctdir ORIGINAL -s "{CONTROL}" -j RETURN' in firewall


def test_the_control_node_joins_the_election_only_when_told(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    assert env_values(render(store, tmp_path) / "control-1/.env.prod")["APPLICATION_NODE_NAME"] == ""
    cluster(store)
    assert env_values(render(store, tmp_path) / "control-1/.env.prod")["APPLICATION_NODE_NAME"] == "control-1"


@pytest.mark.parametrize("address", ["192.0.2.999", "8.8.8.8", "127.0.0.1", "0.0.0.0"])
def test_a_private_address_must_be_private(store, address) -> None:  # noqa: F811
    with pytest.raises(ValidationError):
        add(store, {**control(), "private_address": address})


def test_what_cannot_join_the_fleet(store) -> None:  # noqa: F811
    add(store, control(None))
    with pytest.raises(ValidationError, match="control node control-1 has no private address"):
        add(store, app("app-1", 1))
    store.update_node(store.load(), "control-1", {"private_address": CONTROL})
    with pytest.raises(ValidationError, match="app-1 has no private address"):
        add(store, {**node("app-1", "application", "192.0.2.41")})
    with pytest.raises(ValidationError, match="same private address"):
        add(store, app("app-1", 1, private_address=CONTROL))
    add(store, app("app-1", 1))
    with pytest.raises(ValidationError, match="same private address"):
        add(store, app("app-2", 2, private_address="10.20.0.11"))


def pair(store: FleetState) -> dict:  # noqa: F811
    """One application node beside a two-node control plane whose private addresses are the replication addresses."""
    add(store, control())
    add(store, app("app-1", 1))
    state = store.load()
    state["nodes"]["control-2"] = {**state["nodes"]["control-1"], "name": "control-2", "hostname": "control-2.ops.example.com", "public_ipv4": "192.0.2.11"}
    del state["nodes"]["control-2"]["private_address"]
    state["ha"] = {"mode": "two-node", "active": "control-1", "standby": "control-2", "replication_address": {"control-1": CONTROL, "control-2": "10.20.0.2"}}
    state["nodes"]["app-1"]["draining"] = False
    store.validate(state, require_secrets=False)
    return state


def test_an_application_node_follows_the_active_node_of_a_pair(store) -> None:  # noqa: F811
    state = pair(store)
    node_ = state["nodes"]["app-1"]
    for active, other, address in (("control-1", "control-2", CONTROL), ("control-2", "control-1", "10.20.0.2")):
        state["ha"].update({"active": active, "standby": other})
        assert application.control_node(state)["name"] == active
        services = {"core": {"depends_on": {"control-db": {}}}}
        application.apply_node(state, node_, services)
        assert f"control-db={address}" in services["core"]["extra_hosts"]
        assert services["core"]["environment"]["TRUSTED_PROXIES"].split(",")[-2:] == [address, "10.20.0.2" if address == CONTROL else CONTROL]
        env = application.environment(state, node_)
        # The databases of a pair publish replication on the usual ports, so the listeners take others.
        assert env["DB_PORT"] == "15432" and env["REDIS_PORT"] == "16379" and env["REDIS_CACHE_PORT"] == "6380"
        assert env["CONTROL_PEER_ADDRESSES"] == ",".join(["192.0.2.10", "192.0.2.11"] if active == "control-1" else ["192.0.2.11", "192.0.2.10"])
    assert application.firewall_rules(state, node_) == [(8080, "10.20.0.2"), (8080, CONTROL)]
    assert {port for port, _ in application.firewall_rules(state, state["nodes"]["control-1"])} >= {15432, 16379}
    assert not {5432, 6379} & {port for port, _ in application.firewall_rules(state, state["nodes"]["control-1"])}
    config = application.listeners_config(state, ["control-db", "redis"])
    assert "listen 15432; set $target control-db; proxy_pass $target:5432" in config and "listen 16379; set $target redis; proxy_pass $target:6379" in config


def test_a_node_that_was_not_moved_gets_no_request_from_the_gateway(store) -> None:  # noqa: F811
    state = pair(store)
    assert "10.20.0.11:8080" in application.upstreams_config(state)
    state["ha"]["application_pending"] = ["app-1", "app-gone"]
    assert application.pending(state) == ["app-1"]
    assert "10.20.0.11" not in application.upstreams_config(state)
    state["ha"] = {"mode": "none"}
    assert application.pending(state) == []


def test_an_external_database_keeps_its_own_port(store) -> None:  # noqa: F811
    state = pair(store)
    state["nodes"]["control-1"]["extra_env"] = {"DB_HOST": "db.internal.test"}
    env = application.environment(state, state["nodes"]["app-1"])
    assert "DB_PORT" not in env and env["REDIS_PORT"] == "16379"


def test_the_add_plan_and_its_refusals(store) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    plan = plans.plan_add(store.load(), "app-1")
    assert plan.refusal is None
    assert [step.label for step in plan.steps] == [
        "open the application listeners on the control node", "install app-1 from the current release",
        "wait until app-1 answers its health check from the control node", "put app-1 behind the control node's gateway",
        "elect one scheduler across the nodes: the control node restarts its application services"]
    # Installed by a first deploy but not yet behind the gateway: still addable.
    assert plans.plan_add(store.load(), "app-1", installed={"app-1"}).refusal is None
    store.update_node(store.load(), "app-1", {"draining": False})
    assert "already behind the gateway" in plans.plan_add(store.load(), "app-1").refusal
    assert plans.plan_role(store.load(), "app-1", "edge").refusal


def test_adding_serves_from_the_new_node_before_the_control_node_restarts(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    ops, engine, _, _ = make(store, tmp_path)
    engine.done.discard("app-1")
    seen: list[tuple[bool, bool]] = []
    apply = engine.apply_config

    def record(log=None, dns_agents=True):
        state = store.load()
        seen.append((bool(state["nodes"]["app-1"]["draining"]), application.clustered(state)))
        return apply(log, dns_agents)

    engine.apply_config = record
    assert ops.add("app-1") == {"added": "app-1", "role": "application"}
    # Listeners first, then the node behind the gateway, and only then the restart of the control node's services.
    assert seen == [(True, False), (False, False), (False, True)]
    assert engine.bootstraps == [("app-1", False)]
    assert ("control-1", "curl -fsS --max-time 5 -o /dev/null http://10.20.0.11:8080/api/health") in engine.commands


def test_a_node_that_never_answers_is_stopped_and_the_inventory_restored(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    ops, engine, _, _ = make(store, tmp_path)
    run = engine.run_on

    def answer(name: str, command: str) -> str:
        if "10.20.0.11:8080" in command:
            raise FleetError("connection refused")
        return run(name, command)

    engine.run_on = answer
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.add("app-1")
    state = store.load()
    assert state["nodes"]["app-1"]["draining"] is True and not application.clustered(state)
    assert ("app-1", "./stop.sh") in engine.commands, "its workers must not keep taking jobs"


def serving_fleet(store: FleetState, count: int = 2) -> None:  # noqa: F811
    add(store, control())
    for i in range(1, count + 1):
        add(store, app(f"app-{i}", i, draining=False))
    cluster(store)


def test_removing_a_node_takes_it_out_of_the_gateway_before_it_stops(store, tmp_path) -> None:  # noqa: F811
    serving_fleet(store)
    ops, engine, _, slept = make(store, tmp_path)
    order: list[str] = []
    apply, run = engine.apply_config, engine.run_on
    engine.apply_config = lambda log=None, dns_agents=True: (order.append("apply"), apply(log, dns_agents))[1]
    engine.run_on = lambda name, command: (order.append(f"{name}:{command.split()[0]}"), run(name, command))[1]
    assert ops.remove("app-1")["removed"] == "app-1"
    assert order == ["control-1:curl", "apply", "app-1:./stop.sh", "apply"]
    assert slept == [60]
    assert set(store.load()["nodes"]) == {"control-1", "app-2"} and application.clustered(store.load())


def test_removing_the_last_node_returns_to_one_scheduler_first_and_closes_the_listeners(store, tmp_path) -> None:  # noqa: F811
    serving_fleet(store, 1)
    ops, engine, _, _ = make(store, tmp_path)
    flags: list[tuple[bool, bool]] = []
    apply = engine.apply_config

    def record(log=None, dns_agents=True):
        state = store.load()
        member = state["nodes"].get("app-1")
        flags.append((bool(member and member["draining"]), application.clustered(state)))
        return apply(log, dns_agents)

    engine.apply_config = record
    ops.remove("app-1")
    assert flags == [(False, False), (True, False), (False, False)]
    assert any(name == "control-1" and command.endswith("rm -sf application-listeners") for name, command in engine.commands)
    assert set(store.load()["nodes"]) == {"control-1"}


def test_removal_is_refused_while_the_control_node_does_not_answer(store, tmp_path) -> None:  # noqa: F811
    serving_fleet(store, 1)
    ops, engine, _, _ = make(store, tmp_path)

    def down(name: str, command: str) -> str:
        raise FleetError("connection refused")

    engine.run_on = down
    with pytest.raises(ValidationError, match="does not answer its health check"):
        ops.remove("app-1")
    assert "app-1" in store.load()["nodes"] and not engine.activations


def test_a_removal_that_fails_to_activate_is_rolled_back(store, tmp_path) -> None:  # noqa: F811
    serving_fleet(store)
    ops, engine, _, _ = make(store, tmp_path)
    engine.fail_activation_at = 2
    with pytest.raises(FleetError, match="previous state is active again"):
        ops.remove("app-1")
    state = store.load()
    assert state["nodes"]["app-1"]["draining"] is False and application.clustered(state)
    assert ("app-1", "./start.sh") in engine.commands
