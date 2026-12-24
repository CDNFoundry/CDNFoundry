#!/usr/bin/env python3
"""A real cell never serves a parsed certificate after its record changed, expired or went away.

A cell keeps parsed certificates and keys between handshakes. This script warms that cache on every worker and then
renews a certificate under the same id, replaces it with one that does not parse, expires it, removes it and removes its
host, over IPv4 and IPv6. It runs once with the runtime store and once with the whole runtime file. No browser
automation.
"""

import json
import os
import pathlib
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import runtime_store as fixture  # noqa: E402
import runtime_store_support as support  # noqa: E402

CELL = "cdnf-e2e-certificate-cache"
NETWORK = "cdnf-e2e-certificate-cache"
NAMES = ["first.cache.test", "second.cache.test"]
# Enough connections that every worker of the cell has served each name more than once.
ROUNDS = 12


def runtime(sequence: int, first: dict | None, second: dict, hosts: list[str] = NAMES) -> str:
    certificates = {"two": second} | ({"one": first} if first else {})
    configured = {}
    for index, (name, certificate) in enumerate(zip(NAMES, ("one", "two"))):
        if name in hosts:
            configured[name] = fixture.host_config(index + 1, certificate)
    return json.dumps({"schema_version": 1, "sequence": sequence, "generation_id": f"certificate-cache-{sequence}",
                       "certificates": certificates, "hosts": configured, "ip_lists": {}}, separators=(",", ":"))


def served(name: str) -> set[str]:
    """The distinct certificates a name is answered with over IPv4 and IPv6, or "refused"."""
    seen: set[str] = set()
    for _ in range(2):
        seen |= set(json.loads(fixture.client(CELL, fixture.HANDSHAKES, *[name] * (ROUNDS // 2))).values())
    return seen


def publish(directory: pathlib.Path, sequence: int, document: str) -> None:
    support.publish_runtime(directory, "cell", document)
    if not support.STORE_MODE:
        (directory / "cell.stamp").write_text(f"{sequence}\n")
        (directory / "cell.stamp").chmod(0o644)
    fixture.wait_status(CELL, sequence)


def qualify(store: bool) -> None:
    support.STORE_MODE = store
    with tempfile.TemporaryDirectory(prefix="cdnf-certificate-cache-") as scratch:
        directory = pathlib.Path(scratch)
        os.chmod(directory, 0o777)
        support.prepare(directory)
        old, new, other = (fixture.make_certificate(directory, name) for name in ("old", "new", "other"))
        (directory / "bootstrap.crt").write_text(other[0])
        (directory / "bootstrap.key").write_text(other[1])
        for name in ("bootstrap.crt", "bootstrap.key"):
            (directory / name).chmod(0o644)
        second = fixture.certificate_record("two", other)
        sequence = 1
        support.publish_runtime(directory, "cell", runtime(sequence, fixture.certificate_record("one", old), second))
        fixture.start_cell(CELL, directory, "cell", other, store)
        fixture.wait_status(CELL, sequence)
        digest = {key: fixture.der_digest(value[0]) for key, value in (("old", old), ("new", new), ("other", other))}

        def step(label: str, first: dict | None, expected: str, hosts: list[str] = NAMES) -> None:
            nonlocal sequence
            sequence += 1
            publish(directory, sequence, runtime(sequence, first, second, hosts))
            seen = served(NAMES[0])
            assert seen == {expected}, (store, label, seen)
            assert served(NAMES[1]) == {digest["other"]}, (store, label, "the other certificate changed")

        assert served(NAMES[0]) == {digest["old"]}
        step("renewed under the same id", fixture.certificate_record("one", new), digest["new"])
        broken = fixture.certificate_record("one", new) | {"private_key_pem": "not a key"}
        step("unparseable replacement", broken, "refused")
        step("restored", fixture.certificate_record("one", new), digest["new"])
        step("expired", fixture.certificate_record("one", new) | {"expires_at": int(time.time()) - 60}, "refused")
        step("restored after expiry", fixture.certificate_record("one", new), digest["new"])
        step("certificate removed", None, "refused")
        step("certificate returned", fixture.certificate_record("one", old), digest["old"])
        step("host removed", fixture.certificate_record("one", old), "refused", [NAMES[1]])
        print(f"{'runtime store' if store else 'runtime file'}: renewal, bad replacement, expiry and removal take effect over IPv4 and IPv6")


def main() -> None:
    fixture.NETWORK = NETWORK
    if not os.environ.get("CDNF_SKIP_IMAGE_BUILD"):
        fixture.run("docker", "build", "-t", support.AGENT_IMAGE, "edge-agent")
        fixture.run("docker", "build", "-f", "docker/openresty/Dockerfile", "-t", support.RUNTIME_IMAGE, ".")
    fixture.run("docker", "network", "create", "--ipv6", "--subnet", "fd00:cd0f:7c::/64", NETWORK, check=False)
    try:
        for store in (True, False):
            try:
                qualify(store)
            except Exception:
                print(fixture.run("docker", "logs", CELL, check=False).stderr[-4000:], file=sys.stderr)
                raise
            finally:
                fixture.run("docker", "rm", "-f", CELL, check=False)
    finally:
        fixture.run("docker", "network", "rm", NETWORK, check=False)


if __name__ == "__main__":
    main()
