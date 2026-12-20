"""The security patch sections of the Fleet web Security page: the patch of the running release, its checks, and the unattended schedule."""
from __future__ import annotations

import html
from typing import Any, Callable

from . import patches as sp

CHECK_LABELS = {"signed": "Signed by the project", "built": "Built by CDNFoundry CI", "content": "Only dependencies and image digests change",
                "database": "No database change", "config": "No configuration change"}
RUN_LABELS = {"skipped": "Off", "paused": "Paused", "unavailable": "Unavailable", "window-closed": "Outside the window", "no-patch": "No patch",
              "refused": "Refused", "not-installed": "Not installed", "rolled-back": "Rolled back", "installed": "Installed", "failed": "Failed"}
RUN_KIND = {"installed": "ok", "no-patch": "ok", "skipped": "warn", "window-closed": "warn", "paused": "warn", "unavailable": "warn",
            "refused": "bad", "not-installed": "bad", "rolled-back": "bad", "failed": "bad"}
SEVERITY = {"CRITICAL": "Critical", "HIGH": "High", "MODERATE": "Moderate", "MEDIUM": "Medium", "LOW": "Low"}
ADVISORY_HOSTS = ("https://github.com/advisories/", "https://osv.dev/", "https://avd.aquasec.com/", "https://nvd.nist.gov/")


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def state_word(kind: str, label: str) -> str:
    return f'<span class="state {kind}">{esc(label)}</span>'


def attention(found: sp.PatchCheck | None, config: dict[str, Any], available: bool, reason: str) -> list[tuple[str, str]]:
    """Only the problems, each with what to do. An empty list hides the box."""
    items: list[tuple[str, str]] = []
    if found is not None:
        if "unavailable" in found.status:
            items.append(("warn", f"{found.status['unavailable']}. Fleet still checks every patch itself."))
        elif found.stale:
            items.append(("warn", f"The daily patch check has not run since {found.status.get('run_at', 'an unknown time')}. Fleet still checks every patch itself."))
        if found.blocked:
            items.append(("bad", f"Security patches for this release are blocked: {found.blocked}"))
        if found.superseded or found.newer_release:
            newer = found.newer_release or (found.status.get("latest_release") or {}).get("tag", "a newer release")
            items.append(("warn", f"{newer} is out. Only the latest release gets security patches; upgrade on the Upgrade page."))
        if found.refused:
            items.append(("bad", f"Fleet refused {found.patch or 'the patch'}: {found.refused}"))
    if config.get("paused"):
        items.append(("bad", f"Automatic security patches are paused after a failed install ({config['paused']}). Resume them below when the fleet is healthy."))
    if config.get("auto") and not available:
        items.append(("bad", reason))
    return items


def advisory_link(fix: dict[str, Any]) -> str:
    url = str(fix.get("url") or "")
    ident = esc(fix.get("id", ""))
    return f'<a href="{esc(url)}" rel="noreferrer">{ident}</a>' if url.startswith(ADVISORY_HOSTS) else ident


def fixes_table(fixes: list[dict[str, Any]], table: Callable[..., str]) -> str:
    rows = [[advisory_link(f), esc(f.get("package", "")), esc(short(f.get("from")) if "@sha256:" in str(f.get("from")) else f.get("from", "")),
             esc(short(f.get("to")) if "@sha256:" in str(f.get("to")) else f.get("to", "")),
             esc(SEVERITY.get(str(f.get("severity", "")).upper(), str(f.get("severity") or "Not rated")))] for f in fixes]
    return table(["Advisory", "Package or image", "Shipped", "Fixed", "Severity"], rows, label="Fixes in the patch")


def checks_list(found: sp.PatchCheck) -> str:
    items = []
    for key, label in CHECK_LABELS.items():
        if key in found.checks:
            ok, detail = found.checks[key]
            items.append(f'<li>{state_word("ok" if ok else "bad", label if ok else f"{label}: {detail}")}</li>')
    return '<ul class="attention" aria-label="Checks Fleet made">' + "".join(items) + "</ul>" if items else ""


def runs_table(runs: list[dict[str, Any]], table: Callable[..., str]) -> str:
    if not runs:
        return '<p class="empty">No security patch run is recorded yet.</p>'
    rows = [[esc(r.get("at", "")), esc("Automatic" if r.get("mode") == "automatic" else "Manual"),
             state_word(RUN_KIND.get(r.get("result", ""), "warn"), RUN_LABELS.get(r.get("result", ""), str(r.get("result", "")))),
             esc(r.get("release") or "-"), esc(str(r.get("detail") or "")[:200])] for r in reversed(runs[-10:])]
    return table(["Time (UTC)", "Run", "Result", "Release", "Detail"], rows, label="Recent security patch runs")


