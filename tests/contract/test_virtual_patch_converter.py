"""The converter accepts only what the cell reads the same way as the source engine, and the committed data set is what it says."""

import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "waf"))
import convert_virtual_patches as converter  # noqa: E402

PATH = {"zones": ["URI"], "transform": ["lowercase"], "match": {"type": "endsWith", "value": "/vulnerable.php"}}


def document(*conditions: dict, **extra: object) -> dict:
    return {"name": "crowdsecurity/vpatch-CVE-2099-0001", "rules": [{"and": list(conditions)}],
            "labels": {"classification": ["cve.CVE-2099-0001", "cwe.CWE-94"]}, **extra}


def leaf(zone: str, kind: str, value: object, variables: list[str] | None = None, transform: list[str] | None = None, **match: object) -> dict:
    built = {"zones": [zone], "transform": transform or [], "match": {"type": kind, "value": value, **match}}
    return built | ({"variables": variables} if variables else {})


class Converter(unittest.TestCase):
    def test_a_rule_the_cell_can_read_is_converted_with_body_conditions_last(self):
        cve, groups = converter.convert(document(leaf("BODY_ARGS", "contains", "x.y(", ["json.code"]), PATH))
        self.assertEqual(cve, "CVE-2099-0001")
        self.assertEqual([c["z"] for c in groups[0]], [["URI"], ["BODY_ARGS"]])

    def test_alternatives_are_expanded(self):
        _, groups = converter.convert(document(PATH, {"or": [leaf("ARGS", "contains", "../", ["a"]), leaf("ARGS", "contains", "../", ["b"])]}))
        self.assertEqual([[c.get("v") for c in group] for group in groups], [[None, ["a"]], [None, ["b"]]])

    def test_what_cannot_be_read_the_same_way_is_refused(self):
        refused = {
            "negated": leaf("ARGS", "contains", "a", ["q"], **{"not": True}),
            "injection library": leaf("ARGS", "libinjectionSQL", None, ["q"]),
            "count": leaf("ARGS", "gte", 2, ["q"], ["count"]),
            "base64": leaf("ARGS", "contains", "a", ["q"], ["b64decode"]),
            "path normalising": leaf("URI", "contains", "../x", transform=["normalizepath"]),
            "cookies": leaf("COOKIES", "contains", "a"),
            "file names": leaf("FILENAMES", "contains", ".php"),
            "every header": leaf("HEADERS", "contains", "a"),
            "a variable pattern": leaf("BODY_ARGS", "contains", "a", ["/x[0-9]+/"]),
            "a backslash": leaf("ARGS", "contains", "a\\b", ["q"]),
            "a macro": leaf("ARGS", "contains", "%{tx.a}", ["q"]),
            "never true": leaf("ARGS", "contains", "UPPER", ["q"], ["lowercase"]),
            "a look ahead": leaf("ARGS", "regex", "a(?=b)", ["q"]),
            "a back reference": leaf("ARGS", "regex", r"(a)\1", ["q"]),
            "exponential": leaf("ARGS", "regex", "(a+)+b", ["q"]),
            "many open repeats": leaf("ARGS", "regex", "a*b*c*d", ["q"]),
            "a JSON number": leaf("BODY_ARGS", "regex", "[^a-z]", ["json.id"]),
        }
        for label, condition in refused.items():
            with self.subTest(label), self.assertRaises(converter.Refused):
                converter.convert(document(PATH, condition))

    def test_an_alternative_without_fixed_path_text_is_refused(self):
        for bad in (leaf("HEADERS_NAMES", "contains", "x-evil", transform=["lowercase"]), leaf("URI", "regex", "/a/[0-9]+")):
            with self.assertRaisesRegex(converter.Refused, "path"):
                converter.convert(document(bad))

    def test_seclang_and_unclear_labels_are_refused(self):
        with self.assertRaises(converter.Refused):
            converter.convert(document(PATH, seclang_rules=["SecRule ..."]))
        with self.assertRaisesRegex(converter.Refused, "label"):
            converter.convert({"name": "x", "rules": [PATH], "labels": {"classification": ["cve.CVE-2099-0001", "cve.CVE-2099-0002"]}})

    def test_a_regex_is_rewritten_only_without_changing_what_it_finds(self):
        self.assertEqual(converter.regex(".*://.*"), "://")
        self.assertEqual(converter.regex("[^a-z0-9]+"), "[^a-z0-9]")
        self.assertEqual(converter.regex(r"a\s*=[\s;]"), "a[\\t\\n\\f\\r ]*=[\\t\\n\\f\\r ;]")


class DataSet(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(converter.DATASET.read_text())
        self.selection = json.loads(converter.SELECTION.read_text())

    def test_it_holds_exactly_the_selected_rules_of_the_pinned_commit(self):
        self.assertEqual(self.data["source"]["commit"], self.selection["hub_commit"])
        self.assertEqual({p["rule"] for p in self.data["patches"]}, set(self.selection["rules"]))
        self.assertEqual(len({p["id"] for p in self.data["patches"]}), len(self.data["patches"]))

    def test_exploited_vulnerabilities_come_first_newest_listing_first(self):
        listed = [p["kev"] or "" for p in self.data["patches"]]
        self.assertEqual(listed, sorted(listed, reverse=True))

    def test_every_alternative_is_anchored_in_the_path_and_reads_known_zones(self):
        for patch in self.data["patches"]:
            for group in patch["groups"]:
                self.assertTrue(converter.anchored(group), patch["id"])
                self.assertLessEqual({z for c in group for z in c["z"]}, set(converter.ZONES))

    def test_an_identifier_fits_the_rule_column(self):
        self.assertTrue(all(len(p["id"]) <= 24 for p in self.data["patches"]))


if __name__ == "__main__":
    unittest.main()
