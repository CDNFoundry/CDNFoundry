#!/usr/bin/env python3
"""Prototype only: can the DNS nodes serve signed zones? CDNFoundry does not sign zones, and nothing here is a feature.

It answers four questions on disposable containers with the repository's PowerDNS and DNSdist configuration:

1. Do geographic answers, the LUA records of a proxied apex, wildcards, and negative answers validate when the node signs them?
2. Does that work with both ways of distributing zones: signed transfers, and Lightning Stream?
3. What does a validating resolver see during a nameserver change, with and without the same key on both sides?
4. How much larger do the answers get?

Every signed answer is checked with a real validator: delv follows the proof of existence or absence from a trust anchor, and
dnspython checks the signature of the answers that depend on the client's country, because delv cannot send a client subnet.

Usage: python3 tests/e2e/dnssec_evaluation.py [--record FILE]
Needs a GeoIP volume (--mmdb-volume) and a Lightning Stream image (CDNF_LIGHTNING_STREAM_IMAGE).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import time
import urllib.error
import urllib.request

import dns_lightning_lab as lab_module
from dns_lightning_lab import API_KEY, DNSDIST_IMAGE, PDNS_IMAGE, ROOT, Lab, docker

TOOLS = "cdnfoundry/e2e-dnssec-tools:test"
ZONE, PLAIN, PLATFORM = "signed.example.test.", "plain.example.test.", "platform.example.test."
GEO = (";local cc=string.upper(countryCode() or '--');local cn=string.upper(continentCode() or '--');"
       "if cc=='US' then return {'198.51.100.1'} end;if cn=='AS' then return {'198.51.100.2'} end;return {'198.51.100.3'}")
APEX = (";local cc=string.upper(countryCode() or '--');local cn=string.upper(continentCode() or '--');"
        f"local v=dblookup('country-'..string.lower(cc)..'.{PLATFORM}',pdns.A);"
        f"if #v==0 then v=dblookup('global-all.{PLATFORM}',pdns.A) end;if #v==0 then return {{}} end;return pickhashed(v)")
DKIM = "v=DKIM1; k=rsa; p=" + "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA" * 9
SUBNETS = {"US": "8.8.8.0/24", "AS": "1.0.16.0/24"}

# Runs in the tools container: asks with the DNSSEC bit, returns the size, and checks the signature of the answer section.
PROBE = r"""
import json, sys
import dns.dnssec, dns.edns, dns.flags, dns.message, dns.name, dns.query, dns.rdatatype
job = json.load(sys.stdin)
zone = dns.name.from_text(job["zone"])
keys = {}
if job["signed"]:
    answer = dns.query.tcp(dns.message.make_query(zone, "DNSKEY", want_dnssec=True), job["server"], timeout=5)
    keys = {zone: answer.find_rrset(answer.answer, zone, 1, dns.rdatatype.DNSKEY)}
rows = []
for name, kind, subnet in job["questions"]:
    options = [dns.edns.ECSOption(subnet.split("/")[0], int(subnet.split("/")[1]))] if subnet else []
    message = dns.message.make_query(name, kind, use_edns=0, want_dnssec=True, payload=4096, options=options)
    reply = dns.query.udp(message, job["server"], timeout=5)
    truncated = bool(reply.flags & dns.flags.TC)
    small = dns.query.udp(dns.message.make_query(name, kind, use_edns=0, want_dnssec=True, payload=1232, options=options), job["server"], timeout=5)
    full = dns.query.tcp(message, job["server"], timeout=5) if truncated else reply
    state, values = "unsigned", []
    for rrset in full.answer:
        if rrset.rdtype == dns.rdatatype.RRSIG:
            continue
        values += [str(item) for item in rrset]
        signature = full.get_rrset(full.answer, rrset.name, 1, dns.rdatatype.RRSIG, rrset.rdtype)
        if signature is None or not keys:
            continue
        try:
            dns.dnssec.validate(rrset, signature, keys)
            state = "valid" if state != "bad" else state
        except dns.dnssec.ValidationFailure:
            state = "bad"
    rows.append({"name": name, "type": kind, "subnet": subnet, "rcode": full.rcode(), "bytes": len(full.to_wire()), "values": values, "signature": state,
                 "truncated_at_1232": bool(small.flags & dns.flags.TC)})
