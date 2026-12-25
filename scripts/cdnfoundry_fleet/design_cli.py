"""`topology suggest|choose|status|propose|assign|skip`: the design commands of the Fleet CLI. `review` stays in `cli`."""
from __future__ import annotations

import argparse
import json
from typing import Any, Callable

from . import design, design_templates, topology
from .common import ValidationError

ACTIONS = ("review", "suggest", "choose", "status", "propose", "assign", "skip")
READ_ONLY = frozenset({"review", "suggest", "status", "propose"})
ANSWER_OPTIONS = ("regions", "survive", "domains", "peak_rps", "waf_share", "dns_qps", "servers_total", "add_hosts")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("topology_action", choices=list(ACTIONS), help=(
        "review lists each rule the design breaks, the change that fixes it, and the next node to add; suggest compares up to three designs; "
        "choose saves one as a list of places; status shows the places and stages; propose names the best free place for a server; "
        "assign puts a server in a place; skip leaves a place out. Only assign adds to the plan, and none installs anything"))
    parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    parser.add_argument("--offline", action="store_true", help="review: do not read the control plane; skip the rules that need its nameserver addresses")
    ids = [t["id"] for t in design_templates.load()["templates"]]
    parser.add_argument("--design", choices=ids, help="suggest, choose: the design to compare first or to choose (default: small)")
    parser.add_argument("--regions", help="suggest, choose: regions and cities, for example eu:frankfurt,amsterdam;asia:singapore")
    parser.add_argument("--survive", choices=list(design.SURVIVE), help="suggest, choose: the failure the platform must survive (default: location)")
    parser.add_argument("--domains", type=int, help="suggest, choose: expected number of domains (default: 100)")
    parser.add_argument("--peak-rps", type=float, help="suggest, choose: peak requests per second (default: 500)")
    parser.add_argument("--waf-share", type=float, help="suggest, choose: share of requests with the WAF on, 0 to 1 (default: 0.5)")
    parser.add_argument("--dns-qps", type=float, help="suggest, choose: peak DNS queries per second (default: 1000)")
    parser.add_argument("--servers-total", type=int, help="suggest, choose: servers you will have at most; with fewer than the design needs, some share a host (default: no limit)")
    parser.add_argument("--add-hosts", type=int, help="suggest, choose: with --design expand, edge hosts to add")
    parser.add_argument("--remove", action="store_true", help="choose: forget the design and its free places; installed nodes are not touched")
    parser.add_argument("--place", help="assign, skip: the place, as `topology status` names it")
    parser.add_argument("--undo", action="store_true", help="skip: take a skipped place back")
    parser.add_argument("--node", help="propose, assign: the node name (a name not in the plan adds it)")
    parser.add_argument("--address", help="propose: the address of a server that is not in the plan, to read its hardware over SSH")
    parser.add_argument("--public-ipv4", help="assign: the public IPv4 address of a new server")
    parser.add_argument("--public-ipv6", help="assign: the public IPv6 address of a new server")
    parser.add_argument("--region", help="propose, assign: the region of the server")
    parser.add_argument("--location", help="propose, assign: the city or site of the server")
    parser.add_argument("--provider", help="propose, assign: who owns the server or its network")
    parser.add_argument("--private-address", help="assign: the private address of an application, database, or ClickHouse server")
    parser.add_argument("--cores", type=int, help="propose, assign: CPU cores, when Fleet cannot read them")
    parser.add_argument("--memory-gb", type=int, help="propose, assign: memory in GB, when Fleet cannot read it")
    parser.add_argument("--ssh-user", help="propose, assign: SSH user (assign saves the login and pins the host key when given)")
    parser.add_argument("--ssh-port", type=int, help="propose, assign: SSH port (default 22)")


def answers_of(args: argparse.Namespace) -> dict[str, Any]:
    answers = {key: getattr(args, key) for key in ANSWER_OPTIONS if getattr(args, key) is not None}
    if args.design:
        answers["goal"] = args.design
    return answers


def server_of(args: argparse.Namespace) -> dict[str, Any]:
    keys = ("address", "public_ipv4", "public_ipv6", "region", "location", "provider", "private_address", "ssh_user", "ssh_port")
    server = {key: getattr(args, key) for key in keys if getattr(args, key) is not None}
    if args.cores:
        server["cpu_cores"] = args.cores
    if args.memory_gb:
        server["memory_gb"] = args.memory_gb
    return server


