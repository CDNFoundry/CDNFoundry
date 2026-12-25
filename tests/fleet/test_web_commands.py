"""Every Fleet command and option has a control in Fleet web, or a written reason why not."""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from test_web import add_node, get, post, served, wait_job  # noqa: E402,F401

from cdnfoundry_fleet import web_commands as wc  # noqa: E402
from cdnfoundry_fleet.cli import parser  # noqa: E402
from cdnfoundry_fleet.state import ROLES  # noqa: E402

SOURCES = Path(__file__).resolve().parents[2] / "scripts/cdnfoundry_fleet"
# Commands whose forms are not written yet. It only shrinks, and it is gone when every command has its control.
PENDING: set[str] = set()


def leaves(node: argparse.ArgumentParser | None = None, name: str = "") -> dict[str, argparse.ArgumentParser]:
    node = node or parser()
    nested = [a for a in node._actions if isinstance(a, argparse._SubParsersAction)]
    if not nested:
        return {name: node}
    found: dict[str, argparse.ArgumentParser] = {}
    for key, child in nested[0].choices.items():
        found |= leaves(child, f"{name} {key}".strip())
    return found


def units() -> set[tuple[str, str]]:
    """(command, option) and, for a command with a positional action, (command, action)."""
    found: set[tuple[str, str]] = set()
    for name, node in leaves().items():
        own: set[tuple[str, str]] = set()
        for action in node._actions:
            if action.dest == "help" or (action.option_strings and action.option_strings[0] in wc.COMMON_EXCEPTIONS):
                continue
            if action.option_strings:
                own.add((name, action.option_strings[0]))
            elif action.choices:
                own |= {(name, choice) for choice in action.choices}
            else:
                own.add((name, action.dest))
        found |= own or {(name, "")}
    return found


def form_units() -> set[tuple[str, str]]:
    names = leaves()
    covered: set[tuple[str, str]] = set()
    for command in wc.COMMANDS:
        path = next(" ".join(command.argv[:n]) for n in range(len(command.argv), 0, -1) if " ".join(command.argv[:n]) in names)
        rest = command.argv[len(path.split()):]
        actions = [token for token in rest if not token.startswith("-")]
        covered |= {(path, token) for token in rest}
        covered |= {(path, f.option) for f in command.fields}
        if command.node_option:
            covered.add((path, command.node_option))
        if not rest and not command.fields and not command.node_option:
            covered.add((path, ""))
    return covered


def test_every_command_and_option_has_a_control_or_a_reason() -> None:
    covered = form_units() | set(wc.EXISTING)
    missing = sorted(unit for unit in units() if unit not in covered and unit not in wc.EXCEPTIONS and (unit[0], "") not in wc.EXCEPTIONS and unit[0] not in PENDING)
    assert missing == [], "Give each a form in web_commands.py, or name its control in EXISTING, or its reason in EXCEPTIONS"


def test_the_lists_name_only_things_the_parser_still_has() -> None:
    known, commands = units(), set(leaves())
    listed = form_units() | set(wc.EXISTING) | set(wc.EXCEPTIONS)
    assert sorted(u for u in listed if u not in known and not (u[1] == "" and u[0] in commands)) == []
    assert all(reason.strip() for reason in (*wc.EXCEPTIONS.values(), *wc.COMMON_EXCEPTIONS.values()))
    assert set(wc.COMMON_EXCEPTIONS) == {o for a in parser()._actions for o in a.option_strings[:1] if a.dest not in {"help"}}


def test_every_named_control_is_in_the_page_sources() -> None:
    text = "".join(p.read_text(encoding="utf-8") for p in SOURCES.glob("web*.py") if p.name != "web_commands.py")
    for unit, (action, name) in wc.EXISTING.items():
        if action and unit[0] not in PENDING:
            stem = action.rstrip("/").rsplit("/", 1)[0] + "/" if action.count("/") > 1 else action
            assert action in text or stem in text, (unit, action)
        if name and unit[0] not in PENDING:
            assert f'name="{name}' in text or f'"{name}"' in text or f"'{name}'" in text, (unit, name)


def fill(command: wc.Command) -> dict[str, str]:
    """A value for every field of a form, good enough for the parser."""
    values: dict[str, str] = {}
    for field in command.fields:
        if field.kind == "check":
            values[field.name] = "1"
        elif field.kind == "number":
            values[field.name] = "5"
        elif field.kind == "select":
            values[field.name] = field.choices[0] if isinstance(field.choices, tuple) else ("edge" if field.choices == "roles" else "edge-1")
        else:
            values[field.name] = "203.0.113.9"
    return values


