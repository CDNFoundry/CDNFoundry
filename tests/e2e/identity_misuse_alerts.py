#!/usr/bin/env python3
"""The alerts for a misused identity fire on a running development stack, and the trial stage notifies nobody.

The identity of a development edge is copied to another container, as a thief would: its first use raises
`EdgeIdentityNewAddress`. A certificate that the identity authority signed for no enrolled host is refused and raises
`EdgeIdentityRefused`. An administrator without a second step signs in over the API and raises `AdminSignInWithoutSecondStep`.
The ends of the internal certificates and the TLS version counter are read back from Prometheus; their rules are covered by
`docker/prometheus/alerts.test.yml`, because they need days of history.

    make dev-up && python3 tests/e2e/identity_misuse_alerts.py

Takes about 12 minutes. It adds one administrator and removes it again.
"""
from __future__ import annotations

import json
import pathlib
import secrets
import subprocess
import tempfile
import time
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[2]
CURL = "curlimages/curl:8.16.0"
COMPOSE = ["docker", "compose", "-f", str(ROOT / "compose.dev.yml")]
ALERTS = ("EdgeIdentityNewAddress", "EdgeIdentityRefused", "AdminSignInWithoutSecondStep")


def run(*command: str, check: bool = True, stdin: str | None = None) -> str:
    done = subprocess.run(command, text=True, capture_output=True, input=stdin)
    if check and done.returncode:
        raise AssertionError(f"{' '.join(command[:6])}: {done.stderr[-1500:] or done.stdout[-1500:]}")
    return done.stdout


def tinker(code: str) -> str:
    return run(*COMPOSE, "exec", "-T", "core", "php", "artisan", "tinker", "--execute", code).strip()


def prometheus(query: str) -> list[dict]:
    return json.loads(run(*COMPOSE, "exec", "-T", "prometheus", "wget", "-qO-",
                          "http://127.0.0.1:9090/api/v1/query?query=" + urllib.parse.quote(query)))["data"]["result"]


