"""Return of the control database to any minute: off by default, what each bundle holds, every refusal, and the order of a restore."""
from __future__ import annotations

import importlib.util
import json
import re
import threading
from pathlib import Path

import pytest

from test_application_nodes import ROOT, app, compose, control, render
from test_database_cluster import db, fleet, turn_on
from test_fleet import add, env_values, node, source_repo, store  # noqa: F401  (fixtures)

from cdnfoundry_fleet import cli, ha
from cdnfoundry_fleet import database_recovery as model
from cdnfoundry_fleet.common import FleetError, ValidationError
from cdnfoundry_fleet.database_recovery_ops import RecoveryOps
from cdnfoundry_fleet.state import FleetState

S3 = {"type": "s3", "endpoint": "s3.example.com", "bucket": "backups"}
RESTORED = "cdnf_restore_20261224_140400"


def turn_recovery_on(store: FleetState, repository: dict | None = None, **settings) -> None:  # noqa: F811
    for name, value in ((model.ACCESS_SECRET, "access"), (model.KEY_SECRET, "secret")):
        store.write_secret(name, value)
    store.configure_feature(store.load(), "database_recovery", {"enabled": True, "repository": repository or S3, **settings})


def test_it_is_off_by_default_and_the_control_database_is_unchanged(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    bundles = render(store, tmp_path)
    services = compose(bundles, "control-1")
    assert "database-backup" not in services
    assert services["control-db"]["image"].startswith("postgres:") and "command" not in services["control-db"]
    env = env_values(bundles / "control-1/.env.prod")
    assert not env.get("DATABASE_RECOVERY_CIPHER_PASS") and not env.get("DATABASE_RECOVERY_S3_KEY")
    assert "database-recovery" not in (bundles / "control-1/start.sh").read_text()
    assert not store.secret_path(model.CIPHER_SECRET).exists()


def test_turned_on_the_database_stores_its_log_and_keys_stay_in_the_environment_file(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store, keep_days=30, queue_max_mib=1024)
    bundles = render(store, tmp_path)
    services = compose(bundles, "control-1")
    database, service = services["control-db"], services["database-backup"]
    assert database["image"].startswith("${CDNF_CONTROL_DB_IMAGE:?")
    assert database["command"][:3] == ["postgres", "-c", "archive_mode=on"]
    assert database["volumes"][0] == "control-db:/var/lib/postgresql", "the data stays where it is"
    assert "egress" in database["networks"] and not database.get("ports")
    assert database["environment"]["PGBACKREST_ARCHIVE_PUSH_QUEUE_MAX"] == "1024MiB"
    assert service["environment"]["PGBACKREST_REPO1_RETENTION_FULL"] == "30"
    assert service["mem_limit"] and service["cpus"]
    rendered = (bundles / "control-1/compose.yml").read_text()
    env = env_values(bundles / "control-1/.env.prod")
    assert env["DATABASE_RECOVERY_CIPHER_PASS"] and env["DATABASE_RECOVERY_S3_SECRET"] == "secret"
    assert env["DATABASE_RECOVERY_CIPHER_PASS"] not in rendered
    assert "database-recovery" in (bundles / "control-1/start.sh").read_text()


def test_with_failover_every_member_stores_log_and_runs_the_service(store, tmp_path) -> None:  # noqa: F811
    fleet(store)
    turn_on(store)
    turn_recovery_on(store)
    bundles = render(store, tmp_path)
    for node in ("control-1", "db-1"):
        services = compose(bundles, node)
        assert "database-backup" in services
        assert services["database-member"]["environment"]["PGBACKREST_REPO1_TYPE"] == "s3"
    assert "database-backup" not in compose(bundles, "db-2"), "the witness holds no data"
    assert "PGBACKREST_REPO1_TYPE" not in compose(bundles, "control-1")["control-db"].get("environment", {}), "the router stores nothing"
    patroni = (bundles / "db-1/generated/database/patroni.yml").read_text()
    assert "archive_mode: 'on'" in patroni or "archive_mode: \"on\"" in patroni or "archive_mode: on" in patroni
    assert "archive-push" in patroni


@pytest.mark.parametrize("change, message", [
    ({"repository": {"type": "s3", "endpoint": "https://s3.example.com/path", "bucket": "backups"}}, "endpoint"),
    ({"repository": {"type": "s3", "endpoint": "s3.example.com", "bucket": "No_Bucket"}}, "bucket"),
    ({"repository": {**S3, "path": "/a/../b"}}, "path"),
    ({"repository": {"type": "path"}}, "directory"),
    ({"repository": None}, "repository"),
    ({"queue_max_mib": 10}, "queue_max_mib"),
    ({"keep_days": 3, "full_days": 7}, "keep_days"),
    ({"trial_hours": True}, "trial_hours"),
])
def test_bad_settings_are_refused(change: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        model.normalize({"repository": S3, **change})


def test_an_external_database_and_a_local_directory_with_a_standby_are_refused(store) -> None:  # noqa: F811
    fleet(store)
    directory = model.normalize({"repository": {"type": "path", "path": "/srv/database-backups"}})
    assert model.refusal(store.load(), directory) is None
    turn_on(store)
    assert "must be S3" in model.refusal(store.load(), directory)
    external = store.load()
    external["features"]["databases"] = {"control": {"mode": "remote"}}
    assert "external" in model.refusal(external, model.normalize({"repository": S3}))


class Host:
    def __init__(self, store: FleetState) -> None:  # noqa: F811
        self.store, self.calls, self.targets, self.fail = store, [], [], ""
        self.running, self.interrupted, self.databases = False, None, [RESTORED]

    def run(self, target: dict, command: str, stdin: str | None) -> str:
        self.calls.append(command)
        self.targets.append((target["name"], command))
        if self.fail and self.fail in command:
            raise FleetError("injected")
        if command.endswith("database_recovery.py switch-state"):
            return json.dumps({"running": self.running, "interrupted": self.interrupted, "databases": self.databases, "live": True})
        return json.dumps({"stored": True, "kept": "cdnf_before_20261224_141000"})

    def ops(self) -> RecoveryOps:
        return RecoveryOps(self.store, run=self.run, apply_config=lambda: self.calls.append("apply"), leader=lambda: "db-1", say=lambda _m: None)

    def index(self, part: str) -> int:
        return next(i for i, c in enumerate(self.calls) if part in c)

    def ran(self, part: str) -> bool:
        return any(part in c for c in self.calls)


def test_a_switch_stops_the_writers_and_publishes_only_after_the_schema_is_applied(store) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)
    result = host.ops().switch(RESTORED)
    order = [host.index("stop web horizon scheduler notifier log-pusher edge-control"), host.index("switch --database"),
             host.index("run --rm --no-deps migrate"), host.index("up -d --no-deps web"), host.index("cdnf:control:republish")]
    assert order == sorted(order)
    assert "cdnf_before_" in result["note"]


def test_a_failed_switch_starts_the_writers_again_and_publishes_nothing(store) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)
    host.fail = "switch --database"
    with pytest.raises(FleetError, match="injected"):
        host.ops().switch(RESTORED)
    assert "up -d --no-deps web" in host.calls[-1]
    assert not host.ran("republish") and not host.ran("migrate")