print(json.dumps(rows))
"""


def record(name: str, kind: str, content: str, ttl: int = 60) -> dict:
    return {"name": name, "type": kind, "ttl": ttl, "records": [{"content": item, "disabled": False} for item in content.split("|")]}


def zone_body(zone: str, kind: str) -> dict:
    quoted = '"' + '" "'.join(DKIM[index:index + 250] for index in range(0, len(DKIM), 250)) + '"'
    return {"name": zone, "kind": kind, "rrsets": [
        record(zone, "SOA", "ns1.platform.example.test. hostmaster.platform.example.test. 1 3600 600 1209600 300", 300),
        record(zone, "NS", "ns1.platform.example.test.|ns2.platform.example.test.", 3600),
        record(zone, "LUA", f'A "{APEX}"'), record(zone, "MX", f"10 mail.{zone}"),
        record(f"geo.{zone}", "LUA", f'A "{GEO}"'), record(f"*.geo.{zone}", "LUA", f'A "{GEO}"'),
        record(f"www.{zone}", "CNAME", f"global-all.{PLATFORM}"), record(f"*.apps.{zone}", "A", "203.0.113.20"),
        record(f"mail.{zone}", "A", "203.0.113.30"), record(f"mail.{zone}", "AAAA", "2001:db8::30"),
        record(f"key._domainkey.{zone}", "TXT", quoted)]}


def platform_body(kind: str) -> dict:
    return {"name": PLATFORM, "kind": kind, "rrsets": [
        record(PLATFORM, "SOA", f"ns1.{PLATFORM} hostmaster.{PLATFORM} 1 3600 600 1209600 300", 300), record(PLATFORM, "NS", f"ns1.{PLATFORM}", 3600),
        record(f"country-us.{PLATFORM}", "A", "192.0.2.10|192.0.2.11"), record(f"global-all.{PLATFORM}", "A", "192.0.2.20|192.0.2.21")]}


# What a resolver asks: name without the zone, type, client country, and whether delv must prove an answer or an absence.
CASES = [
    ("proxied apex, United States", "", "A", "US"), ("proxied apex, elsewhere", "", "A", None),
    ("Geo DNS, United States", "geo.", "A", "US"), ("Geo DNS, Asia", "geo.", "A", "AS"), ("Geo DNS, elsewhere", "geo.", "A", None),
    ("wildcard", "a.apps.", "A", None), ("wildcard Geo DNS, Asia", "shop.geo.", "A", "AS"),
    ("proxied name (CNAME)", "www.", "CNAME", None), ("plain AAAA", "mail.", "AAAA", None), ("MX", "", "MX", None),
    ("DKIM key (TXT)", "key._domainkey.", "TXT", None), ("type that does not exist", "mail.", "TXT", None),
    ("name that does not exist", "missing.", "A", None), ("zone keys (DNSKEY)", "", "DNSKEY", None),
]


class Evaluation:
    def __init__(self, arguments: argparse.Namespace) -> None:
        self.arguments, self.results = arguments, {}

    def probe(self, lab: Lab, server: str, zone: str) -> list[dict]:
        questions = [[f"{prefix}{zone}", kind, SUBNETS.get(country or "")] for _, prefix, kind, country in CASES]
        job = {"zone": zone, "server": lab.address(server), "signed": zone == ZONE, "questions": questions}
        rows = json.loads(docker("run", "--rm", "-i", "--network", lab.network, TOOLS, "python3", "-c", PROBE, input_text=json.dumps(job)).stdout)
        return [{"case": case[0], **row} for case, row in zip(CASES, rows, strict=True)]

    def delv(self, lab: Lab, server: str, name: str, kind: str, key: str) -> str:
        """`fully validated`, `negative response, fully validated`, or the error of the validator."""
        anchor = f'trust-anchors {{ {ZONE[:-1]} static-key {" ".join(key.split()[:3])} "{key.split()[3]}"; }};'
        command = f"printf '%s' '{anchor}' > /tmp/anchor; delv @{lab.address(server)} -a /tmp/anchor +root={ZONE} {name} {kind} 2>&1"
        output = docker("run", "--rm", "--network", lab.network, TOOLS, "sh", "-c", command, check=False).stdout
        lines = [line.strip("; ") for line in output.splitlines()]
        # An absence is reported as a failed lookup first and as validated on the next line.
        for wanted in ("validated", "unsigned answer", "resolution failed"):
            for line in lines:
                if wanted in line:
                    return line
        return output.strip()[-200:]

    def dnsdist(self, lab: Lab) -> str:
        name = lab.name("dnsdist")
        docker("run", "-d", "--name", name, "--network", lab.network, "-v", f"{ROOT / 'docker/dnsdist/dnsdist.conf'}:/etc/dnsdist/dnsdist.conf:ro",
               "--entrypoint", "/usr/local/bin/dnsdist", DNSDIST_IMAGE, "--supervised", "--disable-syslog")
        time.sleep(3)
        return name

    def check(self, lab: Lab, way: str, server: str, key: str) -> None:
        signed, plain = self.probe(lab, server, ZONE), self.probe(lab, server, PLAIN)
        rows = []
        for with_keys, without in zip(signed, plain, strict=True):
            negative = not with_keys["values"]
            proof = self.delv(lab, server, with_keys["name"], with_keys["type"], key)
            expected = [value.replace(PLAIN, ZONE) for value in without["values"]]
            if with_keys["type"] != "DNSKEY":
                assert sorted(with_keys["values"]) == sorted(expected) or with_keys["case"].startswith("proxied apex"), (way, with_keys, without)
            assert with_keys["signature"] == ("unsigned" if negative else "valid"), (way, with_keys)
            assert "fully validated" in proof, (way, with_keys["case"], proof)
            rows.append({"case": with_keys["case"], "unsigned_bytes": without["bytes"], "signed_bytes": with_keys["bytes"],
                         "truncated_at_1232": with_keys["truncated_at_1232"], "answer": with_keys["values"][:2] if with_keys["type"] in ("A", "AAAA") else None})
            print(f"PASS {way}: {with_keys['case']}: {without['bytes']} -> {with_keys['bytes']} bytes, {proof}", flush=True)
        self.results[way] = rows

    def sign(self, lab: Lab, server: str, key: dict | None = None) -> dict:
        body = {"keytype": "csk", "active": True, "published": True, **({"privatekey": key["privatekey"]} if key else {"algorithm": "ecdsap256sha256"})}
        status, created = lab.api(server, "POST", f"/zones/{ZONE}/cryptokeys", body)
        assert status == 201, f"the key was refused: {status}"
        status, _ = lab.api(server, "PUT", f"/zones/{ZONE}/rectify")
        assert status in (200, 422), f"rectify returned {status}"
        return lab.api(server, "GET", f"/zones/{ZONE}/cryptokeys/{created['id']}")[1]  # type: ignore[index,return-value]

    def until(self, what: str, condition, limit: float = 60) -> float:  # noqa: ANN001
        started = time.time()
        while time.time() - started < limit:
            try:
                if condition():
                    return round(time.time() - started, 1)
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(0.3)
        raise AssertionError(f"not reached in {limit} s: {what}")

    # --- Lightning Stream ----------------------------------------------------------------------------------------------
    def stream(self) -> None:
        lab = Lab("cdnf-dnssec-stream", "192.168.246.0/24", "fd00:cd:246::/64")
        original = lab._pdns_config

        def with_geo(kind: str, filename: str) -> pathlib.Path:
            path = original(kind, filename)
            if kind == "node":
                path.write_text((ROOT / "docker/pdns/pdns-lightning.conf").read_text())
            return path

        lab._pdns_config = with_geo  # type: ignore[method-assign]
        geo = (f"{self.arguments.mmdb_volume}:/mmdb:ro", f"{ROOT / 'docker/pdns/geoip-zones.yml'}:/etc/powerdns/geoip-zones.yml:ro")
        try:
            lab.up()
            lab.start_store()
            primary = lab.start_primary()
            nodes = [lab.start_node(1, mounts=geo, alias="pdns-auth"), lab.start_node(2, mounts=geo)]
            for body in (platform_body("Native"), zone_body(PLAIN, "Native"), zone_body(ZONE, "Native")):
                assert lab.api(primary, "POST", "/zones", body)[0] == 201
            key = self.sign(lab, primary)
            seconds = self.until("the key on both nodes", lambda: all(lab.api(node, "GET", f"/zones/{ZONE}/cryptokeys")[1] for node in nodes))
            time.sleep(2)
            self.check(lab, "Lightning Stream", self.dnsdist(lab), key["dnskey"])
            for node in nodes:
                assert "fully validated" in self.delv(lab, node, f"geo.{ZONE}", "A", key["dnskey"])
                held = lab.api(node, "GET", f"/zones/{ZONE}/cryptokeys/{key['id']}")[1]
                assert held["privatekey"] == key["privatekey"]  # type: ignore[index]
            self.results["stream_notes"] = {"key_reached_nodes_seconds": seconds, "nodes_hold_private_key": True}
            print(f"PASS Lightning Stream: the key reached both nodes in {seconds} s with the zone; both hold the private key", flush=True)
        finally:
            lab.cleanup()

    # --- zone transfers ------------------------------------------------------------------------------------------------
    def transfer(self) -> None:
        lab = Lab("cdnf-dnssec-transfer", "192.168.247.0/24", "fd00:cd:247::/64")
        schema = "sqlite3 /var/lib/powerdns/pdns.sqlite3 < /usr/local/share/doc/pdns/schema.sqlite3.sql; exec pdns_server --daemon=no --guardian=no --disable-syslog"

        def server(label: str, source: str, alias: str = "") -> str:
            lines = [line for line in (ROOT / "docker/pdns" / source).read_text().splitlines() if not line.startswith("gpgsql-")]
            text = "\n".join("launch=gsqlite3" if line == "launch=gpgsql" else "local-port=53" if line.startswith("local-port") else line for line in lines)
            text = text.replace("gsqlite3-dnssec=no", "") + "\ngsqlite3-database=/var/lib/powerdns/pdns.sqlite3\ngsqlite3-dnssec=yes\n"
            text = "\n".join(dict.fromkeys(text.splitlines())) + "\n"
            config = lab._write(f"{label}.conf", text)
            name = lab.name(label)
            docker("run", "-d", "--name", name, "--network", lab.network, *(["--network-alias", alias] if alias else []), "--tmpfs", "/var/lib/powerdns:uid=953",
                   "-v", f"{config}:/etc/powerdns/pdns.conf:ro", "-v", f"{self.arguments.mmdb_volume}:/mmdb:ro",
                   "-v", f"{ROOT / 'docker/pdns/geoip-zones.yml'}:/etc/powerdns/geoip-zones.yml:ro", "--entrypoint", "sh", PDNS_IMAGE, "-c", schema)
            lab.wait_api(name)
            return name

        def follow(node: str, zone: str) -> None:
            status, _ = lab.api(node, "POST", "/zones", {"name": zone, "kind": "Slave", "masters": [lab.address(primary)]})
            assert status == 201
            lab.api(node, "PUT", f"/zones/{zone}/axfr-retrieve")
            self.until(f"{zone} on {node}", lambda: lab.answer(node, zone, "SOA"))

        try:
            lab.up()
            primary = server("primary", "primary.conf")
            old, new = server("old", "pdns.conf", "pdns-auth"), server("new", "pdns.conf")
            for body in (platform_body("Master"), zone_body(PLAIN, "Master"), zone_body(ZONE, "Master")):
                assert lab.api(primary, "POST", "/zones", body)[0] == 201
                for container in (primary,):
                    lab.api(container, "PUT", f"/zones/{body['name']}/metadata/ALLOW-AXFR-FROM", {"kind": "ALLOW-AXFR-FROM", "metadata": ["0.0.0.0/0", "::/0"]})
            for node in (old, new):
                for zone in (PLATFORM, PLAIN, ZONE):
                    follow(node, zone)
            # The node signs: the primary stays unsigned, and the key has to be delivered to the node by another way.
            key = self.sign(lab, old)
            self.check(lab, "zone transfer, node signs", self.dnsdist(lab), key["dnskey"])

            # A nameserver change. The parent keeps the DS record of the old key during the whole change.
            def outcome(node: str) -> str:
                return self.delv(lab, node, f"mail.{ZONE}", "A", key["dnskey"])

            def serves(node: str, wanted: dict) -> bool:
                """PowerDNS keeps the keys of a zone in a cache, so a key that was just added is not served at once."""
                answer = docker("run", "--rm", "--network", lab.network, TOOLS, "dig", "+short", f"@{lab.address(node)}", ZONE, "DNSKEY").stdout
                return answer.replace(" ", "").strip() == wanted["dnskey"].replace(" ", "")

            change: dict[str, object] = {"new node without the key": outcome(new)}
            assert "validated" not in str(change["new node without the key"]), change
            other = self.sign(lab, new)
            self.until("the new node's own key in its answers", lambda: serves(new, other), 120)
            change["new node with its own key"] = outcome(new)
            assert "validated" not in str(change["new node with its own key"]), change
            lab.api(new, "DELETE", f"/zones/{ZONE}/cryptokeys/{other['id']}")
            same = self.sign(lab, new, key)
            change["seconds until an added key is served"] = self.until("the same key in the answers of the new node", lambda: serves(new, same), 120)
            change["new node with the same key"] = outcome(new)
            assert "fully validated" in str(change["new node with the same key"]), change
            assert "fully validated" in outcome(old)
            self.results["nameserver_change"] = change
            for case, result in change.items():
                print(f"PASS nameserver change: {case}: {result}", flush=True)

            # The primary signs: the other order of things, where the node only copies signatures.
            lab.api(old, "DELETE", f"/zones/{ZONE}/cryptokeys/{key['id']}")
            lab.api(old, "DELETE", f"/zones/{ZONE}")
            signer = self.sign(lab, primary)
            follow(old, ZONE)
            time.sleep(1)
            copied = {"plain AAAA": self.delv(lab, old, f"mail.{ZONE}", "AAAA", signer["dnskey"]),
                      "Geo DNS": self.delv(lab, old, f"geo.{ZONE}", "A", signer["dnskey"]),
                      "proxied apex": self.delv(lab, old, ZONE, "A", signer["dnskey"])}
            self.results["primary_signs"] = copied
            for case, result in copied.items():
                print(f"INFO primary signs, node copies: {case}: {result}", flush=True)
        finally:
            lab.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mmdb-volume", default="cdnfoundry-dev_mmdb")
    parser.add_argument("--only", choices=("stream", "transfer"))
    parser.add_argument("--record", type=pathlib.Path)
    arguments = parser.parse_args()
    subprocess.run(["docker", "build", "-q", "-t", TOOLS, "-f", str(ROOT / "tests/e2e/dnssec-tools.Dockerfile"), str(ROOT / "docker/dnsdist")],
                   check=True, stdout=subprocess.DEVNULL, timeout=600)
    evaluation = Evaluation(arguments)
    for way in ("transfer", "stream"):
        if arguments.only in (None, way):
            getattr(evaluation, way)()
    if arguments.record:
        arguments.record.write_text(json.dumps(evaluation.results, indent=2) + "\n")


if __name__ == "__main__":
    main()
