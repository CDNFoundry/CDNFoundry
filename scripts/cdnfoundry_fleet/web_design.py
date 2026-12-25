"""HTML for the Design page of Fleet web: questions, comparison, the map of places, and the proposal for a new server.

Pure functions: the data of `DesignOps` in, markup out. Every form posts to the same operations the CLI runs.
"""
from __future__ import annotations

import html
from typing import Any

from . import design, design_templates
from .web_inventory import state_word

STATE_KINDS = {"free": "", "assigned": "warn", "installing": "warn", "in-service": "ok", "skipped": ""}
SURVIVE_WORDS = {"host": "One host", "location": "One location", "provider": "One provider"}


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _field(name: str, label: str, value: Any, placeholder: str, tip: str = "", kind: str = "text", extra: str = "") -> str:
    help_mark = f'<span class="tip"><span>{esc(tip)}</span></span>' if tip else ""
    return f'<label>{esc(label)}<input name="{name}" type="{kind}" value="{esc(value)}" placeholder="{esc(placeholder)}" autocomplete="off" {extra}>{help_mark}</label>'


def questions(answers: dict[str, Any]) -> str:
    """A GET form: comparing changes nothing."""
    goals = "".join(f'<option value="{t["id"]}"{" selected" if t["id"] == answers["goal"] else ""}>{esc(t["title"])}</option>' for t in design_templates.load()["templates"])
    survive = "".join(f'<option value="{k}"{" selected" if k == answers["survive"] else ""}>{esc(v)}</option>' for k, v in SURVIVE_WORDS.items())
    return ('<form class="stack" method="get" action="/design" data-testid="design-questions">'
            f'<label>Goal<select name="goal">{goals}</select></label>'
            + _field("regions", "Regions and cities", answers["regions"], "eu:frankfurt,amsterdam;asia:singapore", "A region, a colon, then its cities. Separate regions with a semicolon.")
            + f'<label>Must survive the loss of<select name="survive">{survive}</select></label>'
            + _field("domains", "Expected domains", answers["domains"], "100", kind="number", extra='min="0"')
            + _field("peak_rps", "Peak requests per second", f'{answers["peak_rps"]:g}', "500", "Used to estimate the number of edge hosts.", kind="number", extra='min="0" step="any"')
            + _field("waf_share", "Share of requests with the WAF on", f'{answers["waf_share"]:g}', "0.5", "0 to 1. Inspection costs more CPU.", kind="number", extra='min="0" max="1" step="any"')
            + _field("dns_qps", "Peak DNS queries per second", f'{answers["dns_qps"]:g}', "1000", kind="number", extra='min="0" step="any"')
            + _field("servers_total", "Servers you will have at most", answers["servers_total"], "0", "0 means no limit. With fewer than the design needs, some hosts get two roles.", kind="number", extra='min="0"')
            + _field("add_hosts", "Edge hosts to add", answers["add_hosts"], "0", "Used by Expand what I have.", kind="number", extra='min="0" max="200"')
            + '<button class="primary">Compare designs</button></form>')


def _roles_table(rows: list[dict[str, Any]], table: Any) -> str:
    """Three columns fit a card, so the size stands under its role and the sources in a box below."""
    body, sources = [], []
    for row in rows:
        hw = row["hardware"]
        size = f"{hw['vcpu']} vCPU, {hw['memory_gb']} GB, {hw['disk_gb']} GB disk" if hw else "As installed"
        body.append([f'{esc(row["title"])}<br><span class="hint">{esc(size)}</span>', str(row["needed"]), str(row["total"])])
        sources.append(f'<li><b>{esc(row["title"])}.</b> {esc(row["source"])}</li>')
    return (table(["Role", "Needed", "With optional"], body, numeric={1, 2}, label="Servers of each role").replace('class="tablewrap"', 'class="tablewrap roomy"', 1)
            + f'<details class="help"><summary>Where the numbers come from</summary><ul>{"".join(sources)}</ul></details>')


def _survival(design_column: dict[str, Any]) -> str:
    out = []
    for key, label in (("host", "Losing one host"), ("location", "Losing one location")):
        rows = "".join(f'<li>{state_word("ok" if r["ok"] else "bad", r["what"] + (": keeps working" if r["ok"] else ": stops"))} <span class="hint">{esc(r["detail"])}</span></li>' for r in design_column[key])
        out.append(f'<h4>{label}</h4><ul class="plain">{rows}</ul>')
    return "".join(out)


