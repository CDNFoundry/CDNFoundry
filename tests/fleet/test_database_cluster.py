"""Automatic database failover and connection pooling: off by default, what each bundle holds, every refusal, and the lifecycle order."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_application_nodes import app, compose, control, render
from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import database_cluster as model
from cdnfoundry_fleet.common import ValidationError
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
