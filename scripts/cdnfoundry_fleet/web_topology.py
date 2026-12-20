"""HTML for the Topology page of Fleet web. Pure functions: the review in, markup out."""
from __future__ import annotations

import html
from typing import Any

from . import web_inventory as wv


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def node_links(names: list[str]) -> str:
    return ", ".join(f'<a href="/nodes/{esc(n)}">{esc(n)}</a>' for n in names) or "no node"


def summary(result: dict[str, Any]) -> str:
    findings = result["findings"]
    errors = sum(1 for f in findings if f["severity"] == "error")
    cells = [(str(len(findings)), "Findings"), (str(errors), "Errors"), (str(len(findings) - errors), "Warnings"), (str(len(result["skipped"])), "Rules not checked")]
    return '<div class="kpis">' + "".join(f"<div><b>{esc(v)}</b><span>{esc(k)}</span></div>" for v, k in cells) + "</div>"


def findings_list(findings: list[dict[str, Any]]) -> str:
    items = []
    for f in findings:
        kind, word = ("bad", "Error") if f["severity"] == "error" else ("warn", "Warning")
        command = f'<pre class="log" tabindex="0" aria-label="Command for {esc(f["rule"])}">{esc(f["command"])}</pre>' if f["command"] else ""
        items.append(f'<li data-rule="{esc(f["rule"])}"><span>{wv.state_word(kind, word)} <span class="rule">{esc(f["rule"])}</span> on {node_links(f["nodes"])}</span>'
                     f'<span>{esc(f["message"])}</span><span class="hint">Fix: {esc(f["fix"])}</span>{command}</li>')
    return '<ul class="findings">' + "".join(items) + "</ul>"


def next_node(suggestion: dict[str, Any]) -> str:
    rows = [("Role", suggestion["role"]), ("Region", suggestion["region"]), ("Location", suggestion["location"] or "Choose one the fleet does not use yet"),
            ("Closes", ", ".join(suggestion["closes"])), ("Why", suggestion["reason"])]
    commands = suggestion["command"] + (f"\n{suggestion['then']}" if suggestion["then"] else "")
    return (wv.facts(rows) + '<p class="hint">Run these on the computer where you run Fleet, with the host\'s address in place of the placeholder. Fleet changes nothing until you do.</p>'
            f'<pre class="log" tabindex="0" aria-label="Commands to add the next node">{esc(commands)}</pre>')


def skipped_list(skipped: list[dict[str, str]]) -> str:
    return '<ul class="attention">' + "".join(f'<li>{wv.state_word("warn", s["rule"])} {esc(s["reason"])}</li>' for s in skipped) + "</ul>"


def addresses_table(addresses: list[dict[str, Any]], table: Any) -> str:
    rows = [[esc(a["address"]), node_links(a["nodes"]), esc(", ".join(a["locations"]) or "-"), esc(len(a["nodes"]))] for a in addresses]
    return table(["Shared address", "Served by", "Locations", "Nodes"], rows, numeric={3}, label="Shared nameserver addresses")


def install_table(paths: list[dict[str, Any]], table: Any) -> str:
    rows = [[esc(p["role"]), esc("node add" if p["via_node_add"] else "Its own commands"), "<code>" + esc(" then ".join(p["steps"])) + "</code>" + (f"<br>then <code>{esc(p['then'])}</code>" if p["then"] else ""), esc(p["why"])] for p in paths]
    return table(["Role", "Installed with", "Steps", "Notes"], rows, label="How each role is installed").replace('class="tablewrap"', 'class="tablewrap roomy"', 1)