@pytest.mark.parametrize("state", [
    {"running": True},
    {"interrupted": {"source": RESTORED, "step": "keep", "completed": False}},
    {"databases": []},
    None,
], ids=["still running", "cut off", "ended without an answer", "state unknown"])
def test_writers_stay_stopped_when_the_live_database_is_not_certainly_untouched(store, state) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)

    def run(target: dict, command: str, stdin: str | None) -> str:
        if "switch --database" in command:
            # The connection to the host drops; what happened beside the database is only seen by asking.
            host.fail = "switch-state" if state is None else ""
            for key, value in (state or {}).items():
                setattr(host, key, value)
            raise FleetError("connection lost")
        return host.run(target, command, stdin)

    ops = RecoveryOps(store, run=run, apply_config=lambda: None, leader=lambda: None, say=lambda _m: None)
    with pytest.raises(FleetError, match="connection lost"):
        ops.switch(RESTORED)
    assert host.ran("stop web") and not host.ran("up -d")


@pytest.mark.parametrize("action", ["switch", "finish", "undo"])
def test_nothing_is_stopped_or_started_while_a_switch_still_runs(store, action: str) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)
    host.running = True
    with pytest.raises(ValidationError, match="still running"):
        getattr(host.ops(), action)(*([RESTORED] if action == "switch" else []))
    assert not host.ran("stop web") and not host.ran("up -d")


