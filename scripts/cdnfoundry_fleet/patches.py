"""Security patches of the running release: find, verify, install, and the unattended schedule.

The CLI (`patches`) and the Security patches page of Fleet web call these functions. Trust comes only from the release
checks in `release_trust` and the patch content rule in `patch_policy`, run by this Fleet on the git history. The daily
status feed is information: it can say a check is overdue or a series is blocked, never that a release is safe.

Unattended mode is off by default. When the operator turns it on, a systemd timer (or a printed cron line) runs
`patches auto run` once a day at the start of the maintenance window. It installs only a verified security patch of the
running series, never a normal release, takes the Fleet lock so it never overlaps a manual action, and pauses itself
after a failed install until the operator resumes it.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import monitor, patch_policy, release_trust as trust
from .common import FleetError, ValidationError, atomic_json, utc_now

STATUS_SCHEMA = 1
STATUS_RESULTS = {"no-fix", "fix-available", "not-fully-checked", "blocked", "blocked-fixes", "published", "publish-failed"}
STATUS_URL = f"https://api.github.com/repos/{trust.REPOSITORY}/contents/status.json?ref=autopatch/status"
STALE_AFTER = dt.timedelta(days=3)
CONFIG = "patches.json"
WINDOW = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
UNIT = "cdnfoundry-fleet-patches"
MAX_RUNS = 20


class LockHeld(FleetError):
    pass


def status_problems(document: Any) -> list[str]:
    """Problems with a status.json document. A document with any is shown as unreadable, never trusted."""
    if not isinstance(document, dict):
        return ["the status feed is not a JSON object"]
    problems = []
    if document.get("schema_version") != STATUS_SCHEMA:
        problems.append("schema_version must be 1")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(document.get("run_at", ""))):
        problems.append("run_at must be an RFC 3339 UTC time")
    if document.get("result") not in STATUS_RESULTS:
        problems.append("result is not a known result")
    for key in ("latest_release", "latest_patch"):
        value = document.get(key)
        if value is not None and (not isinstance(value, dict) or trust.stable_version(str(value.get("tag", ""))) is None):
            problems.append(f"{key}.tag must be a stable tag")
    for key in ("fixes", "blocked", "excepted"):
        if not isinstance(document.get(key), list) or not all(isinstance(i, dict) for i in document[key]):
            problems.append(f"{key} must be a list of objects")
    if not isinstance(document.get("sources"), dict):
        problems.append("sources must be an object")
    if not isinstance(document.get("superseded"), list):
        problems.append("superseded must be a list")
    return problems


def read_status(get: Callable[[str, str], bytes] = trust.github_get) -> dict[str, Any]:
    """The daily status feed, or a document that says why it cannot be shown."""
    try:
        document = json.loads(get(STATUS_URL, "application/vnd.github.raw+json"))
    except FileNotFoundError:
        return {"unavailable": "The status feed does not exist yet; the daily run has not published one"}
    except (ValidationError, ValueError) as exc:
        return {"unavailable": f"The status feed cannot be read: {str(exc)[:200]}"}
    problems = status_problems(document)
    return {"unavailable": "The status feed is malformed: " + "; ".join(problems)} if problems else document


def stale(status: dict[str, Any], now: dt.datetime) -> bool:
    if "run_at" not in status:
        return True
    ran = dt.datetime.strptime(status["run_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return now - ran > STALE_AFTER


# -- configuration and history in the vault ---------------------------------------------------------------------------

def load_config(work: Path) -> dict[str, Any]:
    path = work / "releases" / CONFIG
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {"auto": False, "window": None, "paused": None, "passphrase_file": None, "runs": [], **config}


def save_config(work: Path, config: dict[str, Any]) -> None:
    (work / "releases").mkdir(parents=True, exist_ok=True, mode=0o700)
    config["runs"] = config.get("runs", [])[-MAX_RUNS:]
    atomic_json(work / "releases" / CONFIG, config, 0o600)


def record_run(work: Path, entry: dict[str, Any]) -> None:
    config = load_config(work)
    config["runs"] = [*config["runs"], {"at": utc_now(), **entry}]
    save_config(work, config)


def parse_window(text: str) -> tuple[dt.time, dt.time]:
    found = WINDOW.match(text.strip())
    if not found:
        raise ValidationError("Give the maintenance window as HH:MM-HH:MM in the Fleet machine's local time, for example 02:00-04:00")
    start, end = dt.time(int(found.group(1)), int(found.group(2))), dt.time(int(found.group(3)), int(found.group(4)))
    if start == end:
        raise ValidationError("The maintenance window must not be empty")
    return start, end


def in_window(window: str, now: dt.datetime) -> bool:
    start, end = parse_window(window)
    moment = now.time()
    return start <= moment < end if start < end else moment >= start or moment < end


@contextmanager
def fleet_lock(vault_path: Path) -> Iterator[None]:
    """One Fleet action at a time across processes: the CLI, Fleet web, and the unattended run take the same lock."""
    path = Path(str(vault_path) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockHeld("Another Fleet action is running (the Fleet lock is held); try again when it has finished") from exc
        yield
    finally:
        os.close(handle)


# -- finding and verifying a patch --------------------------------------------------------------------------------------------

def _git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise ValidationError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout.strip()


def fetch_tags(repo: Path) -> None:
    result = subprocess.run(["git", "-C", str(repo), "fetch", "--quiet", "--force", "--tags", "origin"], capture_output=True, text=True, check=False, timeout=120)
    if result.returncode != 0:
        raise ValidationError(f"Cannot fetch release tags from origin: {(result.stderr or result.stdout).strip()[:200]}")


def stable_tags(repo: Path) -> list[str]:
    tags = [t for t in _git(repo, "tag", "--list", "v*").split() if trust.stable_version(t)]
    return sorted(tags, key=lambda t: trust.stable_version(t))  # type: ignore[arg-type, return-value]


@dataclass
class PatchCheck:
    running: str
    patch: str | None = None
    chain: list[str] = field(default_factory=list)
    fixes: list[dict[str, Any]] = field(default_factory=list)
    checks: dict[str, tuple[bool, str]] = field(default_factory=dict)
    refused: str | None = None
    newer_release: str | None = None
    status: dict[str, Any] = field(default_factory=dict)
    superseded: bool = False
    blocked: str | None = None
    stale: bool = False
    env_images: dict[str, str] = field(default_factory=dict)

    @property
    def installable(self) -> bool:
        return self.patch is not None and self.refused is None and all(ok for ok, _ in self.checks.values())

    def as_dict(self) -> dict[str, Any]:
        return {"running": self.running, "patch": self.patch, "chain": self.chain, "fixes": self.fixes, "installable": self.installable,
                "checks": {k: {"ok": ok, "detail": detail} for k, (ok, detail) in self.checks.items()}, "refused": self.refused,
                "newer_release": self.newer_release, "superseded": self.superseded, "blocked": self.blocked, "stale": self.stale,
                "env_images": self.env_images,
                "status": {k: self.status.get(k) for k in ("run_at", "result", "unavailable") if k in self.status}}


def check(repo: Path, running: str, *, verify: Callable[..., trust.PublishedRelease], signers: Path | None, status: dict[str, Any],
          now: dt.datetime, fetch: bool = True) -> PatchCheck:
    """Is there a security patch of the running release, and does it pass every check this Fleet can make?"""
    running_version = trust.stable_version(running)
    if running_version is None:
        raise ValidationError(f"The fleet runs {running}, which is not a stable release; security patches follow stable releases only")
    if fetch:
        fetch_tags(repo)
    result = PatchCheck(running, status=status, stale="unavailable" in status or stale(status, now))
    tags = stable_tags(repo)
    later = [t for t in tags if trust.stable_version(t) > running_version]  # type: ignore[operator]
    series = [t for t in later if trust.stable_version(t)[:2] == running_version[:2]]  # type: ignore[index]
    patches = [t for t in series if trust.security_patch_record(repo, t) is not None]
    others = [t for t in later if t not in patches]
    result.newer_release = others[-1] if others else None
    latest = (status.get("latest_release") or {}).get("tag")
    if latest and trust.stable_version(latest) and trust.stable_version(latest)[:2] != running_version[:2]:  # type: ignore[index]
        result.superseded = True
    if status.get("result") == "blocked" and status.get("blocked"):
        result.blocked = str(status["blocked"][0].get("reason", ""))[:300]
    if not patches:
        return result
    result.patch = patches[-1]
    # Each patch names its base; the chain from the running release to the newest patch must be unbroken.
    chain, base = [], running
    for tag in patches:
        record = trust.security_patch_record(repo, tag) or {}
        if record.get("base") == base:
            chain.append(tag)
            base = tag
    result.chain = chain
    if not chain or chain[-1] != result.patch:
        result.refused = f"{result.patch} does not build on {running} through a chain of security patches"
        return result
    try:
        signers_ok = True
        for tag in chain:
            published = verify(repo, tag, signers, require_checkout=False)
            if published.kind != "security-patch":
                raise ValidationError(f"{tag} is not signed as a security patch")
            result.fixes += published.fixes
            result.env_images = published.env_images
        result.checks["signed"] = (signers_ok, "Signed by the project")
        result.checks["built"] = (True, "Built by CDNFoundry CI")
    except ValidationError as exc:
        result.checks["signed"] = (False, str(exc)[:300])
        result.refused = str(exc)[:300]
        return result
    previous = running
    for tag in chain:
        report = patch_policy.check(repo, previous, f"refs/tags/{tag}", tag)
        if not report.ok:
            result.refused = f"{tag} changes more than a security patch may: " + "; ".join(report.violations)[:400]
            result.checks["content"] = (False, result.refused)
            return result
        previous = tag
    result.checks["content"] = (True, "Only dependencies, image digests, and release notes change")
    result.checks["database"] = (True, "No database change")
    result.checks["config"] = (True, "No config change")
    return result


# -- installing --------------------------------------------------------------------------------------------------------------------

def healthy(engine: Any) -> tuple[bool, str]:
    probes = engine.probe_nodes()
    bad = {name: monitor.summarize(sample)["state"] for name, sample in probes.items() if monitor.summarize(sample)["state"] != "online"}
    return (not bad, "Every host is online" if not bad else "Not every host is healthy: " + ", ".join(f"{n} {s}" for n, s in sorted(bad.items())))


def install(engine: Any, found: PatchCheck, *, log: Callable[[str], None]) -> dict[str, Any]:
    """Check out the patch, upgrade one host at a time with the existing health gates, and go back to the previous tag on failure."""
    repo = engine.repo_root
    if not found.installable:
        raise ValidationError(found.refused or "There is no verified security patch to install")
    if _git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise ValidationError("The Fleet checkout has local changes; commit or discard them before installing a patch")
    ok, detail = healthy(engine)
    if not ok:
        raise ValidationError(f"{detail}. Fix the fleet before installing a patch")
    previous = _git(repo, "rev-parse", "HEAD")
    tag = found.patch
    assert tag is not None
    _git(repo, "checkout", "--quiet", f"refs/tags/{tag}")
    try:
        document = engine.automatic_release(tag)
        log(f"Installing {tag} over {found.running}; the first host in the plan is the canary and every host must pass its health gate")
        outcome = engine.upgrade(document, log=log)
    except BaseException as exc:
        _git(repo, "checkout", "--quiet", previous, check=False)
        engine.events.append({"kind": "security-patch", "release": tag, "result": "failed", "detail": str(exc)[:300]})
        raise
    if not outcome.ok:
        _git(repo, "checkout", "--quiet", previous, check=False)
        detail = f"{outcome.failed or 'The upgrade'} failed: {outcome.detail}"[:400]
        engine.events.append({"kind": "security-patch", "release": tag, "result": "rolled-back", "detail": detail, "rolled_back": outcome.rolled_back})
        return {"release": tag, "result": "rolled-back", "detail": detail, "rolled_back": outcome.rolled_back}
    engine.events.append({"kind": "security-patch", "release": tag, "result": "installed", "fixes": [f.get("id") for f in found.fixes]})
    return {"release": tag, "result": "installed", "detail": f"Installed {tag}", "fixes": [f.get("id") for f in found.fixes]}


# -- the unattended schedule ------------------------------------------------------------------------------------------------------

def unit_files(fleet_command: list[str], vault: Path, repo: Path, passphrase_file: Path, window: str) -> dict[str, str]:
    start, _end = parse_window(window)
    command = " ".join(_quote(part) for part in [*fleet_command, "patches", "auto", "run", "--vault", str(vault), "--repo-root", str(repo), "--yes"])
    return {
        f"{UNIT}.service": ("[Unit]\nDescription=CDNFoundry Fleet automatic security patches\nAfter=network-online.target\n\n[Service]\nType=oneshot\n"
                            f"Environment=CDNF_FLEET_PASSPHRASE_FILE={passphrase_file}\nWorkingDirectory={repo}\nExecStart={command}\n"),
        f"{UNIT}.timer": (f"[Unit]\nDescription=Run CDNFoundry Fleet automatic security patches daily at {start:%H:%M}\n\n[Timer]\n"
                          f"OnCalendar=*-*-* {start:%H:%M}:00\nPersistent=false\n\n[Install]\nWantedBy=timers.target\n"),
    }


def cron_line(fleet_command: list[str], vault: Path, repo: Path, passphrase_file: Path, window: str) -> str:
    start, _end = parse_window(window)
    command = " ".join(_quote(part) for part in [*fleet_command, "patches", "auto", "run", "--vault", str(vault), "--repo-root", str(repo), "--yes"])
    return f"{start.minute} {start.hour} * * * cd {_quote(str(repo))} && CDNF_FLEET_PASSPHRASE_FILE={_quote(str(passphrase_file))} {command}"


def _quote(text: str) -> str:
    import shlex

    return shlex.quote(text)


class Schedule:
    """The systemd user timer, or the cron line to add where systemd is missing."""

    def __init__(self, unit_dir: Path | None = None, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> None:
        self.unit_dir = unit_dir or Path.home() / ".config" / "systemd" / "user"
        self.run = run

    def available(self) -> bool:
        return shutil.which("systemctl") is not None or self.run is not subprocess.run

    def install(self, units: dict[str, str]) -> None:
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        for name, text in units.items():
            (self.unit_dir / name).write_text(text, encoding="utf-8")
        for command in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"]):
            result = self.run(command, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                raise ValidationError(f"{' '.join(command)} failed: {(result.stderr or result.stdout).strip()[:200]}")

    def remove(self) -> None:
        if self.available():
            self.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], capture_output=True, text=True, check=False)
        for name in (f"{UNIT}.service", f"{UNIT}.timer"):
            (self.unit_dir / name).unlink(missing_ok=True)

    def state(self) -> str:
        if not (self.unit_dir / f"{UNIT}.timer").exists():
            return "not installed"
        if not self.available():
            return "installed, systemd not available"
        result = self.run(["systemctl", "--user", "is-active", f"{UNIT}.timer"], capture_output=True, text=True, check=False)
        return (result.stdout or "unknown").strip() or "unknown"


def can_sign(work: Path) -> tuple[bool, str]:
    if (work / "releases" / "signing.key").exists() or not (work / "releases" / "trusted.pub").exists():
        return True, ""
    return False, "You pinned your own release key, so Fleet cannot sign a patch release by itself. Automatic security patches are unavailable; install patches with your own signed manifest."


def turn_on(work: Path, window: str, passphrase_file: Path, schedule: Schedule, units: Callable[[str], dict[str, str]], cron: Callable[[str], str]) -> str:
    allowed, reason = can_sign(work)
    if not allowed:
        raise ValidationError(reason)
    parse_window(window)
    if not passphrase_file.is_file():
        raise ValidationError(f"{passphrase_file} does not exist; the timer unlocks the vault with it")
    if passphrase_file.stat().st_mode & 0o077:
        raise ValidationError(f"{passphrase_file} must be readable only by you (chmod 600)")
    config = load_config(work)
    config |= {"auto": True, "window": window, "passphrase_file": str(passphrase_file), "paused": None}
    save_config(work, config)
    if schedule.available():
        schedule.install(units(window))
        return f"Automatic security patches are on. The timer runs daily at {window.split('-')[0]}."
    return "Automatic security patches are on. systemd is not available here; add this line with `crontab -e`:\n" + cron(window)


def turn_off(work: Path, schedule: Schedule) -> str:
    config = load_config(work)
    config |= {"auto": False}
    save_config(work, config)
    schedule.remove()
    return "Automatic security patches are off. The timer is removed; remove any cron line you added."


def resume(work: Path) -> None:
    config = load_config(work)
    config["paused"] = None
    save_config(work, config)


def auto_run(engine: Any, *, now: dt.datetime, find: Callable[[], PatchCheck], log: Callable[[str], None]) -> dict[str, Any]:
    """One unattended run. Returns what happened; every outcome is recorded in the vault's patch history."""
    config = load_config(engine.work)

    def done(result: str, detail: str, **more: Any) -> dict[str, Any]:
        entry = {"mode": "automatic", "result": result, "detail": detail[:400], **more}
        record_run(engine.work, entry)
        engine.events.append({"kind": "security-patch-run", **entry})
        return entry

    if not config["auto"]:
        return done("skipped", "Automatic security patches are off")
    if config["paused"]:
        return done("paused", f"Paused after a failed install: {config['paused']}. Resume it on the Security patches page or with `patches auto resume`")
    allowed, reason = can_sign(engine.work)
    if not allowed:
        return done("unavailable", reason)
    if not in_window(config["window"], now):
        return done("window-closed", f"Outside the maintenance window {config['window']}")
    found = find()
    if found.patch is None:
        return done("no-patch", f"No security patch of {found.running}" + (f"; {found.newer_release} needs a normal upgrade" if found.newer_release else ""))
    if not found.installable:
        return done("refused", found.refused or "The patch did not pass every check", release=found.patch)
    try:
        outcome = install(engine, found, log=log)
    except (ValidationError, FleetError) as exc:
        return done("not-installed", str(exc), release=found.patch)
    if outcome["result"] != "installed":
        config = load_config(engine.work)
        config["paused"] = f"{found.patch} at {utc_now()}: {outcome['detail']}"[:300]
        save_config(engine.work, config)
        return done(outcome["result"], outcome["detail"], release=found.patch)
    return done("installed", outcome["detail"], release=found.patch, fixes=outcome.get("fixes", []))