@pytest.mark.parametrize("command", wc.COMMANDS, ids=lambda c: c.key)
def test_each_form_is_a_command_line_the_parser_accepts(command: wc.Command, tmp_path: Path) -> None:
    node = {"name": "edge-1", "role": "edge"} if command.page == "node" else None
    form = fill(command)
    if "--no-waves" in {f.option for f in command.fields}:
        form.pop("waves", None)
    argv = wc.build_argv(command, form, node, tmp_path)
    assert wc.parse(["--yes", *argv]).command == command.argv[0]


def test_every_form_is_on_its_page_with_each_of_its_fields(served) -> None:
    web, port = served
    for index, role in enumerate(sorted(ROLES), start=1):
        args = ["--database-member", "standby"] if role == "database" else []
        post(port, "/commands/add-node", {"csrf": web.csrf, "node": f"{role}-1", "role": role, "region": "eu", "location": "frankfurt",
                                          "public_ipv4": f"203.0.113.{index}", **({"database_member": "standby", "private_address": f"10.20.0.{index}"} if args else {})})
    nodes = web.read(lambda e: e.state())["nodes"]
    bodies: dict[str, str] = {}
    for command in wc.COMMANDS:
        if command.page == "node":
            name = next((n for n in sorted(nodes) if not command.roles or nodes[n]["role"] in command.roles), None)
            path = f"/nodes/{name}"
        else:
            path = command.page
        if path not in bodies:
            code, bodies[path], _ = get(port, path)
            assert code == 200, (path, bodies[path][-900:])
        body = bodies[path]
        found = re.search(rf'<details class="help" data-testid="command-{command.key}">.*?</details>', body, re.S)
        assert found, (command.key, path)
        for field in command.fields:
            assert f'name="{field.name}"' in found.group(0), (command.key, field.option)


@pytest.mark.parametrize(("path", "groups"), [("/databases", wc.DATABASE_GROUPS), ("/network", wc.NETWORK_GROUPS)])
def test_the_forms_each_stand_under_one_heading(served, path, groups) -> None:
    web, port = served
    named = [key for keys in groups.values() for key in keys]
    assert sorted(named) == sorted(c.key for c in wc.on_page(path)), "every form of the page is under exactly one heading"
    body = get(port, path)[1]
    order = re.findall(r'<h3 class="command-group">([^<]+)</h3>|<details class="help" data-testid="command-([a-z0-9-]+)">', body)
    assert [heading or key for heading, key in order] == [item for heading, keys in groups.items() for item in (heading, *keys)]
    assert 'class="command-group"' not in get(port, "/clusters")[1]


def test_an_action_is_finished_only_after_it_is_recorded_and_unlocked(served, monkeypatch) -> None:
    web, _ = served
    record, seen = web.vault.record, []

    def slow_record(kind: str, detail: str) -> None:
        time.sleep(0.3)
        seen.append(next(iter(web.jobs.values())).state)
        record(kind, detail)

    monkeypatch.setattr(web.vault, "record", slow_record)
    job = web.run_job("Look", lambda _engine: "done", "look")
    while job.state == "running":
        time.sleep(0.01)
    assert seen == ["running"] and not web.write_lock.locked()
    assert (job.state, job.result, web.vault.history(1)[0]["kind"]) == ("ok", "done", "look")


def test_a_form_runs_the_command_line_and_records_it(served) -> None:
    web, port = served
    add_node(web, port)
    status, _, response = post(port, "/commands/show-start-order", {"csrf": web.csrf})
    assert status == 303
    assert "control-1" in wait_job(port, response.getheader("Location"))
    assert web.vault.history(1)[0]["kind"] == "show-start-order"


def test_changing_a_node_saves_only_what_changed(served) -> None:
    web, port = served
    add_node(web, port)
    before = web.read(lambda e: e.state())["nodes"]["control-1"]
    form = {f.name: wc._current(f, before) for f in wc.BY_KEY["update-node"].fields}
    form |= {"csrf": web.csrf, "provider": "example-cloud"}
    status, _, response = post(port, "/commands/update-node/control-1", form)
    assert status == 303
    wait_job(port, response.getheader("Location"))
    after = web.read(lambda e: e.state())["nodes"]["control-1"]
    assert after == {**before, "provider": "example-cloud"}