def test_a_cut_off_switch_is_refused_until_it_is_finished_or_undone(store) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)
    host.interrupted = {"source": RESTORED, "step": "build", "completed": False}
    with pytest.raises(ValidationError, match="finish.*undo"):
        host.ops().switch(RESTORED)
    assert not host.ran("stop web")

    host.ops().finish()
    order = [host.index("stop web"), host.index("database_recovery.py finish"), host.index("migrate"), host.index("up -d"), host.index("republish")]
    assert order == sorted(order)

    host.calls.clear()
    host.ops().undo()
    assert host.ran("database_recovery.py undo") and host.ran("up -d --no-deps web")
    assert not host.ran("migrate") and not host.ran("republish")


def test_fleet_cut_off_between_stopping_the_writers_and_the_end_can_finish_or_undo(store) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)
    ops = host.ops()
    with pytest.raises(ValidationError, match="no switch to finish"):
        ops.finish()
    with pytest.raises(ValidationError, match="no cut-off switch"):
        ops.undo()

    # Fleet stopped after recording the switch: the prepared database is still there, so nothing was exchanged.
    ops._record(RESTORED, "switching")
    ops.undo()
    assert host.ran("up -d --no-deps web") and not host.ran("switch --database")
    ops._record(RESTORED, "switching")
    ops.finish()
    assert host.ran(f"switch --database {RESTORED}") and host.ran("republish")

    # The tool had completed: the prepared database is gone, and only the later steps are owed.
    host.calls.clear()
    host.databases = []
    ops._record(RESTORED, "switching")
    with pytest.raises(ValidationError):
        ops.undo()
    ops.finish()
    assert not host.ran("switch --database") and host.ran("migrate") and host.ran("republish")


@pytest.mark.parametrize("name", ["cdnf", "postgres", "cdnf_restore_1; drop", "cdnf_before_20261224_1410000"])
def test_only_a_database_a_restore_created_is_switched_or_removed(store, name: str) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    host = Host(store)
    for action in (host.ops().switch, host.ops().remove):
        with pytest.raises(ValidationError):
            action(name)
    assert not host.calls


def test_risky_work_waits_for_a_stored_restore_point_only_while_recovery_is_on(store) -> None:  # noqa: F811
    add(store, control())
    host = Host(store)
    host.ops().restore_point_before("upgrade")
    assert not host.calls
    turn_recovery_on(store)
    host.ops().restore_point_before("upgrade")
    assert re.search(r"restore-point before-upgrade-[0-9]{14}$", host.calls[-1])
    host.fail = "restore-point"
    with pytest.raises(ValidationError, match="Nothing was changed"):
        host.ops().restore_point_before("upgrade")


def test_a_failed_activation_leaves_recovery_off(store) -> None:  # noqa: F811
    add(store, control())
    store.write_secret(model.ACCESS_SECRET, "access")
    store.write_secret(model.KEY_SECRET, "secret")
    host = Host(store)

    def fail() -> None:
        raise FleetError("injected")

    ops = RecoveryOps(store, run=host.run, apply_config=fail, leader=lambda: None, say=lambda _m: None)
    entry = ops.settings({"repository": dict(S3)})
    with pytest.raises(FleetError, match="injected"):
        ops.configure(entry)
    assert not model.enabled(store.load())


def test_the_command_line_names_every_action() -> None:
    args = cli.parser().parse_args(["database-recovery", "restore", "--time", "2026-12-24T14:04:00Z", "--yes"])
    assert args.command == "database-recovery" and args.at == "2026-12-24T14:04:00Z"
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["database-recovery", "destroy"])


def test_the_tool_moves_every_number_the_application_marks_as_delivered() -> None:
    php = (ROOT / "core/tests/Feature/DatabaseRecoveryTest.php").read_text()
    delivered = set(re.findall(r"'([a-z_]+\.[a-z_]+)'", php.split("'delivered' => [")[1].split("],")[0]))
    script = (ROOT / "docker/control-db/database_recovery.py").read_text()
    moved = {f"{t}.{c}" for t, c in re.findall(r'\("([a-z_]+)", \("[a-z]+",\), "([a-z_]+)"', script)}
    moved |= {f"{t}.{c}" for t, c in re.findall(r'\("([a-z_]+)", "([a-z_]+)"\)', script.split("SET_VERSIONS = ")[1].split("\n")[0])}
    assert moved == delivered


