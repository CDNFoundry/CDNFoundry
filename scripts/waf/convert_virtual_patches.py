#!/usr/bin/env python3
"""Converts selected CrowdSec Hub virtual patching rules into the data set the edge cell evaluates.

The source rules are written for the Coraza engine inside CrowdSec. The cell has a small evaluator of its own
(docker/openresty/virtual_patches.lua), so a rule is converted only when every part of it means the same there. Anything else is
refused with a reason, never approximated in a way that could match more than the source rule does.

  python3 scripts/waf/convert_virtual_patches.py --hub DIR --kev FILE          # rewrite the data set
  python3 scripts/waf/convert_virtual_patches.py --hub DIR --kev FILE --check  # fail when the committed data set differs
  python3 scripts/waf/convert_virtual_patches.py --hub DIR --report            # count every hub rule by the reason it is refused

DIR is a checkout of https://github.com/crowdsecurity/hub at the pinned commit. FILE is the CISA Known Exploited Vulnerabilities
JSON feed. Which rules are offered is decided by hand in virtual-patch-selection.json: a rule that converts is not by that safe.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import pathlib
import re
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SELECTION = pathlib.Path(__file__).resolve().parent / "virtual-patch-selection.json"
DATASET = ROOT / "core" / "resources" / "contracts" / "virtual-patches.json"

# Zones the cell reads exactly. Cookies and uploaded file names depend on parsing that is not reproduced, so they are refused.
ZONES = ("METHOD", "URI", "URI_FULL", "ARGS", "ARGS_NAMES", "HEADERS", "HEADERS_NAMES", "BODY_ARGS", "BODY_ARGS_NAMES", "RAW_BODY")
BODY_ZONES = ("BODY_ARGS", "BODY_ARGS_NAMES", "RAW_BODY")
KEYED_ZONES = ("ARGS", "BODY_ARGS", "HEADERS")
TRANSFORMS = ("lowercase", "uppercase", "urldecode")
MATCHES = ("equals", "contains", "startsWith", "endsWith", "regex")
LEAF_KEYS = {"zones", "variables", "transform", "match", "and", "or", "name"}
MINIMUM_ANCHOR = 4
MAXIMUM_GROUPS = 8
MAXIMUM_CONDITIONS = 12
MAXIMUM_PATTERN = 512
# What a number in a JSON body can look like. The cell inspects the strings and booleans of a JSON body but not its numbers,
# whose written form is lost, so a pattern that the source engine could match against a number is refused.
JSON_NUMBERS = ("0", "1", "-1", "15", "1.5", "1e+09", "1E-9")


class Refused(Exception):
    """The rule cannot be converted exactly."""


def regex(pattern: str) -> str:
    """The pattern in the form the cell's PCRE engine reads the way RE2 reads the source, or Refused."""
    if len(pattern) > MAXIMUM_PATTERN:
        raise Refused("regex: longer than the limit")
    if not pattern.isascii() or re.search(r"\\x\{|\\x[89a-fA-F][0-9a-fA-F]|\\[pPzZAbBQEC]|\[\[:", pattern):
        raise Refused("regex: characters or escapes that the two engines read differently")
    if '"' in pattern:
        raise Refused("regex: a double quote is read differently once the source engine quotes it")
    # A leading or trailing .* changes nothing in a search and makes a backtracking engine slow.
    while pattern.startswith(".*") and not pattern.startswith((".*?", ".*+")):
        pattern = pattern[2:]
    while pattern.endswith(".*") and not pattern.endswith("\\.*"):
        pattern = pattern[:-2]
    # So does a + after the class the pattern ends with.
    if re.search(r"(?<!\\)\[(?:\\.|[^\]\\])+\]\+$", pattern):
        pattern = pattern[:-1]
    if not pattern:
        raise Refused("regex: matches everything")
    try:
        parsed = re._parser.parse(pattern)
    except re.error as error:
        raise Refused("regex: not understood") from error
    unbounded = 0

    def walk(items, repeated: bool) -> None:
        nonlocal unbounded
        for operation, argument in items:
            name = str(operation)
            if name in ("ASSERT", "ASSERT_NOT", "GROUPREF", "GROUPREF_EXISTS", "ATOMIC_GROUP", "POSSESSIVE_REPEAT"):
                raise Refused("regex: a construct RE2 does not have")
            if name in ("MAX_REPEAT", "MIN_REPEAT"):
                low, high, body = argument
                if high > 1:
                    if repeated:
                        raise Refused("regex: a repeat inside a repeat can take exponential time")
                    if high == re._constants.MAXREPEAT:
                        unbounded += 1
                    walk(body, True)
                else:
                    walk(body, repeated)
            elif name == "SUBPATTERN":
                walk(argument[3], repeated)
            elif name == "BRANCH":
                if repeated:
                    raise Refused("regex: alternatives inside a repeat can take exponential time")
                for branch in argument[1]:
                    walk(branch, repeated)

    walk(parsed, False)
    if unbounded > 2:
        raise Refused("regex: too many open repeats")
    # RE2's \s has no vertical tab; PCRE's has.
    out, in_class, index = [], False, 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            pair = pattern[index:index + 2]
            if pair == "\\s":
                out.append("\\t\\n\\f\\r " if in_class else "[\\t\\n\\f\\r ]")
            elif pair == "\\S":
                raise Refused("regex: \\S differs between the engines")
            else:
                out.append(pair)
            index += 2
            continue
        if char == "[" and not in_class:
            in_class = True
        elif char == "]" and in_class:
            in_class = False
        out.append(char)
        index += 1
    return "".join(out)