def patch_section(found: sp.PatchCheck | None, running: str | None, error: str, form: Callable[..., str], table: Callable[..., str]) -> str:
    check = form("/patches/check", "Check for a security patch", primary=found is None or not found.installable, inline=True)
    title = "<h2>Security patch</h2>"
    if error:
        return title + f'<p class="empty" role="alert">The last check failed: {esc(error)}</p><div class="actions">{check}</div>'
    if running is None:
        return title + '<p class="empty">No release is running yet. Install the platform first; security patches follow the running release.</p>'
    if found is None:
        return title + ('<p class="empty">Fleet has not checked for a security patch since it started. The check reads the release tags and verifies any patch '
                f'of {esc(running)} it finds. It changes nothing.</p><div class="actions">{check}</div>')
    if found.patch is None:
        return title + f'<p class="attention">No security patch of {esc(found.running)} is published.</p><div class="actions">{check}</div>'
    head = f"<h2>Security patch {esc(found.patch)}</h2>"
    chain = f'<p class="hint">Includes {esc(", ".join(found.chain))}.</p>' if len(found.chain) > 1 else ""
    install = (form("/patches/plan", f"Show the plan for {found.patch}", primary=True, inline=True,
                    fields=f'<input type="hidden" name="patch" value="{esc(found.patch)}">') if found.installable else "")
    return head + chain + fixes_table(found.fixes, table) + "<h3>Checks</h3>" + checks_list(found) + f'<div class="actions">{install}{check}</div>'


def automatic_section(config: dict[str, Any], timer: str, available: bool, reason: str, form: Callable[..., str], table: Callable[..., str]) -> str:
    runs = "<h3>Recent runs</h3>" + runs_table(config.get("runs", []), table)
    if not available:
        return f'<p class="empty">{esc(reason)}</p>' + runs
    if not config.get("auto"):
        fields = ('<label>Maintenance window<input name="window" required autocomplete="off" pattern="([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]" placeholder="02:00-04:00">'
                  '<span class="tip"><span>HH:MM-HH:MM in this machine\'s local time. The timer starts at the beginning of the window.</span></span></label>'
                  '<label>Vault passphrase file<input name="passphrase_file" required autocomplete="off" placeholder="/home/operator/.config/cdnfoundry/fleet-passphrase">'
                  '<span class="tip"><span>A file only you can read (chmod 600). The timer unlocks the vault with it.</span></span></label>')
        return ('<p>Off. When on, Fleet installs a verified security patch of the running release once a day inside the window, never a normal release.</p>'
                + form("/patches/auto/on", "Turn on automatic security patches", fields=fields) + runs)
    state = state_word("bad", "Paused") if config.get("paused") else state_word("ok", "On")
    facts = ('<dl class="facts">' + f"<div><dt>State</dt><dd>{state}</dd></div><div><dt>Window</dt><dd>{esc(config.get('window') or '-')}</dd></div>"
             f"<div><dt>Timer</dt><dd>{esc(timer.capitalize())}</dd></div></dl>")
    buttons = (form("/patches/auto/resume", "Resume", primary=True, inline=True) if config.get("paused") else "") + form("/patches/auto/off", "Turn off", inline=True)
    return facts + f'<div class="actions">{buttons}</div>' + runs


def plan_body(found: sp.PatchCheck, current: dict[str, Any], order: list[str], form: Callable[..., str]) -> str:
    running = current.get("env_images", {})
    changes = [(name, running.get(name), image) for name, image in sorted(found.env_images.items()) if running.get(name) != image]
    items = "".join(f'<li>{esc(name)}: <code>{esc(short(old))}</code> to <code>{esc(short(new))}</code></li>' for name, old, new in changes)
    hosts = "".join(f"<li>{esc(name)}</li>" for name in order)
    return (f"<p>Installs <b>{esc(found.patch)}</b> over <b>{esc(found.running)}</b>: {len(found.fixes)} fix(es), no database change, no configuration change.</p>"
            + "<h2>Images that change</h2>" + (f"<ul>{items}</ul>" if items else '<p class="empty">No image changes; only the release record moves.</p>')
            + "<h2>Order</h2><p>One host at a time. The first host is the canary, every host must pass its health gate, and a failed host is rolled back. "
              "Hosts whose images do not change are skipped.</p>" + f"<ol>{hosts}</ol>"
            + form("/patches/install", f"Install {found.patch}", primary=True, fields=f'<input type="hidden" name="patch" value="{esc(found.patch)}">'))


def short(image: str | None) -> str:
    if not image:
        return "none"
    name, _, digest = image.partition("@sha256:")
    return f"{name.rsplit('/', 1)[-1]}@{digest[:12]}" if digest else image