def comparison(result: dict[str, Any], table: Any, choose_form: Any) -> str:
    parts = []
    if result["proposed_counts"]:
        parts.append('<p class="hint" data-testid="proposed-counts">The server counts are proposed and not yet confirmed. An estimate is marked as one.</p>')
    columns = []
    for d in result["designs"]:
        tag = "" if d["production"] else f' {state_word("warn", "Not for production")}'
        notes = "".join(f"<li>{esc(n)}</li>" for n in d["not_covered"]) or "<li>Nothing listed.</li>"
        columns.append(f'<section class="design" data-testid="design-{esc(d["template"])}"><h3>{esc(d["title"])}</h3>{tag}<p>{esc(d["for"])}</p>'
                       f'<p><b>{d["needed"]}</b> servers needed, <b>{d["total"]}</b> with the optional places, in {esc(", ".join(d["locations"]) or "locations you name later")}.</p>'
                       + _roles_table(d["roles"], table) + _survival(d) + f'<h4>Not covered</h4><ul>{notes}</ul>' + choose_form(d) + "</section>")
    parts.append(f'<div class="designs">{"".join(columns)}</div>')
    if result["refused"]:
        parts.append('<ul class="attention">' + "".join(f"<li><b>{esc(r['title'])}.</b> {esc(r['reason'])}</li>" for r in result["refused"]) + "</ul>")
    return "".join(parts)


def stages(found: dict[str, Any]) -> str:
    rows = []
    for stage in found["stages"]:
        current = stage["stage"] == found["current_stage"]
        done = not stage["missing"]
        word = state_word("ok", "Complete") if done else state_word("warn", "Now") if current else state_word("", "Later")
        missing = f'<span class="hint">Still missing: {esc(", ".join(stage["missing"]))}.</span>' if stage["missing"] else ""
        works = "Works then: " + esc(" ".join(stage["can"])) if stage["can"] else "Nothing works yet."
        rows.append(f'<li data-testid="stage-{stage["stage"]}">{word} <b>Stage {stage["stage"]}: {esc(stage["title"])}</b> '
                    f'<span>{stage["in_service"]} of {stage["places"]} in service. {works}</span>{missing}</li>')
    return '<ol class="roadmap">' + "".join(rows) + "</ol>"