def condition(node: dict) -> dict:
    zones = node.get("zones") or []
    if not zones or any(zone not in ZONES for zone in zones):
        raise Refused(f"zone: {','.join(z for z in zones if z not in ZONES) or 'none'}")
    variables = node.get("variables") or []
    if variables and any(zone not in KEYED_ZONES for zone in zones):
        raise Refused("variables: on a zone without names")
    if "HEADERS" in zones and not variables:
        raise Refused("variables: every header at once, which includes headers the cell adds or removes")
    if any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.\-\[\]]{1,128}", v) for v in variables):
        raise Refused("variables: a pattern or an unusual name")
    transforms = node.get("transform") or []
    for transform in transforms:
        if transform not in TRANSFORMS:
            raise Refused(f"transform: {transform}")
    if "HEADERS_NAMES" in zones and "lowercase" not in transforms:
        raise Refused("transform: header names are compared without their original case")
    match = node.get("match") or {}
    if set(match) != {"type", "value"}:
        raise Refused("match: negated or incomplete")
    kind, value = match["type"], match["value"]
    if kind not in MATCHES:
        raise Refused(f"match: {kind}")
    value = str(value)
    if "%{" in value or not value or len(value) > MAXIMUM_PATTERN:
        raise Refused("value: empty, too long or expanded by the source engine")
    if kind == "regex":
        value = regex(value)
    else:
        if any(c in value for c in '"\\') or value != value.strip() or not value.isascii() or not value.isprintable():
            raise Refused("value: characters the source engine may read differently")
        case = [t for t in transforms if t in ("lowercase", "uppercase")]
        if case and "urldecode" not in transforms and value != (value.lower() if case[-1] == "lowercase" else value.upper()):
            raise Refused("value: can never match after its transform")
    if "BODY_ARGS" in zones and any(v.startswith("json.") or v == "json" for v in variables):
        numbers = [n.lower() if "lowercase" in transforms else n for n in JSON_NUMBERS]
        matches = {"equals": lambda s: s == value, "contains": lambda s: value in s, "startsWith": lambda s: s.startswith(value),
                   "endsWith": lambda s: s.endswith(value), "regex": lambda s: re.search(value, s) is not None}[kind]
        if any(matches(n) for n in numbers):
            raise Refused("json: could match a number, which the cell does not inspect")
    built = {"z": zones, "t": transforms, "m": kind, "p": value}
    if variables:
        built["v"] = variables
    return built


def groups(node: dict) -> list[list[dict]]:
    """The rule tree as alternatives of conditions that must all hold, the way the source engine expands it."""
    if set(node) - LEAF_KEYS:
        raise Refused(f"key: {','.join(sorted(set(node) - LEAF_KEYS))}")
    parts: list[list[list[dict]]] = []
    if "zones" in node:
        parts.append([[condition(node)]])
    for child in node.get("and") or []:
        parts.append(groups(child))
    if node.get("or"):
        parts.append([group for child in node["or"] for group in groups(child)])
    if not parts:
        raise Refused("key: a rule without a condition")
    result: list[list[dict]] = [[]]
    for part in parts:
        result = [left + right for left in result for right in part]
        if len(result) > MAXIMUM_GROUPS:
            raise Refused("size: too many alternatives")
    return result


def anchored(group: list[dict]) -> bool:
    return any(c["z"] in (["URI"], ["URI_FULL"]) and c["m"] != "regex" and len(c["p"]) >= MINIMUM_ANCHOR for c in group)


