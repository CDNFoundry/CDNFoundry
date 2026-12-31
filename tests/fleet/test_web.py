from __future__ import annotations

import http.client
import json
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from test_inventory import HOST as HOST_INVENTORY  # noqa: E402

from cdnfoundry_fleet import release  # noqa: E402
from cdnfoundry_fleet.cli import main  # noqa: E402
from cdnfoundry_fleet.common import ValidationError  # noqa: E402
from cdnfoundry_fleet.ssh import SshError  # noqa: E402
from cdnfoundry_fleet.vault import Vault  # noqa: E402
from cdnfoundry_fleet.web import FleetWeb, make_server, require_loopback  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PASS = "correct horse battery"
PAGES = ["/", "/deploy", "/dns", "/tls", "/nodes", "/inventory", "/topology", "/design", "/security", "/upgrade", "/config", "/rollback", "/backups", "/ha", "/secrets", "/history"]


@dataclass
class R:
    code: int = 0
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0


class Fake:
    """Stands in for SSH: records what ran, answers the way a healthy node does, or refuses."""

    down = False
    ran: list[str] = []

    def __init__(self, work: Path) -> None:
        self.work = work

    def ensure_fleet_key(self):
        return "ssh-ed25519 AAAAFLEETPUBLICKEY cdnfoundry-fleet"

    def pin_host_key(self, target):
        return target.host

    def run(self, target, command, **_):
        Fake.ran.append(command)
        if Fake.down:
            raise SshError("connection refused")
        if command == "true":
            return R()
        if "__cdnfoundry_inventory__" in command:
            return R(0, HOST_INVENTORY)
        if command.startswith("docker logs"):
            return R(0, "listening\nAPI_TOKEN=abc123\n")
        if "ps -a --format json" in command:
            return R(0, "")
        if "RELEASE" in command:
            return R(0, "v2.0.0\n")
        return R()

    def upload_tree(self, *_a, **_k):
        pass