def test_with_a_standby_the_log_is_still_stored_and_commands_go_to_the_active_node(store, tmp_path) -> None:  # noqa: F811
    add(store, control())
    turn_recovery_on(store)
    # A second control node only joins through the standby workflow; its result is written here directly.
    state = store.load()
    state["nodes"]["control-0"] = {**state["nodes"]["control-1"], "name": "control-0", "private_address": "10.20.0.2"}
    state["ha"] = {"mode": "two-node", "active": "control-1", "standby": "control-0"}
    store.load = lambda: state
    host = Host(store)
    seen: list[str] = []
    ops = RecoveryOps(store, run=lambda target, command, stdin: seen.append(target["name"]) or host.run(target, command, stdin),
                      apply_config=lambda: None, leader=lambda: None, say=lambda _m: None)
    ops.backup()
    assert seen == ["control-1"], "not the standby, although its name sorts first"
    services = {"control-db": {"networks": ["control"]}, "pdns-db": {"networks": ["control"]}}
    ha.apply_compose(store.load(), store.load()["nodes"]["control-1"], services)
    assert "archive_mode=on" in services["control-db"]["command"] and "max_replication_slots=8" in services["control-db"]["command"]
    assert "archive_mode=on" not in services["pdns-db"]["command"]


def test_writers_on_application_nodes_stop_and_start_with_the_control_node(store) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    add(store, app("app-2", 2))
    turn_recovery_on(store)
    host = Host(store)
    host.ops().switch(RESTORED)
    exchange = host.index("switch --database")
    for name in ("app-1", "app-2"):
        assert (name, "docker compose --env-file .env.prod stop web horizon scheduler") in host.targets
        started = host.targets.index((name, "docker compose --env-file .env.prod up -d --no-deps web horizon scheduler"))
        assert host.calls.index("docker compose --env-file .env.prod stop web horizon scheduler") < exchange < started
    assert started > host.index("run --rm --no-deps migrate"), "no application node writes before the schema is applied"


def test_an_application_node_that_cannot_be_stopped_refuses_the_switch(store) -> None:  # noqa: F811
    add(store, control())
    add(store, app("app-1", 1))
    turn_recovery_on(store)
    host = Host(store)
    host.fail = "stop web horizon scheduler"
    real = host.run

    def run(target: dict, command: str, stdin: str | None) -> str:
        if target["name"] == "control-1":
            host.fail = ""
        else:
            host.fail = "stop web"
        return real(target, command, stdin)

    ops = RecoveryOps(store, run=run, apply_config=lambda: None, leader=lambda: None, say=lambda _m: None)
    with pytest.raises(FleetError, match="injected"):
        ops.switch(RESTORED)
    assert not host.ran("switch --database")


def tool_module(tmp_path, monkeypatch):
    monkeypatch.setenv("CDNF_RECOVERY_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("recovery_tool", ROOT / "docker/control-db/database_recovery.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_restore_point_does_not_wait_for_a_running_backup(tmp_path, monkeypatch, capsys) -> None:
    tool = tool_module(tmp_path, monkeypatch)
    monkeypatch.setattr(tool, "restore_point", lambda name: {"restore_point": name, "stored": True})
    code: list[int] = []
    with tool.exclusive():  # a backup or a trial restore holds this for as long as it runs
        caller = threading.Thread(target=lambda: code.append(tool.main(["restore-point", "before-upgrade"])), daemon=True)
        caller.start()
        caller.join(10)
        assert not caller.is_alive(), "the upgrade would wait for the backup"
    assert code == [0] and json.loads(capsys.readouterr().out)["stored"]


def test_a_second_switch_is_refused_while_one_runs_and_the_state_says_so(tmp_path, monkeypatch, capsys) -> None:
    tool = tool_module(tmp_path, monkeypatch)
    with tool.switch_lock():
        assert tool.switch_running()
        for command in (["switch", "--database", RESTORED], ["finish"], ["undo"]):
            assert tool.main(command) == 1
            assert "already running" in capsys.readouterr().out
    assert not tool.switch_running()