def convert(document: dict) -> tuple[str, list[list[dict]]]:
    """The CVE and the alternatives of one hub rule file, or Refused."""
    if document.get("seclang_rules") or document.get("seclang_files_rules"):
        raise Refused("key: written in SecLang")
    cves = sorted({str(c)[4:].upper() for c in (document.get("labels") or {}).get("classification", []) if str(c).lower().startswith("cve.")})
    # A rule with several CVE labels is named for one of them; a patch is shown under one.
    named = [c for c in cves if str(document.get("name", "")).upper().endswith("VPATCH-" + c)]
    cves = named or cves
    if len(cves) != 1 or not re.fullmatch(r"CVE-\d{4}-\d{4,7}", cves[0]):
        raise Refused("label: no single CVE")
    found: list[list[dict]] = []
    for rule in document.get("rules") or []:
        found.extend(groups(rule))
    if not found or len(found) > MAXIMUM_GROUPS or any(len(group) > MAXIMUM_CONDITIONS for group in found):
        raise Refused("size: no condition, or too many")
    for group in found:
        if not anchored(group):
            raise Refused("path: an alternative without fixed text in the path")
        # Cheap conditions first: the body is read only when everything else already matched.
        group.sort(key=lambda c: any(zone in BODY_ZONES for zone in c["z"]))
    return cves[0], found


def rules_directory(hub: pathlib.Path) -> pathlib.Path:
    return hub / "appsec-rules" / "crowdsecurity"


def report(hub: pathlib.Path) -> None:
    reasons: collections.Counter = collections.Counter()
    converted = total = 0
    for path in sorted(rules_directory(hub).glob("vpatch-*.yaml")):
        total += 1
        try:
            convert(yaml.safe_load(path.read_text()))
            converted += 1
        except Refused as refusal:
            reasons[str(refusal)] += 1
    print(f"{total} rules named as virtual patches, {converted} convert exactly, {total - converted} refused")
    for reason, count in reasons.most_common():
        print(f"{count:4d}  {reason}")


def build(hub: pathlib.Path, kev_file: pathlib.Path, selection: dict) -> dict:
    head = subprocess.run(["git", "-C", str(hub), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    if head != selection["hub_commit"]:
        raise SystemExit(f"the hub checkout is {head}, the pinned commit is {selection['hub_commit']}")
    raw = kev_file.read_bytes()
    kev_document = json.loads(raw)
    kev = {row["cveID"]: row["dateAdded"] for row in kev_document["vulnerabilities"]}
    patches = []
    for name, product in selection["rules"].items():
        try:
            cve, alternatives = convert(yaml.safe_load((rules_directory(hub) / f"{name}.yaml").read_text()))
        except Refused as refusal:
            raise SystemExit(f"{name} is selected and cannot be converted: {refusal}") from refusal
        patches.append({"id": cve, "rule": name, "product": product, "kev": kev.get(cve), "groups": alternatives})
    if len({patch["id"] for patch in patches}) != len(patches):
        raise SystemExit("two selected rules name the same CVE")
    # Exploited vulnerabilities first, newest listing first; the rest by CVE, newest first. The cell takes the first match.
    patches.sort(key=lambda p: (p["kev"] or "", p["id"]), reverse=True)
    return {
        "schema_version": 1,
        "source": {"repository": "https://github.com/crowdsecurity/hub", "commit": head, "licence": "MIT",
                   "copyright": "Copyright (c) 2025 CrowdSecurity",
                   "kev_catalog_version": kev_document["catalogVersion"], "kev_sha256": hashlib.sha256(raw).hexdigest()},
        "patches": patches,
    }


def render(dataset: dict) -> str:
    lines = [json.dumps(patch, separators=(",", ":")) for patch in dataset["patches"]]
    head = json.dumps({key: value for key, value in dataset.items() if key != "patches"}, separators=(",", ":"))[:-1]
    return head + ',"patches":[\n' + ",\n".join(lines) + "\n]}\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub", type=pathlib.Path, required=True)
    parser.add_argument("--kev", type=pathlib.Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if args.report:
        report(args.hub)
        return 0
    if not args.kev:
        parser.error("--kev is required to build the data set")
    text = render(build(args.hub, args.kev, json.loads(SELECTION.read_text())))
    if args.check:
        return 0 if DATASET.read_text() == text else 1
    DATASET.write_text(text)
    print(f"wrote {DATASET.relative_to(ROOT)}: {len(json.loads(text)['patches'])} patches")
    return 0


if __name__ == "__main__":
    sys.exit(main())
