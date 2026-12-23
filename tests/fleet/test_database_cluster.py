"""Automatic database failover and connection pooling: off by default, what each bundle holds, every refusal, and the lifecycle order."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_application_nodes import app, compose, control, render
from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import database_cluster as model
from cdnfoundry_fleet import node_lifecycle
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.database_ops import DatabaseOps
from cdnfoundry_fleet.state import FleetState

CONTROL = "10.20.0.1"


def db(name: str, kind: str, last: int, **extra) -> dict:
    return {**node(name, "database", f"192.0.2.{60 + last}"), "database_member": kind, "private_address": f"10.20.0.{20 + last}", **extra}


def fleet(store: FleetState, *, replica: bool = False) -> None:  # noqa: F811
    add(store, control())
    add(store, db("db-1", "standby", 1))
    add(store, db("db-2", "witness", 2))
    if replica:
        add(store, db("db-3", "replica", 3))


def turn_on(store: FleetState, *, pooled: bool = False, release: tuple[str, ...] = ("db-1", "db-2")) -> None:  # noqa: F811
    for name in model.PASSWORD_SECRETS:
        store.ensure_secret(name)
    with store.transaction() as state:
        state["features"]["database_cluster"] = {"active": True}
        state["features"]["database_pooler"] = {"enabled": pooled}
        for name in release:
            state["nodes"][name]["draining"] = False


def test_without_the_feature_the_control_node_keeps_one_postgresql(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    bundles = render(store, tmp_path)
    services = compose(bundles, "control-1")
    assert services["control-db"]["image"].startswith("postgres:")
    assert not {"database-member", "etcd", "database-router", "db-pooler"} & set(services)
    assert not (bundles / "control-1/generated/database").exists()
    env = env_values(bundles / "control-1/.env.prod")
    assert env["DB_HOST"] == "control-db" and "PATRONI_RESTAPI_PASSWORD" not in env
    assert "database-member" not in (bundles / "control-1/start.sh").read_text()


def test_database_nodes_hold_nothing_until_failover_is_enabled(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    assert store.load()["nodes"]["db-1"]["draining"] is True
    bundles = render(store, tmp_path)
    assert compose(bundles, "control-1")["control-db"]["image"].startswith("postgres:")
    assert set(compose(bundles, "db-1")) <= {"node-exporter", "log-collector"}


def test_each_member_runs_only_its_part(store, tmp_path) -> None:  # noqa: F811
    fleet(store, replica=True)
    turn_on(store)
    bundles = render(store, tmp_path)
    primary = compose(bundles, "control-1")
    assert {"etcd", "database-member", "control-db"} <= set(primary)
    assert primary["control-db"]["command"][0] == "haproxy", "the router takes the database's name"
    assert primary["control-db"]["profiles"] == ["control"]
    assert primary["database-member"]["volumes"][0] == "control-db:/var/lib/postgresql", "the data stays where it is"
    assert primary["core"]["environment"]["DB_HOST"] == "${DB_HOST}"
    assert all(port.startswith(f"{CONTROL}:") for port in primary["database-member"]["ports"] + primary["etcd"]["ports"]), "private address only"
    assert {"etcd", "database-member"} <= set(compose(bundles, "db-1")) and "control-db" not in compose(bundles, "db-1")
    assert "etcd" in compose(bundles, "db-2") and "database-member" not in compose(bundles, "db-2"), "the witness holds no data"
    assert "database-member" not in compose(bundles, "db-3") and "etcd" not in compose(bundles, "db-3"), "a held replica does nothing"

    patroni = (bundles / "control-1/generated/database/patroni.yml").read_text()
    assert "synchronous_mode: true" in patroni and "connect_address: '10.20.0.1:5440'" in patroni
    assert "password" not in patroni.lower().replace("passwords come", ""), "secrets come from the environment only"
    assert "hosts: ['etcd:2379', '10.20.0.21:2379', '10.20.0.22:2379']" in patroni
    router = (bundles / "control-1/generated/database/haproxy.cfg").read_text()
    assert "server local database-member:5432 check port 8008" in router and "server standby 10.20.0.21:5440 check port 8008" in router
    witness = compose(bundles, "db-2")["etcd"]["environment"]
    assert witness["ETCD_INITIAL_CLUSTER"] == "control-1=http://10.20.0.1:2380,db-1=http://10.20.0.21:2380,db-2=http://10.20.0.22:2380"
    env = env_values(bundles / "db-1/.env.prod")
    assert env["CONTROL_REPLICATION_PASSWORD"] and env["PATRONI_RESTAPI_PASSWORD"] and env["CDNF_CONTROL_DB_IMAGE"]
    assert env["CONTROL_DB_PASSWORD"] == env_values(bundles / "control-1/.env.prod")["CONTROL_DB_PASSWORD"]

    start = (bundles / "control-1/start.sh").read_text()
    assert "switchover --force" in start and start.index("switchover --force") < start.index("up -d --wait")
    assert "switchover" not in (bundles / "db-2/start.sh").read_text()
    firewall = (bundles / "control-1/firewall.sh").read_text()
    assert '--ctorigdstport "5440" --ctdir ORIGINAL -s "10.20.0.21"' in firewall and '--ctorigdstport "2380" --ctdir ORIGINAL -j DROP' in firewall


def test_a_replica_is_never_promoted_or_synchronous(store, tmp_path) -> None:  # noqa: F811
    fleet(store, replica=True)
    turn_on(store, release=("db-1", "db-2", "db-3"))
    bundles = render(store, tmp_path)
    patroni = (bundles / "db-3/generated/database/patroni.yml").read_text()
    assert "nofailover: true" in patroni and "nosync: true" in patroni
    assert "etcd" not in compose(bundles, "db-3"), "a replica casts no vote"


def test_pooling_points_the_application_at_pgbouncer_and_leaves_migrations_direct(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    with store.transaction() as state:
        state["features"]["database_pooler"] = {"enabled": True}
    bundles = render(store, tmp_path)
    for name in ("control-1", "app-1"):
        services = compose(bundles, name)
        for service in ("core", "horizon", "scheduler"):
            environment = services[service]["environment"]
            assert (environment["DB_HOST"], environment["DB_POOLED"], environment["DB_DIRECT_HOST"]) == ("db-pooler", "true", "control-db")
        assert "pool_mode = transaction" in (bundles / name / "generated/database/pgbouncer.ini").read_text()
        assert (bundles / name / "secrets/pgbouncer-users.txt").stat().st_mode & 0o077 == 0
    assert compose(bundles, "control-1")["migrate"]["environment"]["DB_HOST"] == "${DB_HOST}"
    assert compose(bundles, "app-1")["db-pooler"]["extra_hosts"] == [f"control-db={CONTROL}"]
    assert compose(bundles, "control-1")["control-db"]["image"].startswith("postgres:"), "pooling needs no failover"


@pytest.mark.parametrize(("change", "message"), [
    (lambda s: s["nodes"].pop("db-2"), "witness database node"),
    (lambda s: s["nodes"]["db-1"].pop("private_address"), "no private address"),
    (lambda s: s["nodes"]["db-1"].update(private_address="10.20.0.1"), "same private address"),
    (lambda s: s["nodes"]["control-1"].update(extra_env={"DB_HOST": "db.example.test"}), "external"),
    (lambda s: s["nodes"]["db-2"].update(database_member="standby"), "Only one database standby"),
    (lambda s: s["nodes"]["db-2"].pop("database_member"), "needs --database-member"),
])
def test_an_unsafe_cluster_is_refused(store, change, message) -> None:  # noqa: F811
    fleet(store)
    state = store.load()
    state["features"]["database_cluster"] = {"active": True}
    change(state)
    with pytest.raises(ValidationError, match=message):
        store.validate(state, require_secrets=False)


def test_failover_and_the_manual_standby_exclude_each_other(store) -> None:  # noqa: F811
    fleet(store)
    state = store.load()
    state["ha"] = {"mode": "two-node"}
    assert "control remove-standby" in model.refusal(state)


class Hosts:
    """Answers what Patroni and etcd would, and records every command in order."""

    def __init__(self, store: FleetState) -> None:  # noqa: F811
        self.store, self.calls, self.leader, self.fail = store, [], "control-1", ""

    def run(self, target: dict, command: str, stdin: str | None) -> str:
        self.calls.append((target["name"], command))
        if self.fail and (self.fail in command or self.fail in (stdin or "")):
            raise FleetError("injected")
        if "/var/lib/etcd-data" in command:
            return "etcd-volume\n"
        if "switchover --candidate" in command:
            self.leader = command.split("--candidate ")[1].split()[0]
        if "patronictl -c /etc/patroni.yml list" in command:
            return json.dumps([{"Member": name, "Role": "Leader" if name == self.leader else "Sync Standby", "State": "streaming"}
                               for name in ("control-1", "db-1", "db-3")])
        return ""

    def ops(self, tmp_path: Path) -> DatabaseOps:
        return DatabaseOps(self.store, tmp_path, run=self.run, push=lambda n: self.calls.append((n, "push")),
                           install=lambda n: self.calls.append((n, "install")), apply_config=self.apply,
                           say=lambda _m: None, sleep=lambda _s: None)

    def apply(self) -> None:
        self.calls.append(("*", "apply"))
        if self.fail == "apply":
            raise FleetError("injected")

    def index(self, name: str, part: str) -> int:
        return next(i for i, (n, c) in enumerate(self.calls) if n == name and part in c)


def test_enable_restarts_postgresql_once_after_etcd_has_a_majority(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts(store)
    assert hosts.ops(tmp_path).enable()["database_failover"] == "on"
    order = [hosts.index("control-1", "up -d --no-deps etcd"), hosts.index("db-2", "install"), hosts.index("db-1", "install"),
             hosts.index("control-1", "stop control-db"), hosts.index("control-1", "up -d --no-deps database-member"),
             hosts.index("control-1", "--wait-timeout 180 control-db"), hosts.index("db-1", "up -d --no-deps database-member"),
             hosts.index("*", "apply")]
    assert order == sorted(order)
    state = store.load()
    assert model.active(state) and not state["nodes"]["db-1"]["draining"] and not state["nodes"]["db-2"]["draining"]
    assert not any("down -v" in c for n, c in hosts.calls if n == "control-1")


def test_a_failed_enable_rolls_back_to_the_single_database(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    hosts.fail = "up -d --no-deps database-member"
    with pytest.raises(FleetError, match="injected"):
        ops.enable()
    assert ops.last_change()["status"] == "failed"
    with pytest.raises(ValidationError):
        ops._begin("add-replica")
    hosts.fail = ""
    hosts.calls.clear()
    assert ops.rollback()["database_failover"] == "off"
    assert not model.active(store.load())
    assert hosts.index("db-1", "down -v") < hosts.index("control-1", "--entrypoint sh control-db")
    assert not any("down -v" in c for n, c in hosts.calls if n == "control-1")


def test_rollback_refuses_when_another_member_is_the_primary(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    hosts.fail = "--wait-timeout 180 control-db"
    with pytest.raises(FleetError):
        ops.enable()
    hosts.fail, hosts.leader = "", "db-1"
    with pytest.raises(ValidationError, match="database disable"):
        ops.rollback()
    assert model.active(store.load())


def test_disable_moves_the_primary_back_before_it_removes_the_copies(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    turn_on(store)
    hosts = Hosts(store)
    hosts.leader = "db-1"
    assert hosts.ops(tmp_path).disable() == {"database_failover": "off"}
    assert hosts.index("control-1", "switchover --candidate control-1") < hosts.index("db-1", "down -v")
    assert not model.active(store.load()) and store.load()["nodes"]["db-1"]["draining"]


def test_a_replica_is_added_and_removed_without_touching_the_others(store, tmp_path) -> None:  # noqa: F811
    fleet(store, replica=True)
    turn_on(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    assert ops.add_replica("db-3")["added"] == "db-3"
    assert ops.remove_replica("db-3") == {"removed": "db-3"}
    assert "db-3" not in store.load()["nodes"]
    assert not any("stop control-db" in c for _n, c in hosts.calls)


def test_changes_are_refused_while_the_feature_is_off(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    ops = Hosts(store).ops(tmp_path)
    for action in ("disable", "switchover", "add-replica", "remove-replica", "replace"):
        assert "off" in ops.plan(action, "db-1", "db-2").refusal
    assert ops.status()["database_failover"] == "off"


def test_node_commands_leave_database_nodes_to_the_database_commands(store) -> None:  # noqa: F811
    fleet(store)
    assert "database enable" in node_lifecycle.plan_add(store.load(), "db-1").refusal
    turn_on(store)
    assert "database disable" in node_lifecycle.plan_remove(store.load(), "db-1").refusal


LIST = "patronictl -c /etc/patroni.yml list"
# Every command of the way back to the single database, by a part of it or of what it is given.
RESTORE_STEPS = ("/var/lib/etcd-data", "service=database-member", "rm -sf control-db", "--entrypoint sh control-db",
                 "--wait-timeout 180 control-db", "pg_drop_replication_slot", "service=etcd", "docker volume rm", "apply")


def wiped(hosts: Hosts) -> list[str]:
    return [name for name, command in hosts.calls if "down -v" in command]


@pytest.mark.parametrize("answer", ["unreachable", "no leader"])
def test_rollback_wipes_nothing_when_a_joined_standby_may_be_the_primary(store, tmp_path, answer) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    hosts.fail = "apply"  # the standby is synchronous by now
    with pytest.raises(FleetError):
        ops.enable()
    hosts.calls.clear()
    hosts.fail, hosts.leader = (LIST, "control-1") if answer == "unreachable" else ("", "")
    with pytest.raises(ValidationError, match="Nothing was removed"):
        ops.rollback()
    assert not wiped(hosts) and model.active(store.load()) and ops.last_change()["status"] == "failed"


def test_rollback_works_without_a_leader_before_any_standby_joined(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    hosts.fail = "up -d --no-deps database-member"
    with pytest.raises(FleetError):
        ops.enable()
    hosts.fail = LIST
    assert ops.rollback()["database_failover"] == "off"
    assert ops.last_change()["status"] == "rolled-back" and not model.active(store.load())


@pytest.mark.parametrize("step", RESTORE_STEPS)
@pytest.mark.parametrize("repeat", ["disable", "rollback"])
def test_an_interrupted_return_to_the_single_database_is_resumed(store, tmp_path, step, repeat) -> None:  # noqa: F811
    fleet(store)
    turn_on(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    hosts.fail = step
    with pytest.raises(FleetError, match="injected"):
        ops.disable()
    assert ops.last_change()["status"] == "failed"
    assert len(ops.plan("disable").steps) == 1  # only the rest of the return, not a new switchover
    # A repeat that fails again still does not call the change finished.
    with pytest.raises(FleetError):
        getattr(ops, repeat)()
    assert ops.last_change()["status"] == "failed"
    hosts.fail = ""
    hosts.calls.clear()
    getattr(ops, repeat)()
    assert ops.last_change()["status"] == {"disable": "done", "rollback": "rolled-back"}[repeat]
    assert not model.active(store.load())
    # The database nodes are gone by now: no leader is asked for and nothing is switched over.
    assert not any(LIST in c or "switchover" in c for _n, c in hosts.calls)
    assert hosts.index("*", "apply") >= 0
    if step != "apply":
        assert hosts.index("control-1", "--wait-timeout 180 control-db") < hosts.index("control-1", "docker volume rm -f etcd-volume")


@pytest.mark.parametrize("repeat", ["disable", "rollback"])
def test_an_interrupted_rollback_is_resumed(store, tmp_path, repeat) -> None:  # noqa: F811
    fleet(store)
    hosts = Hosts(store)
    ops = hosts.ops(tmp_path)
    hosts.fail = "up -d --no-deps database-member"
    with pytest.raises(FleetError):
        ops.enable()
    hosts.fail = "--entrypoint sh control-db"
    with pytest.raises(FleetError):
        ops.rollback()
    assert ops.last_change()["status"] == "failed"
    hosts.fail = ""
    getattr(ops, repeat)()
    assert ops.last_change()["status"] in {"done", "rolled-back"} and not model.active(store.load())
    assert any("--wait-timeout 180 control-db" in c for _n, c in hosts.calls)
