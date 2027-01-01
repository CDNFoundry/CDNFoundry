"""Nothing the platform ships may accept TLS 1.3 only, or anything older than TLS 1.2, on a link it serves or opens."""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SUFFIXES = {".conf", ".go", ".py", ".php", ".yml", ".yaml", ".sh", ".cfg", ".lua", ".json", ".toml", ".service", ".ini", ""}
SHIPPED = ("docker", "edge-agent", "edge-gateway", "scripts/cdnfoundry_fleet", "scripts/observability", "core/app", "core/config", "deploy")
# Each pattern finds a setting that leaves TLS 1.2 out.
ONLY_TLS_13 = {
    "nginx": re.compile(r"^\s*(?:proxy_|grpc_|fastcgi_|uwsgi_)?ssl_protocols\s+TLSv1\.3\s*;", re.M),
    "Go": re.compile(r"MinVersion:?\s*[:=]\s*tls\.VersionTLS13"),
    "Python": re.compile(r"minimum_version\s*=\s*(?:ssl\.)?TLSVersion\.TLSv1_3"),
    "PostgreSQL": re.compile(r"ssl_min_protocol_version\s*[= ]\s*'?TLSv1\.3"),
    "Valkey": re.compile(r"tls-protocols\s+[\"']?TLSv1\.3[\"']?\s*$", re.M),
    "HAProxy": re.compile(r"ssl-min-ver\s+TLSv1\.3"),
    "Caddy": re.compile(r"^\s*protocols\s+tls1\.3\s", re.M),
    "YAML": re.compile(r"min[_-]?(?:tls[_-]?)?version:\s*[\"']?(?:TLS13|VersionTLS13|TLSv1[._]3|1\.3)", re.I),
}
OLDER_THAN_TLS_12 = re.compile(r"^\s*(?:proxy_)?ssl_protocols\s[^;]*(?:SSLv|TLSv1\s|TLSv1;|TLSv1\.1)", re.M)


def shipped_files():
    yield from ROOT.glob("compose*.yml")
    for directory in SHIPPED:
        for path in (ROOT / directory).rglob("*"):
            if path.is_file() and path.suffix in SUFFIXES and not path.name.endswith("_test.go") and path.stat().st_size < 2_000_000:
                yield path


class TlsVersions(unittest.TestCase):
    def test_no_shipped_setting_leaves_tls_12_out(self):
        found, read = [], 0
        for path in shipped_files():
            text = path.read_text(errors="ignore")
            read += 1
            found += [f"{path.relative_to(ROOT)}: {name}" for name, pattern in ONLY_TLS_13.items() if pattern.search(text)]
            if OLDER_THAN_TLS_12.search(text):
                found.append(f"{path.relative_to(ROOT)}: older than TLS 1.2")
        self.assertGreater(read, 500)
        self.assertEqual(found, [])

    def test_the_patterns_recognise_what_they_look_for(self):
        examples = {"nginx": "    proxy_ssl_protocols TLSv1.3;", "Go": "MinVersion:         tls.VersionTLS13,", "Python": "context.minimum_version = ssl.TLSVersion.TLSv1_3",
                    "PostgreSQL": "ssl_min_protocol_version=TLSv1.3", "Valkey": 'tls-protocols "TLSv1.3"', "HAProxy": "ssl-min-ver TLSv1.3", "Caddy": "  protocols tls1.3 tls1.3", "YAML": "min_version: TLS13"}
        self.assertEqual(set(examples), set(ONLY_TLS_13))
        for name, text in examples.items():
            self.assertRegex(text, ONLY_TLS_13[name])
        self.assertRegex("ssl_protocols TLSv1 TLSv1.2;", OLDER_THAN_TLS_12)
        self.assertNotRegex("ssl_protocols TLSv1.2 TLSv1.3;", OLDER_THAN_TLS_12)

    def test_internal_links_use_one_list_of_suites(self):
        lists = set()
        for name in ("peer-server", "peer-hop", "tier-hop"):
            lists.update(re.findall(r"ssl_ciphers (\S+);", (ROOT / f"docker/nginx/{name}.conf").read_text()))
        self.assertEqual(len(lists), 1)
        suites = lists.pop().split(":")
        self.assertTrue(all(suite.startswith("ECDHE-") and ("GCM" in suite or "CHACHA20" in suite) for suite in suites), suites)
        go = (ROOT / "edge-agent/hub.go").read_text()
        block = go[go.index("var internalCipherSuites"):]
        names = re.findall(r"tls\.TLS_(\w+)", block[:block.index("\n}")])
        self.assertEqual(len(names), len(suites))
        for name in names:
            expected = name.replace("_WITH", "").replace("AES_128", "AES128").replace("AES_256", "AES256").replace("_", "-").removesuffix("-SHA256" if "CHACHA20" in name else "")
            self.assertIn(expected, suites)

    def test_the_edge_writes_its_order_down_and_ends_with_the_older_suites(self):
        lists = {}
        for name in ("edge-runtime", "edge-control"):
            text = (ROOT / f"docker/nginx/{name}.conf").read_text()
            lists[name] = re.findall(r"^    (ssl_(?:ciphers|ecdh_curve|prefer_server_ciphers|conf_command) .*;)$", text, re.M)
        self.assertEqual(lists["edge-runtime"], lists["edge-control"])
        self.assertEqual(len(lists["edge-runtime"]), 5)
        suites = re.search(r'"(.+)"', lists["edge-runtime"][0])[1].split(":")
        self.assertEqual(len(suites), len(set(suites)))

        def rank(suite):
            return (0 if suite.startswith("ECDHE-") else 1, 0 if re.search("GCM|CHACHA20|CCM", suite) else 1)
        self.assertEqual([rank(suite) for suite in suites], sorted(rank(suite) for suite in suites))
        self.assertIn("X25519MLKEM768", lists["edge-runtime"][4])


if __name__ == "__main__":
    unittest.main()
