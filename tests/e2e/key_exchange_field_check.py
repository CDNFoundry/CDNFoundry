#!/usr/bin/env python3
"""Compares TLS handshakes with two edges from the network this runs in: one edge with the hybrid key exchange, one without.

Every round connects to each edge once, in a random order, with the same client and the same offer, so a slow moment of the
network hits both. It reports failures with their reason, the median and the slowest handshake times, and the group that was
used. It sends no request body, stores nothing, and its output names only the labels you give, never a hostname or an address.

    python3 tests/e2e/key_exchange_field_check.py www.example.com auto=192.0.2.10 classic=192.0.2.20 --count 300

Needs curl with OpenSSL 3.5 or later. Use --curl-image IMAGE to run curl from a container instead of the one installed here.
Run it from each network you want to know about: one network says nothing about another (maintainers/staging-checks.md).
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import random
import re
import statistics
import subprocess

ERRORS = {7: "connection refused", 28: "timeout", 35: "TLS handshake failed", 52: "no answer", 56: "connection reset", 60: "certificate refused"}


def handshake(arguments: argparse.Namespace, address: str) -> dict:
    host = f"[{address}]" if ":" in address else address
    command = ["curl", "-sv", "-o", "/dev/null", "--http1.1", "--curves", arguments.offer, "--connect-timeout", str(arguments.timeout),
               "-m", str(arguments.timeout), "--resolve", f"{arguments.hostname}:{arguments.port}:{host}", "-w", "%{time_connect} %{time_appconnect}",
               *(["-k"] if arguments.insecure else []), "-I", f"https://{arguments.hostname}:{arguments.port}{arguments.path}"]
    if arguments.curl_image:
        command = ["docker", "run", "--rm", "--network", arguments.docker_network, "--entrypoint", "curl", arguments.curl_image, *command[1:]]
    result = subprocess.run(command, text=True, capture_output=True, check=False, timeout=arguments.timeout + 60, stdin=subprocess.DEVNULL)
    connect, done = (float(value) for value in (result.stdout.split() or ["0", "0"])[-2:])
    group = re.search(r"SSL connection using \S+ / \S+ / (\S+)", result.stderr)
    if done > 0:
        return {"ms": (done - connect) * 1000, "group": group.group(1) if group else "unknown"}
    return {"error": ERRORS.get(result.returncode, f"curl error {result.returncode}")}


def summary(results: list[dict]) -> dict:
    times = sorted(item["ms"] for item in results if "ms" in item)
    report: dict = {"handshakes": len(results), "failed": len(results) - len(times),
                    "errors": dict(collections.Counter(item["error"] for item in results if "error" in item)),
                    "groups": dict(collections.Counter(item["group"] for item in results if "group" in item))}
    if times:
        report |= {"median_ms": round(statistics.median(times), 1), "p95_ms": round(times[int(0.95 * (len(times) - 1))], 1), "slowest_ms": round(times[-1], 1)}
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("hostname", help="a proxied hostname that both edges serve")
    parser.add_argument("edges", nargs="+", metavar="LABEL=ADDRESS", help="for example auto=192.0.2.10 classic=192.0.2.20")
    parser.add_argument("--count", type=int, default=300, help="handshakes with each edge (default 300, at most 5000)")
    parser.add_argument("--parallel", type=int, default=4, help="rounds at the same time (default 4, at most 16)")
    parser.add_argument("--offer", default="X25519MLKEM768:X25519:P-256", help="the groups the client offers")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--path", default="/")
    parser.add_argument("--timeout", type=int, default=10)
    parser.add_argument("--insecure", action="store_true", help="accept a test certificate")
    parser.add_argument("--curl-image", default="")
    parser.add_argument("--docker-network", default="host")
    arguments = parser.parse_args()
    edges = dict(item.split("=", 1) for item in arguments.edges)
    if not 1 <= arguments.count <= 5000 or not 1 <= arguments.parallel <= 16:
        parser.error("--count takes 1 to 5000 and --parallel 1 to 16")
    results: dict[str, list[dict]] = {label: [] for label in edges}

    def one_round(_: int) -> list[tuple[str, dict]]:
        return [(label, handshake(arguments, edges[label])) for label in random.sample(list(edges), len(edges))]

    with concurrent.futures.ThreadPoolExecutor(arguments.parallel) as pool:
        for outcome in pool.map(one_round, range(arguments.count)):
            for label, result in outcome:
                results[label].append(result)
    print(json.dumps({label: summary(items) for label, items in results.items()}, indent=2))


if __name__ == "__main__":
    main()