@pytest.fixture()
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CDNF_FLEET_PASSPHRASE", PASS)
    vault_path = tmp_path / "fleet.db"
    assert main(["init", "--vault", str(vault_path), "--non-interactive", "--operator-domain", "ops.example.test",
                 "--platform-domain", "cdn.example.test", "--release", "v2.0.0"]) == 0
    Fake.down, Fake.ran = False, []
    web = FleetWeb(Vault(vault_path, PASS), ROOT, tmp_path / "bundles", transport_factory=Fake)
    server = make_server(web, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield web, server.server_address[1]
    server.shutdown()


def get(port: int, path: str, host: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port)
    conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    r = conn.getresponse()
    return r.status, r.read().decode(), r


def post(port: int, path: str, data: dict[str, str]):
    conn = http.client.HTTPConnection("127.0.0.1", port)
    conn.request("POST", path, urllib.parse.urlencode(data), {"Content-Type": "application/x-www-form-urlencoded"})
    r = conn.getresponse()
    return r.status, r.read().decode(), r


def wait_job(port: int, location: str) -> str:
    for _ in range(100):
        body = get(port, location.split("?")[0])[1]
        if "Running" not in body:
            return body
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def add_node(web, port, name="control-1", role="control", ip="203.0.113.5"):
    return post(port, "/nodes/add", {"csrf": web.csrf, "name": name, "role": role, "public_ipv4": ip, "ssh_port": "2222", "ssh_user": "root"})


def test_backup_page_refreshes_durable_receipts_and_full_snapshot_ids(served, monkeypatch):
    from cdnfoundry_fleet.engine import ControlActions
    web, port = served
    snapshot = 'a' * 64
    monkeypatch.setattr(ControlActions, 'backups', lambda _: [{'status':'succeeded','snapshot_id':snapshot,'size_bytes':1253702,'created_at':'2026-11-21 16:41:38'}])
    assert 'Refresh backups' in get(port, '/backups')[1]
    status, _, response = post(port, '/backups/refresh', {'csrf':web.csrf})
    assert status == 303
    wait_job(port, response.getheader('Location'))
    body = get(port, '/backups')[1]
    assert snapshot in body and '1253702' in body and 'Succeeded' in body


def test_failed_backup_history_refresh_retains_previous_receipts_and_shows_error(served, monkeypatch):
    from cdnfoundry_fleet.engine import ControlActions
    web, port = served
    web.backup_history = [{'status':'succeeded','snapshot_id':'b'*64}]
    def fail(_):
        raise SshError('unreachable')
    monkeypatch.setattr(ControlActions, 'backups', fail)
    _, _, response = post(port, '/backups/refresh', {'csrf':web.csrf})
    wait_job(port, response.getheader('Location'))
    body = get(port, '/backups')[1]
    assert 'Cannot refresh backup history' in body and 'b'*64 in body


def test_a_verified_backup_receipt_survives_a_failed_history_refresh(served, monkeypatch):
    from cdnfoundry_fleet.engine import ControlActions
    web, _ = served
    receipt = json.dumps({'status':'succeeded','snapshot_id':'c'*64,'verified_at':'2026-11-21T12:00:00Z'})
    monkeypatch.setattr(ControlActions, 'backup_now', lambda _: receipt)
    def fail(_):
        raise SshError('connection lost after backup completed')
    monkeypatch.setattr(ControlActions, 'backups', fail)
    result = web._backup_now(None)
    assert receipt in result and 'Backup saved.' in result
    assert web.backup_history_error


def test_refuses_any_bind_address_but_loopback() -> None:
    assert require_loopback("127.0.0.1") == "127.0.0.1"
    for host in ("0.0.0.0", "::", "192.168.1.5", "localhost", ""):
        with pytest.raises(ValidationError):
            require_loopback(host)
    assert main(["web", "--host", "0.0.0.0"]) == 3


def test_every_page_renders_with_landmarks_title_and_no_script(served) -> None:
    _, port = served
    for path in PAGES:
        status, body, r = get(port, path)
        assert status == 200, path
        assert '<html lang="en">' in body and "<title>" in body and "<main>" in body and "<h1>" in body
        assert "<script>" not in body.lower() and '<script src="/assets/fleet.js" defer>' in body
        assert "default-src 'none'" in r.getheader("Content-Security-Policy")


def test_every_page_carries_the_project_mark_as_its_icon(served) -> None:
    _, port = served
    assert '<link rel="icon" href="/assets/favicon.svg" type="image/svg+xml">' in get(port, "/")[1]
    status, body, r = get(port, "/assets/favicon.svg")
    assert status == 200 and r.getheader("Content-Type") == "image/svg+xml" and "<svg" in body


def test_empty_fleet_says_what_to_do_first(served) -> None:
    assert "Add the control node" in get(served[1], "/")[1]


def test_unknown_page_and_rebound_host(served) -> None:
    assert get(served[1], "/nope")[0] == 404
    assert get(served[1], "/", host="evil.example")[0] == 403


def test_post_without_the_csrf_token_is_refused_and_changes_nothing(served) -> None:
    web, port = served
    status, body, _ = post(port, "/nodes/add", {"name": "pop-1", "role": "edge", "public_ipv4": "203.0.113.5"})
    assert status == 400 and "expired" in body
    assert web.read(lambda e: e.state())["nodes"] == {}


def test_the_add_form_takes_a_region_a_location_and_a_provider(served) -> None:
    web, port = served
    assert all(f'name="{field}"' in get(port, "/nodes")[1] for field in ("region", "location", "provider"))
    status, _, _ = post(port, "/nodes/add", {"csrf": web.csrf, "name": "dns-1", "role": "dns", "region": "eu", "location": "frankfurt", "provider": "example-cloud",
                                          "public_ipv4": "203.0.113.5", "ssh_port": "22", "ssh_user": "root"})
    assert status == 303
    node = web.read(lambda e: e.state())["nodes"]["dns-1"]
    assert (node["region"], node["location"], node["provider"]) == ("eu", "frankfurt", "example-cloud")
    status, _, _ = post(port, "/nodes/add", {"csrf": web.csrf, "name": "dns-2", "role": "dns", "public_ipv4": "203.0.113.6", "ssh_port": "22", "ssh_user": "root"})
    node = web.read(lambda e: e.state())["nodes"]["dns-2"]
    assert (node["region"], node["location"]) == ("global", "global") and "provider" not in node


def test_an_application_node_is_added_with_its_private_address_and_stays_held(served) -> None:
    web, port = served
    add_node(web, port)
    status, _, _ = post(port, "/nodes/control-1/private-address", {"csrf": web.csrf, "private_address": "10.20.0.10"})
    assert status == 303 and web.read(lambda e: e.state())["nodes"]["control-1"]["private_address"] == "10.20.0.10"
    status, _, _ = post(port, "/nodes/add", {"csrf": web.csrf, "name": "app-1", "role": "application", "public_ipv4": "203.0.113.6",
                                          "private_address": "10.20.0.11", "ssh_port": "22", "ssh_user": "root"})
    assert status == 303
    node = web.read(lambda e: e.state())["nodes"]["app-1"]
    assert node["private_address"] == "10.20.0.11" and node["draining"] is True
    page = get(port, "/nodes/app-1")[1]
    assert "Add this node" in page and 'action="/nodes/app-1/private-address"' in page and "behind the control node" in page


def test_a_database_node_is_added_with_its_member_kind_and_is_not_installed_from_its_page(served) -> None:
    web, port = served
    add_node(web, port)
    status, _, _ = post(port, "/nodes/add", {"csrf": web.csrf, "name": "db-1", "role": "database", "database_member": "standby", "public_ipv4": "203.0.113.7",
                                          "private_address": "10.20.0.21", "ssh_port": "22", "ssh_user": "root"})
    assert status == 303
    node = web.read(lambda e: e.state())["nodes"]["db-1"]
    assert node["database_member"] == "standby" and node["draining"] is True
    page = get(port, "/nodes/db-1")[1]
    assert "database enable" in page and "Add this node" not in page


def test_a_public_address_is_refused_as_a_private_address(served) -> None:
    web, port = served
    add_node(web, port)
    status, _, _ = post(port, "/nodes/control-1/private-address", {"csrf": web.csrf, "private_address": "8.8.8.8"})
    assert status == 400 and "private_address" not in web.read(lambda e: e.state())["nodes"]["control-1"]


def test_add_node_shows_its_plan_and_the_one_fleet_public_key(served, tmp_path: Path) -> None:
    web, port = served
    status, _, r = add_node(web, port)
    assert status == 303 and r.getheader("Location").startswith("/nodes/control-1")
    page = get(port, "/nodes/control-1")[1]
    assert "prereq" in page and "Install and start this node" in page
    assert "control-1" in get(port, "/nodes")[1]
    nodes_page = get(port, "/nodes")[1]
    assert "AAAAFLEETPUBLICKEY" in nodes_page and "authorized_keys" in nodes_page
    assert "PRIVATE KEY" not in nodes_page and "ssh_key" not in nodes_page
    assert b"ops.example.test" not in (tmp_path / "fleet.db").read_bytes()


def test_a_pop_plan_asks_for_its_location(served) -> None:
    web, port = served
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    page = get(port, "/nodes/pop-1")[1]
    assert "enroll" in page and "Country code" in page


def test_check_runs_as_a_job_and_reports_an_unreachable_node(served) -> None:
    web, port = served
    add_node(web, port)
    Fake.down = True
    status, _, r = post(port, "/check", {"csrf": web.csrf})
    assert status == 303 and r.getheader("Location").startswith("/jobs/")
    assert "Finished" in wait_job(port, r.getheader("Location"))
    body = get(port, "/")[1]
    assert "control-1: Host reachable" in body and "connection refused" in body
    assert "Healthy at last check" in body


def test_check_of_a_healthy_node_passes_host_and_release(served) -> None:
    web, port = served
    add_node(web, port)
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    wait_job(port, r.getheader("Location"))
    assert not any(c.node == "control-1" and c.name in {"Host reachable", "Release matches"} and not c.ok for c in web.last_checks)


def test_one_action_runs_at_a_time(served) -> None:
    web, port = served
    web.write_lock.acquire()
    try:
        status, body, _ = post(port, "/config/apply", {"csrf": web.csrf})
        assert status == 400 and "Another action is running" in body
    finally:
        web.write_lock.release()


def test_destructive_actions_need_the_typed_confirmation(served) -> None:
    web, port = served
    for path, data in (("/rollback/run", {}), ("/backups/restore", {"snapshot": "a" * 64, "node": "control-1"}), ("/secrets/rotate", {"secret": "metrics-token"})):
        status, body, _ = post(port, path, {"csrf": web.csrf, "confirm": "yes", **data})
        assert status == 400 and "Type exactly" in body, path
    status, body, _ = post(port, "/secrets/rotate", {"csrf": web.csrf, "secret": "app-key", "confirm": "ROTATE"})
    assert status == 400 and "only through the CLI" in body


def test_upgrade_shows_a_plan_for_a_signed_manifest_and_refuses_an_unsigned_one(served, tmp_path: Path) -> None:
    web, port = served
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    private, public = release.generate_key(tmp_path / "keys")
    assert post(port, "/upgrade/trust", {"csrf": web.csrf, "key": public.read_text()})[0] == 303
    import re

    env = {n: f"ghcr.io/o/{n.lower()}@sha256:{'a' * 64}" for n in set(re.findall(r"\$\{(CDNF_[A-Z_]+_IMAGE)", (ROOT / "compose.prod.yml").read_text()))}
    manifest = release.build(ROOT, release="v2.0.1", env_images=env)
    doc = release.sign_file(manifest, private.read_bytes())
    status, body, _ = post(port, "/upgrade/plan", {"csrf": web.csrf, "manifest": json.dumps(doc)})
    assert status == 200 and "Upgrade the fleet" in body and "pop-1: prepull" in body
    status, body, _ = post(port, "/upgrade/plan", {"csrf": web.csrf, "manifest": json.dumps({"manifest": manifest})})
    assert status == 400 and "not signed" in body


def test_history_records_actions_with_the_operator(served) -> None:
    web, port = served
    add_node(web, port)
    page = get(port, "/history")[1]
    assert "Add node" in page and web.operator in page


def test_check_job_lists_every_node_as_a_task_and_ticks_them(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    page = wait_job(port, r.getheader("Location"))
    assert 'data-step="control-1:check"' in page and 'data-step="pop-1:check"' in page
    tasks = page.split('class="tasks-wrap"')[1].split('class="log-tools"')[0]
    assert 'data-state="running"' not in tasks and "2 of 2 steps" in page
    assert "control-1: " in page.split("<pre")[1]
    assert "<progress" in page and 'href="' + r.getheader("Location") + '/log.txt"' in page


def test_a_failed_install_offers_a_retry_that_resumes_the_installation(served) -> None:
    web, _ = served
    from cdnfoundry_fleet.web import Job

    deploy = Job("d1", "Deploy the fleet")
    deploy.finish("failed", "Stopped at pop-1:gate")
    view = web._job_view(deploy)
    assert 'action="/deploy/continue"' in view and 'data-testid="job-retry-button"' in view and 'data-state="failed"' in view
    assert 'data-testid="job-retry-button"' not in web._job_view(Job("c1", "Check the fleet"))


def test_job_event_stream_replays_then_ends_with_done(served) -> None:
    web, port = served
    add_node(web, port)
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    location = r.getheader("Location")
    wait_job(port, location)
    status, body, resp = get(port, location + "/events?after=0")
    assert status == 200 and resp.getheader("Content-Type") == "text/event-stream"
    kinds = [json.loads(chunk[chunk.index("data: ") + 6:])["type"] for chunk in body.strip().split("\n\n") if "data: " in chunk]
    assert kinds[0] == "plan" and kinds[-1] == "done" and "step" in kinds
    status, tail, _ = get(port, location + "/events?after=999")
    assert status == 200 and tail.strip() == ""


def test_unknown_job_stream_and_log_are_not_found(served) -> None:
    _, port = served
    assert get(port, "/jobs/nope/events")[0] == 404 and get(port, "/jobs/nope/log.txt")[0] == 404


def test_log_download_is_plain_text(served) -> None:
    web, port = served
    add_node(web, port)
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    location = r.getheader("Location")
    wait_job(port, location)
    web.jobs[location.rsplit("/", 1)[1]].line("custom line")
    status, body, resp = get(port, location + "/log.txt")
    assert status == 200 and resp.getheader("Content-Type").startswith("text/plain") and "custom line" in body


def test_a_running_action_can_be_asked_to_stop_and_the_page_says_so(served) -> None:
    web, port = served
    gate = threading.Event()

    def slow(engine):
        engine.progress.plan([{"id": "n:one", "node": "n", "kind": "pin", "label": "n: pin"}])
        engine.progress.step("n:one", "running")
        gate.wait(5)
        engine.progress.step("n:one", "ok")
        return "done"

    job = web.run_job("Slow action", slow, "test")
    for _ in range(100):
        if job.steps:
            break
        time.sleep(0.05)
    page = get(port, f"/jobs/{job.id}")[1]
    assert "Stop after this step" in page and 'data-state="running"' in page
    assert post(port, f"/jobs/{job.id}/cancel", {"csrf": "wrong"})[0] == 400
    assert post(port, f"/jobs/{job.id}/cancel", {"csrf": web.csrf})[0] == 303
    assert job.cancel_requested
    gate.set()
    wait_job(port, f"/jobs/{job.id}")
    assert post(port, f"/jobs/{job.id}/cancel", {"csrf": web.csrf})[0] == 400


def test_history_keeps_the_log_and_steps_of_a_finished_action(served) -> None:
    web, port = served
    add_node(web, port)
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    wait_job(port, r.getheader("Location"))
    for _ in range(50):
        if any(h["kind"] == "check" for h in web.vault.history()):
            break
        time.sleep(0.1)
    detail = json.loads(next(h for h in web.vault.history() if h["kind"] == "check")["detail"])
    assert detail["steps"][0]["label"] == "control-1: check" and isinstance(detail["log"], list)


def test_leaving_a_running_action_and_coming_back_shows_it_on_every_page(served) -> None:
    web, port = served
    add_node(web, port)
    gate = threading.Event()

    def slow(engine):
        engine.progress.plan([{"id": "control-1:pin", "node": "control-1", "kind": "pin", "label": "control-1: pin"}] * 1)
        engine.progress.step("control-1:pin", "running")
        gate.wait(120)  # released below; long enough for the pages to load on a busy machine
        engine.progress.step("control-1:pin", "ok")
        return "ok"

    job = web.run_job("Deploy the fleet", slow, "deploy")
    for _ in range(100):
        if job.steps:
            break
        time.sleep(0.05)
    for path in ("/", "/nodes", "/history"):
        page = get(port, path)[1]
        assert 'data-testid="running-banner"' in page and f'/jobs/{job.id}' in page and "0 of 1 steps" in page, path
    deploy = get(port, "/deploy")[1]
    assert 'data-testid="deploy-running"' in deploy and 'data-testid="running-banner"' not in deploy
    gate.set()
    for _ in range(100):
        if job.state != "running":
            break
        time.sleep(0.05)
    assert 'data-testid="finished-banner"' in get(port, "/")[1]
    get(port, f"/jobs/{job.id}")
    assert "finished-banner" not in get(port, "/")[1]


def test_an_interrupted_install_offers_to_continue(served) -> None:
    web, port = served
    add_node(web, port)

    def stops(engine):
        engine.remember_deploy({}, "v2.0.0")
        return type("Out", (), {"ok": False, "failed": "control-1:prereq", "detail": "boom", "rolled_back": [], "done": []})()

    job = web.run_job("Deploy the fleet", stops, "deploy")
    wait_job(port, f"/jobs/{job.id}")
    page = get(port, "/deploy")[1]
    assert 'data-testid="deploy-resume"' in page and "Continue installing 1 host(s)" in page and 'action="/deploy/continue"' in page


def test_continue_without_an_interrupted_install_says_so(served) -> None:
    web, port = served
    status, _, r = post(port, "/deploy/continue", {"csrf": web.csrf})
    assert status == 303
    assert "no interrupted installation" in wait_job(port, r.getheader("Location"))


def wait_for(predicate, tries: int = 100) -> None:
    for _ in range(tries):
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition not met")


def test_inventory_page_asks_for_a_first_read_then_shows_hardware_and_findings(served) -> None:
    web, port = served
    assert "No nodes yet" in get(port, "/inventory")[1]
    add_node(web, port, "control-1")
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    assert "has not read any host" in get(port, "/inventory")[1]
    status, _, r = post(port, "/inventory/refresh", {"csrf": web.csrf})
    assert status == 303
    wait_job(port, r.getheader("Location"))
    page = get(port, "/inventory")[1]
    assert "CPU cores" in page and "16" in page and "6.8.0-60-generic" in page and "Hardware of every host" in page
    assert "vector" in page and "docker disk" in page.lower()


def test_node_page_shows_hardware_containers_logs_link_and_actions(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    _, _, r = post(port, "/nodes/control-1/inventory", {"csrf": web.csrf})
    wait_job(port, r.getheader("Location"))
    page = get(port, "/nodes/control-1")[1]
    assert "Hardware and system" in page and "Intel(R) Xeon" in page and "Synchronized" in page and "eth0" in page
    assert '/nodes/control-1/logs?c=edge-agent' in page and "Check this host" in page and "Read hardware again" in page


def test_container_log_page_hides_credentials_and_refuses_unknown_containers(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    _, _, r = post(port, "/nodes/control-1/inventory", {"csrf": web.csrf})
    wait_job(port, r.getheader("Location"))
    page = get(port, "/nodes/control-1/logs?c=edge-agent")[1]
    assert "listening" in page and "abc123" not in page
    assert "Fleet has not seen that container" in get(port, "/nodes/control-1/logs?c=ghost")[1]
    status, body, _ = get(port, "/api/logs?node=control-1&c=edge-agent;reboot")
    assert status == 400 and "not a container name" in body
    status, body, _ = get(port, "/api/logs?node=control-1&c=edge-agent")
    assert status == 200 and "abc123" not in body


def test_live_probe_updates_states_everywhere_and_the_api(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    Fake.down = True
    status, _, _ = post(port, "/live/refresh", {"csrf": web.csrf})
    assert status == 303
    wait_for(lambda: web.live.updated)
    data = json.loads(get(port, "/api/live")[1])
    assert data["nodes"]["control-1"]["state"] == "offline" and data["interval"] == 0 and data["job"] is None
    assert "Unreachable" in get(port, "/nodes")[1] and "unreachable (connection refused)" in get(port, "/")[1]
    Fake.down = False
    web.live.refresh()
    data = json.loads(get(port, "/api/live")[1])
    assert data["nodes"]["control-1"]["state"] == "degraded" and data["nodes"]["control-1"]["memory"] == 75
    assert "Containers need attention" in get(port, "/nodes")[1]


def test_topology_links_every_host_and_names_its_state(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    web.live.refresh()
    page = get(port, "/")[1]
    assert 'href="/nodes/control-1"' in page and "control-1, control, Containers need attention" in page and "8 cores" in page


def test_check_one_host_runs_as_a_job_for_that_host_only(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    _, _, r = post(port, "/nodes/pop-1/check", {"csrf": web.csrf})
    page = wait_job(port, r.getheader("Location"))
    assert 'data-step="pop-1:check"' in page and 'data-step="control-1:check"' not in page


def test_history_lists_each_action_with_its_steps_and_log(served) -> None:
    web, port = served
    add_node(web, port)
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    wait_job(port, r.getheader("Location"))
    wait_for(lambda: any(h["kind"] == "check" for h in web.vault.history()))
    page = get(port, "/history")[1]
    assert '<details class="entry">' in page and "control-1: check" in page and "Check of the whole stack" in page


def test_live_json_and_logs_are_not_served_before_unlock(tmp_path, monkeypatch) -> None:
    from cdnfoundry_fleet.web_setup import WebGate

    gate = WebGate(tmp_path / "none.db", ROOT, tmp_path / "bundles")
    server = make_server(gate, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        assert get(port, "/api/live")[0] == 404 and get(port, "/api/logs?node=a&c=b")[0] == 404
    finally:
        server.shutdown()


def test_event_stream_delivers_lines_while_the_action_is_still_running(served) -> None:
    web, port = served
    gate = threading.Event()

    def slow(engine):
        engine.say("first line")
        gate.wait(10)
        engine.say("second line")
        return "ok"

    job = web.run_job("Slow action", slow, "test")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", f"/jobs/{job.id}/events?after=0", headers={"Host": f"127.0.0.1:{port}"})
    resp = conn.getresponse()
    seen = ""
    while "first line" not in seen:
        seen += resp.fp.readline().decode()
    assert job.state == "running" and "second line" not in seen
    gate.set()
    while '"type": "done"' not in seen:
        seen += resp.fp.readline().decode()
    assert "second line" in seen
    conn.close()


def test_config_page_sets_monitoring_logs_and_backups_like_the_cli(served) -> None:
    web, port = served
    add_node(web, port)
    page = get(port, "/config")[1]
    assert 'data-testid="monitoring-mode"' in page and 'data-testid="logs-mode"' in page and 'data-testid="backups-mode"' in page
    assert post(port, "/config/feature/monitoring", {"csrf": web.csrf, "mode": "colocated", "host": ""})[0] == 303
    assert post(port, "/config/feature/backups", {"csrf": web.csrf, "mode": "control", "repository": "s3:https://storage.example/b", "region": "eu-1"})[0] == 303
    features = web.read(lambda e: e.features())
    assert features["monitoring"]["mode"] == "colocated"
    assert features["backups"] == {"mode": "control", "repository": "s3:https://storage.example/b", "region": "eu-1"}
    assert "selected" in get(port, "/config")[1]


def test_config_page_saves_backup_credentials_into_the_vault_and_never_shows_them(served) -> None:
    web, port = served
    add_node(web, port)
    page = get(port, "/config")[1]
    assert 'name="access_key"' in page and 'name="secret_key"' in page
    form = {"csrf": web.csrf, "mode": "control", "repository": "s3:https://storage.example/b", "region": "eu-1", "access_key": "AKIATESTKEY", "secret_key": "test-secret-value"}
    assert post(port, "/config/feature/backups", form)[0] == 303
    assert web.read(lambda e: e.store.read_secret("backup-access-key")) == "AKIATESTKEY"
    assert web.read(lambda e: e.store.read_secret("backup-secret-key")) == "test-secret-value"
    assert "test-secret-value" not in get(port, "/config")[1]
    assert post(port, "/config/feature/backups", {**form, "access_key": "", "secret_key": ""})[0] == 303
    assert web.read(lambda e: e.store.read_secret("backup-access-key")) == "AKIATESTKEY"


def test_config_page_refuses_a_log_host_that_does_not_exist_and_an_unknown_setting(served) -> None:
    web, port = served
    code, body, _ = post(port, "/config/feature/logs", {"csrf": web.csrf, "mode": "centralized", "host": "ghost"})
    assert code == 400 and "existing log host" in body
    code, body, _ = post(port, "/config/feature/nothing", {"csrf": web.csrf, "mode": "x"})
    assert code == 400 and "Unknown setting" in body
    assert web.read(lambda e: e.features())["logs"]["mode"] == "disabled"


def test_a_form_with_a_missing_field_or_a_bad_number_is_explained_in_words(served) -> None:
    web, port = served
    code, body, _ = post(port, "/nodes/add", {"csrf": web.csrf, "name": "x"})
    assert code == 400 and "missing the field" in body and "KeyError" not in body
    code, body, _ = post(port, "/deploy/ssh-defaults", {"csrf": web.csrf, "ssh_user": "root", "ssh_port": "abc"})
    assert code == 400 and "Enter a whole number" in body and "invalid literal" not in body


def test_the_standby_form_asks_for_the_ssh_user_and_refuses_a_bad_one(served) -> None:
    web, port = served
    add_node(web, port)
    code, body, _ = post(port, "/ha/check", {"csrf": web.csrf, "name": "control-2", "host": "203.0.113.11", "ssh_user": "Bad User", "ssh_port": "22"})
    assert code == 400 and "SSH user" in body


def test_management_networks_are_added_and_removed_one_at_a_time_from_the_config_page(served) -> None:
    web, port = served
    add_node(web, port)
    page = get(port, "/config")[1]
    assert "Management networks" in page and "No restriction" in page and 'action="/management-networks/add"' in page
    status, body, _ = post(port, "/management-networks/add", {"csrf": web.csrf, "networks": "0.0.0.0/0"})
    assert status == 400 and "0.0.0.0/0" in body
    status, _, r = post(port, "/management-networks/add", {"csrf": web.csrf, "networks": "198.51.100.0/24, 2001:db8::/32 203.0.113.7"})
    assert status == 303 and r.getheader("Location").startswith("/config")
    page = get(port, "/config")[1]
    for entry in ("198.51.100.0/24", "2001:db8::/32", "203.0.113.7/32"):
        assert f"<code>{entry}</code>" in page
    assert page.count('action="/management-networks/remove"') == 3 and "No restriction" not in page
    status, _, _ = post(port, "/management-networks/remove", {"csrf": web.csrf, "network": "203.0.113.7/32"})
    assert status == 303
    page = get(port, "/config")[1]
    assert "<code>203.0.113.7/32</code>" not in page and "<code>198.51.100.0/24</code>" in page
    status, body, _ = post(port, "/management-networks/remove", {"csrf": web.csrf, "network": "192.0.2.0/24"})
    assert status == 400 and "Not in the management networks" in body
    status, body, _ = post(port, "/management-networks/add", {"csrf": "wrong", "networks": "192.0.2.0/24"})
    assert status == 400


@pytest.mark.parametrize('path,names', [('/recover', None), ('/nodes/control-1/recover', ['control-1'])])
def test_recovery_runs_the_shared_engine_as_a_background_job(served, monkeypatch, path, names):
    from cdnfoundry_fleet.actions import Outcome
    from cdnfoundry_fleet.engine import FleetEngine
    web, port = served
    add_node(web, port)
    called = []
    monkeypatch.setattr(FleetEngine, 'recover', lambda self, selected=None: called.append(selected) or Outcome(True, ['control-1']))
    assert 'Recover all enabled hosts' in get(port, '/nodes')[1]
    assert 'Recover this host' in get(port, '/nodes/control-1')[1]
    status, _, response = post(port, path, {'csrf': web.csrf})
    assert status == 303
    assert 'Finished' in wait_job(port, response.getheader('Location'))
    assert called == [names]


def test_recovery_rejects_a_missing_csrf_token(served):
    _, port = served
    assert post(port, '/recover', {})[0] == 400


def test_config_plan_page_shows_the_plan_and_the_service_rows_and_changes_nothing(served) -> None:
    web, port = served
    add_node(web, port)
    page = get(port, "/config")[1]
    assert "Show the plan" in page and "Deploy the changes" in page
    status, body, _ = post(port, "/config/plan", {"csrf": web.csrf})
    assert status == 200 and "Config plan" in body
    assert ("Service-level impact" in body) or "Nothing is touched" in body or "<ol>" in body
    assert post(port, "/config/plan", {"csrf": "wrong"})[0] in (400, 403)


def test_config_page_turns_the_origin_probe_worker_on_and_off_like_the_cli(served) -> None:
    web, port = served
    add_node(web, port)
    assert 'data-testid="origin-probe-mode"' in get(port, "/config")[1]
    assert web.read(lambda e: e.features())["origin_probe"]["mode"] == "enabled", "a new fleet allows the worker; the control plane decides whether it runs"
    assert post(port, "/config/feature/origin_probe", {"csrf": web.csrf, "mode": "disabled"})[0] == 303
    assert post(port, "/config/feature/origin_probe", {"csrf": web.csrf, "mode": "enabled"})[0] == 303
    assert web.read(lambda e: e.features())["origin_probe"] == {"mode": "enabled"}
    assert post(port, "/config/feature/origin_probe", {"csrf": web.csrf, "mode": "sometimes"})[0] != 303
    assert web.read(lambda e: e.features())["origin_probe"] == {"mode": "enabled"}, "an invalid mode changes nothing"
    assert post(port, "/config/feature/origin_probe", {"csrf": web.csrf, "mode": "disabled"})[0] == 303
    assert web.read(lambda e: e.features())["origin_probe"] == {"mode": "disabled"}


HOSTILE_VALUES = ["", " ", "\x00", "../../etc/passwd", "a" * 70000, "💥", "' or 1=1--", "<script>x</script>", "{", "[]", "-1",
                  "99999999999999999999", "null", "%00", "‮", "a\nb"]
POST_PATHS = ["/", "/check", "/config", "/inventory", "/inventory/refresh", "/live/refresh", "/management-networks/add",
              "/management-networks/remove", "/tls/set", "/tls/local", "/tls/remove", "/dns/check", "/deploy/ssh-defaults",
              "/deploy/test", "/deploy/review", "/nodes/x/check", "/nodes/x/inventory", "/nodes/%00/check", "/jobs/x/cancel",
              "/jobs/../../cancel", "/upgrade", "/rollback", "/backups", "/ha", "/secrets", "/nope"]
FIELDS = ["name", "node", "host", "port", "user", "key", "cidr", "network", "manifest", "token", "release", "domain", "mode",
          "certificate", "private_key", "action", "confirm", "role", "address", "ssh_port"]


def raw(port: int, request: bytes) -> bytes:
    import socket

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


def test_hostile_forms_and_requests_always_get_an_answer(served, capfd):
    import random

    web, port = served
    rng = random.Random(7)
    for path in POST_PATHS:
        for _ in range(4):
            form = {rng.choice(FIELDS): rng.choice(HOSTILE_VALUES) for _ in range(rng.randint(0, 6))}
            status, _body, _ = post(port, path, form)
            assert status in {200, 303, 400, 403, 404, 409, 413}, (path, form, status)
    for path in PAGES + ["/jobs/x/events", "/jobs/x/log.txt", "/api/logs?node=%00&c=../../x", "/%00", "/" + "a" * 5000,
                         "/nodes/%F0%9F%92%A5", "/deploy?step=-1&node=../../x", "/tls?msg=" + "x" * 5000]:
        status, _body, _ = get(port, path)
        assert status < 600, path
    for request in [b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\n\r\n",
                    b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -5\r\n\r\nabc",
                    b"POST /check HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 4\r\n\r\n\xff\xfe\xfd\xfc",
                    b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 999999999\r\n\r\nx"]:
        answer = raw(port, request)
        assert answer.startswith(b"HTTP/1."), request
        assert int(answer.split()[1]) in {400, 413}, (request, answer[:80])
    # The server still serves after all of it, and nothing printed a Python traceback.
    assert get(port, "/")[0] == 200
    assert "Traceback" not in capfd.readouterr().err


def test_the_plan_lists_the_waves_and_the_inventory_groups_hosts_by_region_and_pop(served, tmp_path: Path) -> None:
    web, port = served
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    private, public = release.generate_key(tmp_path / "keys")
    post(port, "/upgrade/trust", {"csrf": web.csrf, "key": public.read_text()})
    import re

    env = {n: f"ghcr.io/o/{n.lower()}@sha256:{'a' * 64}" for n in set(re.findall(r"\$\{(CDNF_[A-Z_]+_IMAGE)", (ROOT / "compose.prod.yml").read_text()))}
    doc = release.sign_file(release.build(ROOT, release="v2.0.1", env_images=env), private.read_bytes())
    body = post(port, "/upgrade/plan", {"csrf": web.csrf, "manifest": json.dumps(doc)})[1]
    assert "<h2>Waves</h2>" in body and "canary" in body and 'name="waves"' in body
    inventory = get(port, "/inventory")[1]
    assert "Regions and PoPs" in inventory and "pop-1" in inventory


def test_rollout_settings_are_saved_and_a_bad_value_is_refused(served) -> None:
    web, port = served
    add_node(web, port)
    fields = {"csrf": web.csrf, "mode": "waves", "parallel_total": "20", "pop_share_percent": "34", "soak_seconds": "60",
              "error_rate_percent": "1.5", "p95_latency_ms": "1500", "store_lag_seconds": "90"}
    status, _, response = post(port, "/rollout/settings", fields)
    assert status == 303 and response.getheader("Location").startswith("/rollout")
    rollout = get(port, "/rollout")[1]
    assert "Save rollout settings" in rollout and 'value="20"' in rollout
    # The settings live on their own page, not on Upgrade.
    upgrade = get(port, "/upgrade")[1]
    assert "Save rollout settings" not in upgrade and 'href="/rollout"' in upgrade
    status, body, _ = post(port, "/rollout/settings", {**fields, "parallel_total": "999"})
    assert status == 400 and "parallel_total" in body


def test_resuming_without_a_held_rollout_fails_the_job_with_a_reason(served) -> None:
    web, port = served
    add_node(web, port)
    status, _body, response = post(port, "/rollout/resume", {"csrf": web.csrf})
    assert status == 303
    assert "No rollout in waves is held" in wait_job(port, response.getheader("Location"))


def installed(web, *names: str) -> None:
    with web.vault.session() as work:
        for name in names:
            web._engine(work).mark_installed(name)


def test_a_node_page_shows_the_traffic_safe_add_plan_before_install_and_refuses_the_last_pop(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    page = get(port, "/nodes/pop-1")[1]
    assert "Change without interrupting traffic" in page and "Add this node" in page
    assert "endpoint withdrawn" in page and page.index("acknowledged every domain") < page.index("release its endpoint")
    installed(web, "pop-1")
    page = get(port, "/nodes/pop-1")[1]
    assert 'data-testid="lifecycle-refusal"' in page and "is the last PoP" in page
    assert "Remove this node" not in page
    assert "Change without interrupting traffic" not in get(port, "/nodes/control-1")[1], "the HA page changes a control node"


def test_removing_a_node_from_the_web_needs_the_typed_confirmation(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    add_node(web, port, "pop-1", "edge", "203.0.113.9")
    add_node(web, port, "pop-2", "edge", "203.0.113.10")
    installed(web, "pop-1", "pop-2")
    page = get(port, "/nodes/pop-2")[1]
    assert "Remove this node" in page and "REMOVE pop-2" in page and "Change the role to dns-edge" in page
    status, body, _ = post(port, "/nodes/pop-2/lifecycle/remove", {"csrf": web.csrf, "confirm": "REMOVE pop-1"})
    assert status == 400 and "Type exactly: REMOVE pop-2" in body
    assert "pop-2" in web.read(lambda e: e.state())["nodes"]


def test_a_dns_node_page_shows_the_nameserver_names_and_the_shared_addresses_it_serves(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    for index, address in enumerate(("203.0.113.21", "203.0.113.22", "203.0.113.23"), start=1):
        add_node(web, port, f"dns-{index}", "dns", address)
    page = get(port, "/nodes/dns-3")[1]
    assert "Nameserver addresses" in page and "Holds no platform nameserver name" in page
    assert 'data-testid="no-shared-addresses"' in page and "node nameservers --address" in page

    with web.vault.session() as work:
        with web._engine(work).store.transaction() as candidate:
            candidate["global"]["shared_addresses"] = {"198.51.100.53": ["dns-1", "dns-2", "dns-3"]}
    page = get(port, "/nodes/dns-3")[1]
    assert "198.51.100.53" in page and "dns-1, dns-2" in page and 'data-testid="no-shared-addresses"' not in page
    assert "never announces or withdraws a route" in page
    assert "Nameserver addresses" not in get(port, "/nodes/control-1")[1]


def add_placed(web, port, name, role, region, location, ip, **extra):
    status, _, _ = post(port, "/nodes/add", {"csrf": web.csrf, "name": name, "role": role, "region": region, "location": location, "public_ipv4": ip, "ssh_port": "22", "ssh_user": "root", **extra})
    assert status == 303


def test_the_topology_page_is_in_the_navigation_and_starts_empty(served) -> None:
    web, port = served
    status, body, _ = get(port, "/topology")
    assert status == 200 and 'href="/topology"' in body and "No nodes yet" in body


def test_the_topology_page_lists_findings_with_their_fix_and_the_next_node_without_touching_a_host(served) -> None:
    web, port = served
    add_placed(web, port, "control-1", "control", "eu", "fra", "203.0.113.5")
    add_placed(web, port, "dns-1", "dns", "eu", "fra", "203.0.113.6")
    Fake.ran = []
    status, body, _ = get(port, "/topology")
    assert status == 200 and Fake.ran == []
    assert 'data-rule="dns-node-count"' in body and "scripts/cdnfoundry-fleet add-node --node dns-" in body and "<h2>Next node</h2>" in body
    assert "<h2>How each role is installed</h2>" in body and "Its own commands" in body and 'data-rule="edge-pops"' in body
    assert "the customer pairs are not checked" in body and "have not been read in this session" in body


def test_the_topology_page_shows_an_empty_state_when_the_design_passes(served) -> None:
    web, port = served
    for name, role, region, location, ip in (("control-1", "control", "eu", "fra", "203.0.113.5"), ("dns-1", "dns-edge", "eu", "fra", "203.0.113.6"), ("dns-2", "dns-edge", "as", "sin", "203.0.113.7")):
        add_placed(web, port, name, role, region, location, ip)
    status, body, _ = get(port, "/topology")
    assert 'data-testid="topology-clear"' in body and 'data-rule="' not in body and "<h2>Next node</h2>" not in body


def test_reading_the_nameserver_pairs_adds_the_pair_rule(served, monkeypatch) -> None:
    from cdnfoundry_fleet.engine import FleetEngine

    web, port = served
    for name, role, region, location, ip in (("control-1", "control", "eu", "fra", "203.0.113.5"), ("dns-1", "dns-edge", "eu", "fra", "203.0.113.6"), ("dns-2", "dns-edge", "as", "sin", "203.0.113.7"), ("dns-3", "dns", "eu", "fra", "203.0.113.8")):
        add_placed(web, port, name, role, region, location, ip)
    pairs = {"ok": True, "configured": True, "nameservers": [{"hostname": "ns3.cdn.example.test", "use": "pair 1", "shared": False, "addresses": ["203.0.113.6"]},
                                                             {"hostname": "ns4.cdn.example.test", "use": "pair 1", "shared": False, "addresses": ["203.0.113.8"]}]}
    monkeypatch.setattr(FleetEngine, "nameserver_addresses", lambda self: pairs)
    status, _, response = post(port, "/topology/refresh", {"csrf": web.csrf})
    assert status == 303
    wait_job(port, response.getheader("Location"))
    body = get(port, "/topology")[1]
    assert 'data-rule="customer-pair-locations"' in body and "Nameserver pairs read from the control plane at" in body


def test_a_failed_read_of_the_nameserver_pairs_is_said_on_the_page(served, monkeypatch) -> None:
    from cdnfoundry_fleet.common import FleetError
    from cdnfoundry_fleet.engine import FleetEngine

    web, port = served
    add_placed(web, port, "control-1", "control", "eu", "fra", "203.0.113.5")

    def refuse(self):
        raise FleetError("the control plane did not answer")

    monkeypatch.setattr(FleetEngine, "nameserver_addresses", refuse)
    _, _, response = post(port, "/topology/refresh", {"csrf": web.csrf})
    wait_job(port, response.getheader("Location"))
    assert "the control plane did not answer" in get(port, "/topology")[1]


def test_the_menu_has_four_groups_and_a_theme_button(served) -> None:
    web, port = served
    page = get(port, "/")[1]
    labels = re.findall(r'<span class="nav-label">([^<]+)</span>', page)
    assert labels == ["Set up", "Nodes", "Operate", "Security"]
    assert 'data-theme-toggle data-choice="system" aria-label="Theme: System"' in page


def test_deploy_steps_are_one_list_and_only_finished_steps_collapse(served) -> None:
    web, port = served
    add_node(web, port, "control-1")
    page = get(port, "/deploy")[1]
    steps = re.findall(r'<details class="step" id="(\w+)" data-state="(\w+)"( open)?>', page)
    assert [s[0] for s in steps] == ["connect", "dns", "release"]
    assert all(state == "open" and opened for _id, state, opened in steps)
    assert web._steps([("a", "Done step", "<p>body</p>", True, "all good"), ("b", "Next step", "<p>b</p>", False, "")]).count(" open>") == 1
    done = web._steps([("a", "Done step", "<p>body</p>", True, "all good"), ("b", "Next step", "<p>b</p>", False, "")])
    assert 'data-state="done"><summary>' in done and "all good" in done and ">Next<" in done


def test_confirm_and_progress_pages_show_where_the_action_stands(served) -> None:
    web, port = served
    add_node(web, port)
    _, _, r = post(port, "/check", {"csrf": web.csrf})
    page = wait_job(port, r.getheader("Location"))
    assert '<ol class="phases"' in page and '<li aria-current=step data-state="now">Progress</li>' in page


def test_a_control_node_is_switched_to_octane_and_back_on_its_page(served) -> None:
    web, port = served
    add_node(web, port)
    page = get(port, "/nodes/control-1")[1]
    assert 'action="/nodes/control-1/application-server"' in page and "PHP-FPM (default)" in page
    for mode in ("octane", "fpm"):
        status, _, _ = post(port, "/nodes/control-1/application-server", {"csrf": web.csrf, "application_server": mode})
        assert status == 303 and web.read(lambda e: e.state())["nodes"]["control-1"]["application_server"] == mode
        assert f'<option value="{mode}" selected>' in get(port, "/nodes/control-1")[1]
    status, _, _ = post(port, "/nodes/control-1/application-server", {"csrf": web.csrf, "application_server": "swoole"})
    assert status == 400


def test_the_topology_page_shows_each_private_network_link_and_what_the_last_check_found(served) -> None:
    web, port = served
    add_placed(web, port, "control-1", "control", "eu", "fra", "203.0.113.5")
    add_placed(web, port, "dns-1", "dns", "eu", "fra", "203.0.113.6")
    assert 'data-testid="network-links"' not in get(port, "/topology")[1], "nothing changes while the network is off"

    from cdnfoundry_fleet.common import atomic_json
    from cdnfoundry_fleet.state import FleetState

    link = {"path": "tunnel", "addresses": {"control-1": "10.213.0.1", "dns-1": "10.213.0.2"}, "groups": [], "family": 4}
    with web.vault.session() as work:
        store = FleetState(work)
        with store.locked():
            state = store.load()
            state["features"]["network"] = {"enabled": True, "links": {"control-1|dns-1": link}, "nodes": {}}
            store._write(state)
    page = get(port, "/topology")[1]
    assert "<h2>Private network links</h2>" in page and "Not checked" in page and "Check the links" in page

    with web.vault.session() as work:
        atomic_json(work / "deploy" / "network-status.json", {"checked_at": "2026-01-01T00:00:00Z", "links": [
            {"nodes": ["control-1", "dns-1"], "path": "tunnel", "addresses": link["addresses"], "handshake": None, "problem": "dns-1: the tunnel interface is down"}]})
    page = get(port, "/topology")[1]
    assert "dns-1: the tunnel interface is down" in page and "10.213.0.2" in page and 'data-rule="private-link-down"' in page
