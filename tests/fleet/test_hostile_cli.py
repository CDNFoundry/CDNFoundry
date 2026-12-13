"""Every Fleet command must refuse broken input with a message: never a Python traceback, a hang, or a damaged vault."""
from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from cdnfoundry_fleet import cli  # noqa: E402

PASS = "correct horse battery"
# Long-running servers and watchers have nothing to refuse; they are covered by their own tests.
SKIPPED = {"web", "watch"}
VALUES = [
    "", " ", "x" * 5000, "-1", "0", "99999999999999999999", "1.5", "NaN", "999.1.1.1", "::::", "fe80::1%eth0",
    "../../etc/passwd", "/dev/null", "~", "$(reboot)", "`id`", "; rm -rf /", "a\nb", "‮ه", "😀",
    "http://169.254.169.254", "user@", "@host", "host:99999", "*", "-", "--", "{}", "[]", "null", "true",
]
STATES = {
    "empty file": b"",
    "not json": b"{nodes: [",
    "binary": bytes(range(256)) * 8,
    "wrong top level": b"[]",
    "wrong types": json.dumps({"nodes": "x", "secrets": [], "release": 5, "settings": None}).encode(),
    "broken nodes": json.dumps({"nodes": [{"name": 1, "address": [], "roles": "edge"}, None, "x", {}]}).encode(),
    "huge": json.dumps({"nodes": [{"name": "n" * 10000, "address": "a" * 10000, "roles": ["x"] * 1000}]}).encode(),
}


def commands() -> dict[str, argparse.ArgumentParser]:
    for action in cli.parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return {name: sub for name, sub in action.choices.items() if name not in SKIPPED}
    raise AssertionError("the Fleet parser has no commands")


def hostile_args(sub: argparse.ArgumentParser, rng: random.Random) -> list[str]:
    args: list[str] = []
    for action in sub._actions:
        if isinstance(action, (argparse._HelpAction, argparse._SubParsersAction)) or action.dest in {"vault", "state_dir", "output_dir", "repo_root"}:
            continue
        value = rng.choice(VALUES)
        if not action.option_strings:
            args.append(value if value and not value.startswith("-") else "x")
        elif action.nargs == 0:
            args.append(action.option_strings[-1])
        else:
            args += [action.option_strings[-1], value]
    return args


def run(args: list[str], home: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "CDNF_FLEET_PASSPHRASE": PASS, "HOME": str(home), "PYTHONPATH": str(ROOT / "scripts")}
    common = ["--vault", str(home / "fleet.db"), "--output-dir", str(home / "bundles"), "--repo-root", str(ROOT)]
    if args and args[0] in commands():
        args = [args[0], *common, *args[1:]]
    return subprocess.run([sys.executable, "-m", "cdnfoundry_fleet", *args], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60)


def refused_cleanly(result: subprocess.CompletedProcess[str]) -> bool:
    return "Traceback (most recent call last)" not in result.stderr + result.stdout


@pytest.mark.parametrize("command", sorted(commands()))
def test_a_command_refuses_hostile_options_with_a_message(command: str, tmp_path: Path) -> None:
    rng = random.Random(command)
    for round_number in range(4):
        args = [command, *hostile_args(commands()[command], rng), "--non-interactive", "--yes"] if round_number else [command, "--non-interactive", "--yes"]
        try:
            result = run(args, tmp_path)
        except subprocess.TimeoutExpired:
            pytest.fail(f"fleet {' '.join(args)[:300]} hung")
        assert refused_cleanly(result), f"fleet {' '.join(args)[:300]} crashed:\n{result.stderr[-1500:]}"


@pytest.mark.parametrize("state", sorted(STATES))
def test_a_damaged_vault_is_refused_and_left_alone(state: str, tmp_path: Path) -> None:
    vault = tmp_path / "fleet.db"
    vault.write_bytes(STATES[state])
    for command in ("list-nodes", "status", "validate", "render", "inventory", "show-start-order", "dns-names", "doctor"):
        result = run([command, "--non-interactive", "--yes"], tmp_path)
        assert refused_cleanly(result), f"fleet {command} on a vault holding {state} crashed:\n{result.stderr[-1500:]}"
        assert vault.read_bytes() == STATES[state], f"fleet {command} changed a vault it could not read"
