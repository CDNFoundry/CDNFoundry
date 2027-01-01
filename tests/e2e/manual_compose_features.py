"""What the optional features do while a manual Compose installation is upgraded. Used by `manual_compose_upgrade.py`.

One domain with a proxied record is served from the older release on. Then, in the order of a real upgrade:

  mixed         the control host is new and the edge is old. Every stored switch must be as it was and every new one off. Then each
                feature that starts on in a new installation is turned on and used by the domain, and the old edge must go on
                serving it. What an old edge cannot serve must be refused with the reason.
  upgraded      the edge is new. The choices made before must now work, without saving them again.
  rolled_back   the older release runs on the upgraded database, and still serves the domain.

An older release that already has these features (2.12.0 and later) must serve them on its edge at once, also when the new control
plane adds a field the old edge does not know, such as the key exchange of an origin, and must keep serving them after the roll back.
"""

import json
import re
import time
import uuid

import manual_compose_install as install

DOMAIN = "compat.example.org"
ORIGINS = {"first": f"{install.SUBNET}.51", "pool": f"{install.SUBNET}.52"}
# On in a new installation. The HTTPS redirect is tested apart: an edge of the older release redirects without a certificate too.
SWITCHES = {
    "certificates": ["acme_ari_enabled"], "crawlers": ["enabled"], "dns_records": ["wildcard_records"], "internet": ["enabled", "public_sources"],
    "investigate": ["enabled", "outside_lookups"], "load_balancing": ["enabled"], "log_push": ["domain_user_log_push", "otlp_export"], "notifications": ["domain_user_channels"],
    "origin_monitoring": ["enabled", "manual_tests_when_off"], "protection": ["export_audit_entries"],
    "public_headers": ["show_pop_location"], "threat_lists": ["tor_exits"], "virtual_patches": ["enabled"],
}