def places_map(found: dict[str, Any], action_form: Any) -> str:
    """Every place by location, so free and filled ones are seen side by side. Each card says its state in words."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for place in found["places"]:
        groups.setdefault(place["location"] or "", []).append(place)
    columns = []
    for location, places in groups.items():
        cards = []
        for p in places:
            hw = p["hardware"]
            size = f"{hw['vcpu']} vCPU, {hw['memory_gb']} GB" if hw else "As installed"
            extra = "" if p["need"] == "needed" else " Optional."
            filled = f'<a href="/nodes/{esc(p["node"])}">{esc(p["node"])}</a>' if p["node"] else '<span class="hint">No server yet</span>'
            commands = f'<pre class="log" tabindex="0" aria-label="Commands to install {esc(p["node"])}">{esc(chr(10).join(p["commands"]))}</pre>' if p["commands"] else ""
            if p["node"]:
                button = ""
            elif p["state"] == "skipped":
                button = action_form("/design/skip", "Take back", inline=True, fields=f'<input type="hidden" name="place" value="{esc(p["id"])}"><input type="hidden" name="undo" value="1">')
            else:
                button = action_form("/design/skip", "Skip", inline=True, fields=f'<input type="hidden" name="place" value="{esc(p["id"])}">')
            button = button.replace("<button", f'<button aria-describedby="place-{esc(p["id"])}-name"', 1)
            cards.append(f'<li class="place" data-state="{p["state"]}" data-testid="place-{esc(p["id"])}"><span>{state_word(STATE_KINDS[p["state"]], design.STATE_WORDS[p["state"]])} '
                         f'<b>{esc(design.place_title(p))}</b></span><code id="place-{esc(p["id"])}-name">{esc(p["id"])}</code><span class="hint">Stage {p["stage"]}. {esc(size)}.{extra}</span>'
                         f'<span>{filled}</span>{commands}{button}</li>')
        filled_count = sum(1 for p in places if p["node"])
        columns.append(f'<section><h3>{esc(location or "A new location")} <span class="hint">{filled_count} of {len(places)} filled</span></h3><ul class="places">{"".join(cards)}</ul></section>')
    return f'<div class="place-map" data-testid="place-map">{"".join(columns)}</div>'


def server_form(csrf: str) -> str:
    fields = (_field("name", "Node name", "", "edge-fra-1", "The name the node gets in Fleet.", extra=r'required pattern="[a-z0-9\-]+"')
              + _field("address", "Public IPv4 address", "", "203.0.113.21", extra="required")
              + _field("location", "Location", "", "frankfurt", "The city or site that holds the server.")
              + _field("region", "Region", "", "eu")
              + _field("provider", "Provider", "", "example-cloud", "Optional. Who owns the server or its network.")
              + _field("ssh_user", "SSH user", "root", "root", "Fleet reads the hardware with this login. Add the Fleet key to the server first.", extra="required")
              + _field("ssh_port", "SSH port", 22, "22", kind="number", extra='min="1" max="65535" required')
              + '<label class="check"><input type="checkbox" name="read" value="1" checked> Read its hardware and save its login over SSH</label>'
              + _field("cores", "CPU cores", "", "Read over SSH", "Only when Fleet cannot read them.", kind="number", extra='min="1"')
              + _field("memory_gb", "Memory in GB", "", "Read over SSH", "Only when Fleet cannot read it.", kind="number", extra='min="1"'))
    return (f'<form class="stack" method="post" action="/design/propose" data-testid="design-propose"><input type="hidden" name="csrf" value="{esc(csrf)}">{fields}'
            '<button class="primary">Propose a place</button></form>')


def proposal(result: dict[str, Any], places: list[dict[str, Any]], form: dict[str, str], action_form: Any) -> str:
    parts = []
    if result["note"]:
        parts.append(f'<p class="flash" role="status">{esc(result["note"])}</p>')
    if result["place"] is None:
        return "".join(parts) + f'<p class="empty">{esc(result["reason"])}</p><p><a href="/design">Back to the design</a></p>'
    parts.append(f'<div class="resume" data-testid="proposal"><h2>Best place: <code>{esc(result["place"])}</code></h2><p>{esc(result["reason"])}</p></div>')
    if result["warnings"]:
        parts.append('<ul class="attention" data-testid="proposal-warnings">' + "".join(f"<li>{state_word('warn', 'Warning')} {esc(w)}</li>" for w in result["warnings"]) + "</ul>")
    free = [p for p in places if not p["node"] and not p["skipped"]]
    options = "".join(f'<option value="{esc(p["id"])}"{" selected" if p["id"] == result["place"] else ""}>{esc(p["id"])}: {esc(design.place_title(p))}, stage {p["stage"]}{"" if p["need"] == "needed" else ", optional"}</option>' for p in free)
    # A login is saved only for a server Fleet was asked to reach; saving it pins the host key, which needs the server to answer.
    login = ("ssh_user", "ssh_port") if form.get("read") else ()
    hidden = "".join(f'<input type="hidden" name="{key}" value="{esc(form.get(key, ""))}">' for key in ("name", "address", "location", "region", "provider", *login))
    facts = result["server"]
    hidden += "".join(f'<input type="hidden" name="{field}" value="{esc(facts.get(key) or "")}">' for field, key in (("cores", "cpu_cores"), ("memory_gb", "memory_gb")))
    fields = (f'{hidden}<label>Place<select name="place">{options}</select></label>'
              + _field("private_address", "Private address", "", "10.20.0.11", "Application, database, and ClickHouse servers without the private network.")
              + _field("public_ipv6", "Public IPv6 address", "", "2001:db8::21", "Optional."))
    saved = "saves its SSH login" if login else "saves no SSH login: give it one on the Deploy or Nodes page before the install"
    parts.append(f"<h2>Put the server there</h2><p>This adds the node to the plan and {saved}. Nothing is installed until you run the install step.</p>")
    parts.append(action_form("/design/assign", "Add to this place", primary=True, fields=fields))
    others = [r for r in result["ranked"] if r["id"] != result["place"]][:6]
    if others:
        parts.append("<h2>Other free places</h2><ul>" + "".join(f"<li><code>{esc(r['id'])}</code> {esc(r['title'])}, stage {r['stage']}{', too small for it' if r['too_small'] else ''}</li>" for r in others) + "</ul>")
    parts.append('<p><a href="/design">Back to the design</a></p>')
    return "".join(parts)