def test_a_change_needs_the_typed_word_and_a_bad_value_is_refused_at_once(served) -> None:
    web, port = served
    add_node(web, port)
    status, body, _ = post(port, "/commands/remove-node/control-1", {"csrf": web.csrf})
    assert status == 400 and "Type exactly: REMOVE control-1" in body
    status, body, _ = post(port, "/commands/add-node", {"csrf": web.csrf, "node": "x-1", "role": "nonsense", "region": "eu", "location": "a", "public_ipv4": "203.0.113.8"})
    assert status == 400 and "invalid choice" in body
    status, _, _ = post(port, "/commands/show-start-order", {})
    assert status == 400
    assert set(web.read(lambda e: e.state())["nodes"]) == {"control-1"}


def test_a_refusal_of_the_command_line_fails_the_job_and_changes_nothing(served) -> None:
    web, port = served
    add_node(web, port)
    status, _, response = post(port, "/commands/add-node", {"csrf": web.csrf, "node": "control-1", "role": "edge", "region": "eu", "location": "a", "public_ipv4": "203.0.113.8"})
    assert status == 303
    body = wait_job(port, response.getheader("Location"))
    assert "Failed" in body and "control-1" in body
    assert web.read(lambda e: e.state())["nodes"]["control-1"]["role"] == "control"


def test_an_unfinished_change_is_named_with_the_way_to_undo_it(served, monkeypatch) -> None:
    from cdnfoundry_fleet.database_ops import DatabaseOps

    web, port = served
    assert 'data-testid="unfinished-database-rollback"' not in get(port, "/databases")[1]
    monkeypatch.setattr(DatabaseOps, "last_change", lambda self: {"action": "enable", "status": "failed"})
    body = get(port, "/databases")[1]
    assert 'data-testid="unfinished-database-rollback"' in body and "undo it with" in body


def test_no_form_with_a_typed_word_runs_without_it(served) -> None:
    web, port = served
    add_node(web, port)
    for command in wc.COMMANDS:
        if command.confirm:
            path = f"/commands/{command.key}" + ("/control-1" if command.page == "node" else "")
            status, body, _ = post(port, path, {"csrf": web.csrf, **fill(command)})
            assert status == 400 and ("Type exactly" in body or "does not apply" in body), (command.key, status)
    assert len(web.jobs) == 0


def test_turning_on_failover_without_a_standby_is_refused_and_changes_nothing(served) -> None:
    web, port = served
    add_node(web, port)
    before = web.read(lambda e: e.state())
    status, _, response = post(port, "/commands/database-enable", {"csrf": web.csrf, "confirm": "ENABLE"})
    assert status == 303
    assert "Failed" in wait_job(port, response.getheader("Location"))
    assert web.read(lambda e: e.state()) == before


def test_the_overview_offers_the_next_step_and_starts_nothing(served) -> None:
    web, port = served
    add_node(web, port)
    assert "Next steps" not in get(port, "/")[1]
    for index, member in enumerate(("standby", "witness"), start=1):
        status, _, response = post(port, "/commands/add-node", {"csrf": web.csrf, "node": f"database-{index}", "role": "database", "region": "eu", "location": "frankfurt",
                                                                "public_ipv4": f"203.0.113.{40 + index}", "private_address": f"10.20.0.{index}", "database_member": member})
        assert status == 303
        wait_job(port, response.getheader("Location"))
    jobs = len(web.jobs)
    body = get(port, "/")[1]
    assert 'data-testid="next-step-database-enable"' in body and len(web.jobs) == jobs


def test_a_required_choice_starts_empty_and_codes_are_spelled_out(served) -> None:
    web, port = served
    body = get(port, "/config")[1]
    form = re.search(r'<details class="help" data-testid="command-configure-dns-distribution">.*?</details>', body, re.S).group(0)
    assert '<option value="lightning_stream">Lightning Stream</option>' in form
    mode = re.search(r'<details class="help" data-testid="command-configure-hub-telemetry">.*?</details>', body, re.S).group(0)
    assert '<option value="">Choose</option>' in mode


def test_every_field_has_an_example_and_help() -> None:
    # The browser crawl accepts these labels without help; every other label explains itself in a tip.
    obvious = {"name", "host", "ssh user", "ssh port", "region", "public ipv4", "role", "node", "secret"}
    fields = [(c.key, f) for c in wc.COMMANDS for f in c.fields if f.kind != "check"]
    assert [(key, f.label) for key, f in fields if f.kind != "select" and not f.placeholder] == []
    assert [(key, f.label) for key, f in fields
            if not (f.hint or wc.HINTS.get(f.label)) and f.label.lower() not in obvious and not f.label.startswith("Type ")] == []
    assert set(wc.HINTS) <= {f.label for _, f in fields}, "help for a label no form has"