class Features:
    def __init__(self, shells: dict[str, install.Shell]) -> None:
        self.shells, self.control = shells, shells["control"]
        self.results: list[str] = []
        for name, address in ORIGINS.items():
            install.run("docker", "run", "-d", "--name", f"{install.PREFIX}-origin-{name}", "--network", install.PREFIX, "--ip", address, "python:3.13-alpine",
                        "sh", "-c", f"mkdir /w && cd /w && echo origin-{name} > index.html && exec python3 -m http.server 80")

    def php(self, code: str) -> str:
        path = "/tmp/compat.php"
        install.run("docker", "exec", "-i", f"{install.PREFIX}-control", "sh", "-c", f"cat > {path}", input=code)
        output = self.control.run_script(f'dc exec -T -e HOME=/tmp -e XDG_CONFIG_HOME=/tmp core php artisan tinker --no-ansi --execute="$(cat {path})" 2>&1')
        found = re.search(r"RESULT:(.*?):END", output, re.S)
        assert found, output[-3000:]
        return re.sub(r"[\r\n]", "", found.group(1))

    def api(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        script = "/tmp/compat-body.json"
        install.run("docker", "exec", "-i", f"{install.PREFIX}-control", "sh", "-c", f"cat > {script}", input=json.dumps(body or {}))
        install.run("docker", "exec", f"{install.PREFIX}-control", "sh", "-c",
                    f"curl -sS -m 60 -o /tmp/compat-answer.json -w '%{{http_code}}' -X {method} -H 'Authorization: Bearer {self.token}' -H 'Accept: application/json' "
                    f"-H 'Content-Type: application/json' -H 'Idempotency-Key: {uuid.uuid4()}' --data @{script} http://127.0.0.1:8080/api{path} > /tmp/compat-status")
        read = install.run("docker", "exec", f"{install.PREFIX}-control", "sh", "-c", "cat /tmp/compat-status; echo; cat /tmp/compat-answer.json").stdout
        status, _, text = read.partition("\n")
        return int(status), json.loads(text) if text.strip().startswith("{") else {"text": text[:500]}

    def accepted(self, method: str, path: str, body: dict | None = None) -> dict:
        status, answer = self.api(method, path, body)
        assert status in (200, 201, 202, 204), (method, path, status, answer)
        return answer.get("data", {})

    def fetch(self, name: str = "www") -> str:
        """What a visitor of the domain gets from the edge."""
        return install.run("docker", "exec", f"{install.PREFIX}-control", "curl", "-s", "-m", "5", "-H", f"Host: {name}.{DOMAIN}",
                           f"http://{install.ADDRESSES['edge']}/?fresh={time.time_ns()}", check=False).stdout.strip()

    def serves(self, expected: str, name: str = "www", seconds: int = 180) -> None:
        deadline = time.monotonic() + seconds
        while (got := self.fetch(name)) != expected:
            assert time.monotonic() < deadline, f"{name}.{DOMAIN} answers {got[:200]!r}, not {expected!r}"
            time.sleep(3)

    def deployed(self, seconds: int = 180) -> None:
        """The edge runs the newest revision of the domain, not only an earlier one that also answers."""
        deadline = time.monotonic() + seconds
        code = f"$d=App\\Models\\Domain::where('name','{DOMAIN}')->first();echo 'RESULT:',json_encode([$d->revision,$d->active_edge_revision]),':END';"
        while len(set(pair := json.loads(self.php(code)))) != 1:
            assert time.monotonic() < deadline, f"wanted revision {pair[0]}, the edge has {pair[1]}"
            time.sleep(5)

    def switches(self) -> dict[str, bool]:
        return json.loads(self.php(
            "$o=[];foreach(Illuminate\\Support\\Facades\\DB::table('system_settings')->pluck('values','group') as $g=>$v)"
            "foreach(json_decode($v,true) as $k=>$x)if(is_bool($x))$o[$g.'.'.$k]=$x;echo 'RESULT:',json_encode($o),':END';"))

    def started(self) -> None:
        """On the older release: a verified domain with one proxied record, and one switch that is not at its default."""
        self.token = self.php("$u=App\\Models\\User::where('type','admin')->first();echo 'RESULT:',$u->createToken('compat')->plainTextToken,':END';")
        self.domain = self.php(
            f"$d=App\\Models\\Domain::create(['name'=>'{DOMAIN}','display_name'=>'Compat','revision'=>1,'lifecycle_state'=>'active','nameservers_verified_at'=>now()]);echo 'RESULT:',$d->id,':END';")
        self.record = self.accepted("POST", f"/domains/{self.domain}/dns/records", self.proxied("www"))["id"]
        self.control.run_script("dc exec -T core php artisan cdnf:platform:settings:set public_headers '{\"show_pop_location\":true}'")
        self.serves("origin-first")
        self.before = self.switches()
        self.known = "load_balancing.enabled" in self.before
        print("one domain is served by the older release", flush=True)

    @staticmethod
    def proxied(name: str) -> dict:
        return {"type": "A", "name": name, "ttl": 60, "mode": "proxied", "origin": Features.origin("first")}

    @staticmethod
    def origin(which: str) -> dict:
        return {"host": ORIGINS[which], "port": 80, "scheme": "http", "host_header": f"www.{DOMAIN}", "sni": None, "verify_tls": False,
                "connect_timeout_ms": 1000, "response_timeout_ms": 5000, "retry_count": 0, "websocket": False}

    def mixed(self) -> None:
        now = self.switches()
        changed = {key: value for key, value in self.before.items() if now.get(key) != value}
        assert not changed, f"the upgrade changed stored switches: {changed}"
        added = {key: value for key, value in now.items() if key not in self.before}
        assert (added or self.known) and not any(added.values()), f"the upgrade turned something on: {added}"
        print(f"upgrade: {len(self.before)} stored switches unchanged, {len(added)} new ones all off", flush=True)
        self.serves("origin-first")

        for group, fields in SWITCHES.items():
            self.accepted("PATCH", f"/admin/system/settings/{group}", {"values": dict.fromkeys(fields, True)})
        self.accepted("PUT", f"/domains/{self.domain}/security/crawlers", {"search": True, "ai": False})
        self.accepted("PUT", f"/domains/{self.domain}/security/virtual-patches", {"action": "log"})
        pool = self.accepted("POST", f"/domains/{self.domain}/origin-pools", {"name": "second", "origins": [{**self.origin("pool"), "weight": 1}]})
        self.accepted("PUT", f"/domains/{self.domain}/dns/records/{self.record}/load-balancing", {"pools": [pool["id"]]})
        self.accepted("POST", f"/domains/{self.domain}/dns/records", {"type": "A", "name": "*.dns", "content": "192.0.2.77", "ttl": 60, "mode": "dns_only"})
        if self.known:
            self.add_wildcard()
            # Only an HTTPS origin stores the key exchange. Nothing listens there: the old edge has to take the revision, not to serve it.
            record = {**self.proxied("tls"), "origin": {**self.origin("first"), "scheme": "https", "port": 443, "key_exchange": "classic"}}
            stored = self.accepted("POST", f"/domains/{self.domain}/dns/records", record)
            assert stored["origin"].get("key_exchange") == "classic", stored
            self.deployed()
            self.serves("origin-pool")
            self.serves("origin-first", "anna")
            print("new control, old edge: the old edge has the newest revision and serves the pool and the wildcard, also with an origin setting it does not know", flush=True)
            return
        status, answer = self.api("POST", f"/domains/{self.domain}/dns/records", self.proxied("*"))
        assert status == 422 and "Upgrade the edges first" in json.dumps(answer), (status, answer)
        self.deployed()
        self.serves("origin-first")
        print("new control, old edge: every offered feature is on and used; the old edge has the newest revision and still serves the domain "
              "from its own origin, and a proxied wildcard is refused until the edge is upgraded", flush=True)

    def add_wildcard(self) -> None:
        self.wildcard = self.accepted("POST", f"/domains/{self.domain}/dns/records", {**self.proxied("*"), "origin": {**self.origin("first"), "host_header": f"*.{DOMAIN}"}})["id"]

    def upgraded(self) -> None:
        self.serves("origin-pool", seconds=300)
        if not self.known:
            self.add_wildcard()
        self.deployed()
        self.serves("origin-first", "anna")
        security = json.loads(self.php(f"echo 'RESULT:',json_encode(App\\Support\\SecurityConfig::compile(App\\Models\\Domain::find({self.domain}))),':END';"))
        assert security["crawlers"]["search"] is True and security["virtual_patches"]["action"] == "log", security
        attack = install.run("docker", "exec", f"{install.PREFIX}-control", "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-A", "bingbot/2.0", "-H", f"Host: www.{DOMAIN}",
                             f"http://{install.ADDRESSES['edge']}/?bot").stdout
        assert attack == "200", attack
        print("new edge: the pool, the wildcard, the crawlers and the patches work without saving them again", flush=True)
        # This domain has no certificate, so the redirect must wait and plain HTTP must go on answering.
        self.accepted("PATCH", "/admin/system/settings/proxy_defaults", {"values": {"redirect_https": True}})
        self.php(f"App\\Models\\Domain::find({self.domain})->increment('revision');App\\Jobs\\ReconcileEdgeDomain::dispatch({self.domain});echo 'RESULT:1:END';")
        self.deployed()
        self.serves("origin-pool")
        self.accepted("PATCH", "/admin/system/settings/proxy_defaults", {"values": {"redirect_https": False}})
        print("new edge: the HTTPS redirect waits for a certificate", flush=True)
        self.restarts()
        self.measures()

    def restarts(self) -> None:
        """A change saved while the cells restart must arrive, and must not move the domain to another cell."""
        placed = f"echo 'RESULT:',json_encode(App\\Models\\DomainEdgeCell::where('domain_id',{self.domain})->get(['edge_id','active_cell_id','target_cell_id'])),':END';"
        before = json.loads(self.php(placed))
        self.shells["edge"].run_script("dc --profile edge restart edge-agent $(dc --profile edge ps --services | grep '^cell-')")
        self.php(f"App\\Models\\Domain::find({self.domain})->increment('revision');App\\Jobs\\ReconcileEdgeDomain::dispatch({self.domain});echo 'RESULT:1:END';")
        self.deployed()
        self.serves("origin-pool")
        assert [row["active_cell_id"] for row in before] == [row["active_cell_id"] for row in json.loads(self.php(placed))], "the restart moved the domain"
        print("edge restart: a change saved meanwhile arrived, and the domain kept its cell", flush=True)

    def measures(self) -> None:
        """A measurement says what is missing, and works after the commands of the guide."""
        host = {"q": "example.com", "checks": ["dns", "tcp", "http"]}
        first = self.ended(self.accepted("POST", "/admin/internet/diagnostics", host))
        assert first["status"] == "failed" and "origin health-check worker" in str(first), first
        page = (install.ROOT / "docs/deployment/manual/optional-features.md").read_text()
        self.shells["edge"].run_script(re.search(r"^dc --profile edge --profile origin-probe up -d --wait", page, re.M).group(0))
        time.sleep(75)
        second = self.ended(self.accepted("POST", "/admin/internet/diagnostics", host))
        assert second["status"] == "succeeded", second
        rows = self.accepted("GET", f"/admin/internet/measurements?operation_id={second['id']}")
        assert rows and rows[0]["result"]["tcp"]["state"] == "answered", rows
        print("Internet Intelligence: names the missing worker, and measures after the command of the guide", flush=True)

    def ended(self, operation: dict) -> dict:
        identifier = operation.get("operation_id") or operation["id"]
        for _ in range(60):
            answer = self.accepted("GET", f"/operations/{identifier}")
            if answer["status"] not in ("pending", "running"):
                return {**answer, "id": identifier}
            time.sleep(3)
        raise AssertionError(answer)

    def before_roll_back(self) -> None:
        """What the upgrade notes ask for: the gateway of 2.11.0 does not start with a proxied wildcard."""
        if self.known:
            return
        self.accepted("DELETE", f"/domains/{self.domain}/dns/records/{self.wildcard}")
        self.deployed()

    def rolled_back(self) -> None:
        self.serves("origin-pool" if self.known else "origin-first", seconds=300)
        if self.known:
            self.serves("origin-first", "anna")
        print("rolled back: the older release serves the domain again, " + ("with its pool and wildcard" if self.known else "from the record's own origin"), flush=True)

    @staticmethod
    def cleanup() -> None:
        for name in ORIGINS:
            install.run("docker", "rm", "-f", f"{install.PREFIX}-origin-{name}", check=False)
