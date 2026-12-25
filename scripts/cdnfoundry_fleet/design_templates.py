"""The designs Fleet can propose: data in `design_templates.json`, checked against a schema when it is read.

A template says which roles a design holds, how many of each it needs at least and recommends, and where each number comes
from. A correction to a count is a change of data only. The minimum hardware of a role is not repeated here: it is
`topology.HARDWARE_MINIMUMS`, so a proposal and the review can never disagree.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import topology
from .common import ValidationError
from .state import ROLES

DATA = Path(__file__).with_name("design_templates.json")
STAGES = (1, 2, 3)
PER = ("fleet", "city", "region")
PURPOSES = ("", "standby", "witness")

# key -> (type, required). A key not listed here is refused.
TOP = {"schema": (int, True), "status": (str, True), "place_limit": (int, True), "stages": (dict, True), "hardware": (dict, True), "templates": (list, True)}
TEMPLATE = {"id": (str, True), "title": (str, True), "for": (str, True), "production": (bool, True), "min_locations": (int, True), "compare": (list, True),
            "not_covered": (list, True), "groups": (list, True), "accepts": (dict, False), "not_applicable": (dict, False), "stages": (dict, False)}
GROUP = {"key": (str, True), "role": (str, True), "per": (str, True), "min": (int, True), "rec": (int, True), "stage": (int, True), "source": (str, True),
         "purpose": (str, False), "start": (int, False), "spare_stage": (int, False)}


def _check(value: Any, schema: dict[str, tuple[type, bool]], where: str) -> None:
    if not isinstance(value, dict):
        raise ValidationError(f"{where} must be an object")
    unknown = sorted(set(value) - set(schema))
    if unknown:
        raise ValidationError(f"{where} has unknown fields: {', '.join(unknown)}")
    for key, (kind, required) in schema.items():
        if key not in value:
            if required:
                raise ValidationError(f"{where} needs {key}")
        elif not isinstance(value[key], kind) or (kind is int and isinstance(value[key], bool)):
            raise ValidationError(f"{where}.{key} must be a {kind.__name__}")


def validate(data: Any) -> dict[str, Any]:
    _check(data, TOP, "templates file")
    if data["schema"] != 1:
        raise ValidationError(f"Unsupported template schema {data['schema']}")
    for role, hardware in data["hardware"].items():
        _check(hardware, {"disk_gb": (int, True), "vcpu": (int, True), "memory_gb": (int, True)}, f"hardware.{role}")
        minimum = topology.HARDWARE_MINIMUMS.get(role)
        if minimum is None or hardware["vcpu"] < minimum[0] or hardware["memory_gb"] < minimum[1]:
            raise ValidationError(f"hardware.{role} recommends less than the minimum the topology review checks")
    ids: set[str] = set()
    for template in data["templates"]:
        _check(template, TEMPLATE, "template")
        where = f"template {template['id']}"
        if template["id"] in ids:
            raise ValidationError(f"{where} appears twice")
        ids.add(template["id"])
        for rule in [*template.get("accepts", {}), *template.get("not_applicable", {})]:
            if rule not in topology.RULES:
                raise ValidationError(f"{where} names the unknown review rule {rule}")
        if template.get("accepts") and template["production"]:
            raise ValidationError(f"{where} is a production design and cannot accept a review finding")
        keys: set[str] = set()
        for group in template["groups"]:
            _check(group, GROUP, f"{where} group")
            label = f"{where} group {group['key']}"
            if group["key"] in keys:
                raise ValidationError(f"{label} appears twice")
            keys.add(group["key"])
            if group["role"] not in ROLES or group["role"] not in data["hardware"]:
                raise ValidationError(f"{label} has no known role with recommended hardware")
            if group["per"] not in PER or group.get("purpose", "") not in PURPOSES:
                raise ValidationError(f"{label} has an unknown per or purpose")
            if not 0 <= group["min"] <= group["rec"] <= data["place_limit"] or group["rec"] < 1:
                raise ValidationError(f"{label} needs 0 <= min <= rec, and rec of at least 1")
            if group["stage"] not in STAGES or group.get("spare_stage", 2) not in STAGES:
                raise ValidationError(f"{label} has a stage outside {STAGES}")
    for template in data["templates"]:
        missing = [name for name in template["compare"] if name not in ids]
        if missing:
            raise ValidationError(f"template {template['id']} compares unknown templates: {', '.join(missing)}")
    return data


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    return validate(json.loads(DATA.read_text(encoding="utf-8")))


def template(template_id: str) -> dict[str, Any]:
    for found in load()["templates"]:
        if found["id"] == template_id:
            return found
    raise ValidationError(f"Unknown design {template_id!r}; use one of {', '.join(t['id'] for t in load()['templates'])}")