def main() -> None:
    agent = run(*COMPOSE, "ps", "-q", "edge-agent-a").strip()
    networks = json.loads(run("docker", "inspect", agent))[0]["NetworkSettings"]["Networks"]
    network = next(name for name in networks if name.endswith("_control"))
    email = f"alert-check-{secrets.token_hex(4)}@example.test"
    password = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory(prefix="cdnf-identity-") as directory:
        tmp = pathlib.Path(directory)
        tmp.chmod(0o755)

        def edge_control(name: str) -> str:
            return run("docker", "run", "--rm", "--user", "0", "--network", network, "-v", f"{tmp}:/id:ro", CURL, "-sk", "-o", "/dev/null",
                       "-w", "%{http_code}", "--cert", f"/id/{name}.crt", "--key", f"/id/{name}.key", "https://edge-control:8443/edge/v1/control-addresses")

        identity = json.loads(run("docker", "exec", agent, "cat", "/var/lib/cdnfoundry/agent/identity.json"))
        fields = {key.lower(): value for key, value in identity.items() if isinstance(value, str)}
        (tmp / "copied.crt").write_text(next(v for v in fields.values() if "BEGIN CERTIFICATE" in v))
        (tmp / "copied.key").write_text(next(v for v in fields.values() if "PRIVATE KEY" in v))
        edge = next(v for k, v in fields.items() if k in ("edgeid", "edge_id", "id"))

        # A certificate of this authority that belongs to no host.
        run(*COMPOSE, "exec", "-T", "--user", "0", "core", "sh", "-c",
            "cd /tmp && openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout stray.key -out stray.csr "
            "-subj /CN=00000000-0000-7000-8000-000000000000 && printf 'extendedKeyUsage=clientAuth\\n' > stray.ext && "
            "openssl x509 -req -in stray.csr -CA /run/dev-pki/edge-identity-ca.crt -CAkey /run/dev-pki/edge-identity-ca.key "
            "-set_serial 0x7ffffffffffffff1 -days 2 -extfile stray.ext -out stray.crt")
        for end in ("crt", "key"):
            (tmp / f"stray.{end}").write_text(run(*COMPOSE, "exec", "-T", "--user", "0", "core", "cat", f"/tmp/stray.{end}"))
        run(*COMPOSE, "exec", "-T", "--user", "0", "core", "sh", "-c", "rm -f /tmp/stray.*")
        for file in tmp.iterdir():
            file.chmod(0o644)

        forget = ""
        try:
            # The agent's own address is learned from its next request, and then the first day is over. An address is looked at once an
            # hour, so what an earlier run saw is forgotten: the addresses of this small network are tried one by one.
            address = networks[network]["IPAddress"]
            forget = (f"DB::table('edges')->where('id', '{edge}')->update(['identity_addresses' => null]); "
                      f"foreach (range(1, 254) as $n) {{ Cache::forget('edge-identity-address:{edge}:{address.rsplit('.', 1)[0]}.'.$n); }}")
            tinker(forget)
            for _ in range(20):
                time.sleep(5)
                if address in tinker(f"echo json_encode(App\\Models\\Edge::withHubs()->findOrFail('{edge}')->identity_addresses);"):
                    break
            own = tinker(f"$e = App\\Models\\Edge::withHubs()->findOrFail('{edge}'); $l = $e->identity_addresses; "
                         "$l['since'] = now()->subDays(2)->getTimestamp(); DB::table('edges')->where('id', $e->id)->update(['identity_addresses' => json_encode($l)]); "
                         "echo count($l['addresses']);")
            assert own.isdigit() and int(own) >= 1, f"the agent's own address was not recorded: {own}"
            assert edge_control("copied") == "200", "the copied identity was not accepted"
            tinker(f"App\\Models\\User::factory()->create(['email' => '{email}', 'password' => '{password}', 'type' => 'admin']);")
            body = json.dumps({"email": email, "password": password, "device_name": "alert-check"})
            signed_in = run(*COMPOSE, "exec", "-T", "core", "php", "-r",
                            "$c = stream_context_create(['http' => ['method' => 'POST', 'ignore_errors' => true, 'header' => \"Content-Type: application/json\\r\\nAccept: application/json\", "
                            "'content' => stream_get_contents(STDIN)]]); file_get_contents('http://web:8080/api/auth/login', false, $c); echo $http_response_header[0];", stdin=body)
            assert " 20" in signed_in, signed_in
            print("triggers: copied identity accepted, administrator signed in", flush=True)

            firing: dict[str, float] = {}
            started = time.monotonic()
            while len(firing) < len(ALERTS) and time.monotonic() - started < 900:
                assert edge_control("stray") == "401", "a certificate of no host was accepted"
                for series in prometheus('ALERTS{alertstate="firing",stage="trial"}'):
                    name = series["metric"]["alertname"]
                    if name in ALERTS and name not in firing:
                        firing[name] = time.monotonic() - started
                        print(f"firing: {name} after {firing[name]:.0f} s", flush=True)
                time.sleep(15)
            assert set(firing) == set(ALERTS), f"did not fire: {sorted(set(ALERTS) - set(firing))}"

            # One real request through a cell, so the TLS version counter has something to say.
            edge_network = next(name for name in networks if name.endswith("_edge"))
            run("docker", "run", "--rm", "--network", edge_network, CURL, "-s", "-o", "/dev/null", "http://edge-a:8080/")
            time.sleep(45)
            held = json.loads(run(*COMPOSE, "exec", "-T", "alertmanager", "wget", "-qO-", "http://127.0.0.1:9093/api/v2/alerts"))
            trial = {a["labels"]["alertname"]: [r["name"] for r in a["receivers"]] for a in held if a["labels"].get("stage") == "trial"}
            assert trial and all(receivers == ["trial"] for receivers in trial.values()), trial
            ends = {s["metric"]["certificate"]: float(s["value"][1]) for s in prometheus("cdnfoundry_internal_certificate_expires_seconds")}
            assert ends.get("identity-authority", 0) > 0, ends
            versions = {s["metric"]["version"] for s in prometheus('cdnf_edge_tls_requests_total{job="vector"} > 0')}
            assert versions and versions <= {"TLSv1.2", "TLSv1.3", "none", "other"}, versions
            print(f"held back from every team: {sorted(trial)}; certificates: {sorted(ends)}; TLS versions: {sorted(versions)}")
        finally:
            tinker(f"App\\Models\\User::where('email', '{email}')->first()?->tokens()->delete(); App\\Models\\User::where('email', '{email}')->delete();")
            if forget:
                tinker(forget)
    print("identity_misuse_alerts=passed")


if __name__ == "__main__":
    main()
