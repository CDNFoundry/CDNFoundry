"""The design templates are data checked against a schema; a bad correction is refused before it can propose anything."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from cdnfoundry_fleet import design_templates, topology  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402


def data() -> dict:
    return copy.deepcopy(json.loads(design_templates.DATA.read_text(encoding="utf-8")))


def test_the_shipped_templates_pass_the_schema_and_name_every_topology_of_the_roadmap() -> None:
    found = design_templates.validate(data())
    assert [t["id"] for t in found["templates"]] == ["test", "small", "regional-ha", "multi-region", "many-domains", "anycast", "dns-only", "expand"]
    assert found["status"] == "confirmed"
    for role, hardware in found["hardware"].items():
        assert (hardware["vcpu"], hardware["memory_gb"]) >= topology.HARDWARE_MINIMUMS[role]


@pytest.mark.parametrize("mutate, message", [
    (lambda d: d.update(extra=1), "unknown fields"),
    (lambda d: d["templates"][1]["groups"][0].update(min=3, rec=2), "min <= rec"),
    (lambda d: d["templates"][1]["groups"][0].update(role="mainframe"), "no known role"),
    (lambda d: d["templates"][1]["groups"][0].update(per="rack"), "unknown per"),
    (lambda d: d["templates"][1]["groups"][0].update(source=None), "must be a str"),
    (lambda d: d["templates"][1].update(accepts={"edge-pops": "x"}), "cannot accept"),
    (lambda d: d["templates"][0].update(accepts={"made-up": "x"}), "unknown review rule"),
    (lambda d: d["templates"][1].update(compare=["nothing"]), "unknown templates"),
    (lambda d: d["hardware"]["control"].update(memory_gb=2), "less than the minimum"),
])
def test_a_wrong_correction_is_refused(mutate, message: str) -> None:
    changed = data()
    mutate(changed)
    with pytest.raises(ValidationError, match=message):
        design_templates.validate(changed)


def test_an_unknown_design_names_the_known_ones() -> None:
    with pytest.raises(ValidationError, match="small"):
        design_templates.template("huge")