def run(args: argparse.Namespace, engine: Any, confirm: Callable[[argparse.Namespace, str], None]) -> int:
    ops = engine.design_ops()
    action = args.topology_action
    if action == "suggest":
        result = ops.suggest(answers_of(args))
        lines = render_suggest(result)
    elif action == "choose" and args.remove:
        confirm(args, "Forget the chosen design and its free places; installed nodes are not touched")
        result = {"removed": ops.remove()}
        lines = ["The design is removed. No node was touched." if result["removed"] else "No design was chosen."]
    elif action == "choose":
        if not args.design:
            raise ValidationError("choose needs --design; `topology suggest` compares them")
        preview = ops.preview(args.design, {**answers_of(args)})
        if preview["replaces"] is not None:
            confirm(args, f"Replace the design {preview['replaces']} with {preview['title']} ({len(preview['changes']['added'])} places added, {len(preview['changes']['removed'])} removed)")
        result = ops.choose(args.design, answers_of(args))
        lines = render_choose(result)
    elif action == "status":
        found = ops.status()
        if found is None:
            raise ValidationError("No design is chosen; run `topology suggest`, then `topology choose --design NAME`")
        result, lines = found, render_status(found)
    elif action == "skip":
        if not args.place:
            raise ValidationError("skip needs --place")
        result = ops.skip(args.place, not args.undo)
        lines = [f"{args.place} is {'skipped' if result['skipped'] else 'free again'}."]
    elif action == "propose":
        server = server_of(args)
        if args.node:
            server["node"] = args.node
        result = ops.propose(server)
        lines = render_proposal(result)
    else:  # assign
        if not (args.place and args.node):
            raise ValidationError("assign needs --place and --node")
        result = ops.assign(args.place, args.node, server_of(args))
        lines = [f"{args.node} fills {args.place}. Nothing is installed yet."] + [f"Warning: {w}" for w in result["warnings"]]
        lines += ["Install it with:"] + [f"  {command}" for command in result["install"]]
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else "\n".join(lines))
    return 0


def _hardware(row: dict[str, Any]) -> str:
    hw = row["hardware"]
    return f"{hw['vcpu']} vCPU, {hw['memory_gb']} GB RAM, {hw['disk_gb']} GB disk" if hw else "as installed"


def render_suggest(result: dict[str, Any]) -> list[str]:
    lines = []
    if result["proposed_counts"]:
        lines.append("Server counts are proposed: they are not yet confirmed. Hardware is the recommended start; an estimate is marked.")
    for d in result["designs"]:
        lines += ["", f"{d['title']} (--design {d['template']}){'' if d['production'] else ': not for production'}", f"  {d['for']}",
                  f"  Servers: {d['needed']} needed, {d['total']} with the optional places. Locations: {', '.join(d['locations']) or 'none named'}."]
        for row in d["roles"]:
            lines.append(f"    {row['needed']}/{row['total']} {row['title']} ({_hardware(row)}). {row['source']}")
        for unit, label in (("host", "one host"), ("location", "one location")):
            lines.append(f"  Losing {label}: " + " ".join(f"{r['what']}: {'yes' if r['ok'] else 'no'}." for r in d[unit]))
        lines += [f"  Not covered: {note}" for note in d["not_covered"]]
    lines += [""] + [f"Not offered: {r['title']}: {r['reason']}" for r in result["refused"]]
    return lines


def render_choose(result: dict[str, Any]) -> list[str]:
    lines = [f"Chose {result['design']}: {result['places']} places (revision {result['revision']}). Nothing was installed, moved, or removed."]
    if result["imported"]:
        lines.append(f"Places already filled from your fleet: {', '.join(result['imported'])}.")
    if result["changes"]:
        lines.append(f"Changed: {len(result['changes']['added'])} places added, {len(result['changes']['removed'])} removed.")
        if result["changes"]["unplaced_nodes"]:
            lines.append(f"These nodes have no place now and keep running: {', '.join(result['changes']['unplaced_nodes'])}.")
    return lines + result["notes"] + ["Next: topology status, then topology propose."]


def render_status(found: dict[str, Any]) -> list[str]:
    lines = [f"{found['title']} (revision {found['revision']})"]
    if found["proposed_counts"]:
        lines.append("Server counts are proposed, not yet confirmed.")
    for stage in found["stages"]:
        current = " (current)" if stage["stage"] == found["current_stage"] else ""
        lines += ["", f"Stage {stage['stage']}: {stage['title']}{current}: {stage['in_service']} of {stage['places']} in service",
                  f"  Works then: {' '.join(stage['can'])}" if stage["can"] else "  Nothing works yet."]
        if stage["missing"]:
            lines.append(f"  Still missing: {', '.join(stage['missing'])}.")
        for place in found["places"]:
            if place["stage"] != stage["stage"]:
                continue
            filled = f" {place['node']}" if place["node"] else ""
            lines.append(f"    {place['id']:<30} {design.STATE_WORDS[place['state']]:<11}{filled}" + ("" if place["need"] == "needed" else " (optional)"))
            lines += [f"      {command}" for command in place["commands"]]
    if found["current_stage"] is None:
        lines += ["", "Every needed place is in service."]
    if found["outside"]:
        lines += ["", f"Nodes outside the design (Fleet leaves them running): {', '.join(found['outside'])}."]
    lines += [""] + found["notes"]
    if found["review"]:
        lines += [f"The finished design would still break: {f['title']}. {f['fix']}" for f in found["review"]]
    return lines


def render_proposal(result: dict[str, Any]) -> list[str]:
    if result["note"]:
        lines = [result["note"]]
    else:
        lines = []
    if result["place"] is None:
        return lines + [result["reason"]]
    lines.append(f"Best place: {result['place']}. {result['reason']}")
    lines += [f"Warning: {w}" for w in result["warnings"]]
    others = [r["id"] for r in result["ranked"][1:4]]
    if others:
        lines.append(f"Other free places: {', '.join(others)}.")
    name = result["server"].get("name") or "<name>"
    lines.append(f"Accept it with: {topology.CLI} topology assign --place {result['place']} --node {name} --public-ipv4 <address>")
    return lines
