#!/usr/bin/env python3
"""Upgrade a manual Compose installation from an older release to this working tree, and roll it back, on disposable hosts.

The older release is installed by running every command block of its own small installation page, with its own images, by the
machinery of `manual_compose_install.py`. Then the commands of docs/deployment/manual/maintain.md, sections Upgrade and Roll
back, run as this working tree has them. While the control host changes, DNS and the edge are asked every second and must answer.
`manual_compose_features.py` checks the optional features at each step: with a new control host and an old edge, after the edge, and
after the roll back.

    python3 tests/e2e/manual_compose_upgrade.py [v2.11.0]

Images: CDNF_MANUAL_IMAGES names the new ones, as in `manual_compose_install.py`, and CDNF_MANUAL_OLD_IMAGES the older ones,
for example `cdnfoundry/manual211-{}:test`. Set CDNF_MANUAL_KEEP=1 to keep the containers after the run.
"""

import os
import pathlib
import re
import sys
import tempfile
import threading
import time

import manual_compose_features
import manual_compose_install as install
from manual_compose_backup import MAINTAIN, fenced, query, section

OLD = sys.argv[1] if len(sys.argv) > 1 else "v2.11.0"
OLD_IMAGES = os.environ.get("CDNF_MANUAL_OLD_IMAGES", "cdnfoundry/manual211-{}:test")
PULL = {"control": "dc --profile control --profile tools pull", "edge": "dc --profile edge pull"}


class Probe(threading.Thread):
    """Asks the DNS host for the platform zone and the edge for any page, once a second, and counts what got no answer."""

    def __init__(self, zone: str) -> None:
        super().__init__(daemon=True)
        self.zone, self.asked, self.failed, self.stopped = zone, 0, [], False

    def run(self) -> None:
        dns, edge = install.ADDRESSES["dns"], install.ADDRESSES["edge"]
        while not self.stopped:
            answers = install.run("docker", "exec", f"{install.PREFIX}-control", "sh", "-c",
                                  f"dig +short +time=2 +tries=1 @{dns} {self.zone} SOA | grep -q . || echo no-dns; "
                                  f"curl -s -m 3 -o /dev/null http://{edge}/ || echo no-edge", check=False).stdout.split()
            self.asked += 1
            self.failed += answers
            time.sleep(1)

    def finish(self) -> str:
        self.stopped = True
        self.join()
        assert self.asked > 5 and not self.failed, f"{len(self.failed)} of {self.asked} requests got no answer: {set(self.failed)}"
        return f"{self.asked} requests to DNS and to the edge, all answered"


def edge_report(shells: dict[str, install.Shell]) -> None:
    """The status block of the installation page: registered, heartbeat, eight ready cells, published."""
    block = next(body for hosts, _, body in install.blocks() if "cdnf:edges:lifecycle status" in body)
    expected = dict(install.EXPECTED)["cdnf:edges:lifecycle status"][0]
    deadline = time.monotonic() + 240
    while expected not in (output := shells["control"].run_script(block)):
        assert time.monotonic() < deadline, output[-3000:]
        time.sleep(10)


def running(shells: dict[str, install.Shell], images: dict[str, str]) -> None:
    """Every product container runs an image of the release that is meant to be there."""
    wanted = {image.rsplit("@", 1)[1] for image in images.values()}
    for host, shell in shells.items():
        output = shell.run_script("docker inspect -f 'RUNS:{{.Config.Image}}' $(docker ps -q)")
        used = {line.rsplit("@", 1)[1].strip() for line in output.splitlines() if "RUNS:" in line and install.PREFIX in line}
        assert used and used <= wanted, (host, used - wanted)


def main() -> int:
    current_page = install.PAGE
    with tempfile.TemporaryDirectory() as directory:
        old_page = pathlib.Path(directory) / "small-installation.md"
        old_page.write_text(install.run("git", "-C", str(install.ROOT), "show", f"{OLD}:docs/deployment/manual/small-installation.md").stdout)
        install.PAGE = old_page
        page = install.blocks()
        install.PAGE = current_page
    manifest = next(body for _, _, body in install.blocks() if "images.env" in body and "release-manifest.json" in body)
    upgrade, back = section(MAINTAIN, "upgrade"), section(MAINTAIN, "roll-back")
    environment, control_steps, edge_steps = fenced(upgrade, "bash")
    dns_up = re.search(r"DNS hosts, one at a time: `([^`]+)`", upgrade).group(1)
    drain, edge_up, status, _ = [line.split("  #")[0].strip() for line in edge_steps.strip().splitlines()]
    try:
        install.run("docker", "network", "create", "--subnet", f"{install.SUBNET}.0/24", install.PREFIX)
        old = install.publish_images(OLD_IMAGES)
        install.start_hosts(old, OLD)
        shells = {host: install.Shell(host) for host in install.ADDRESSES}
        install.install_page(shells, page)
        running(shells, old)
        print(f"{OLD} installed", flush=True)
        control = shells["control"]
        features = manual_compose_features.Features(shells)
        features.started()
        counted = "select (select count(*) from users), (select platform_domain from platform_dns_settings limit 1), (select count(*) from edges)"
        before = query(control, counted)

        new = install.publish_images()
        install.check_out(new)
        for host, shell in shells.items():
            shell.run_script(f"{manifest}\n{environment}\ndc config --quiet")
            shell.run_script(PULL.get(host) or re.search(r"for example `([^`]+)`", upgrade).group(1))
        print("new tree, images and environment on every host", flush=True)

        probe = Probe(before.split("|")[1])
        probe.start()
        control.run_script(control_steps)
        print("control host upgraded; meanwhile " + probe.finish(), flush=True)
        features.mixed()
        shells["dns"].run_script(dns_up)
        refused = control.run_script(f"{drain} 2>&1 || echo DRAIN_REFUSED")
        assert "DRAIN_REFUSED" in refused, "the only edge was drained"
        shells["edge"].run_script(edge_up)
        control.run_script(status)
        edge_report(shells)
        running(shells, new)
        control.run_script("curl --fail --silent --show-error http://127.0.0.1:8080/api/ready")
        assert before and query(control, counted) == before
        features.upgraded()
        probe = Probe(before.split("|")[1])
        probe.start()
        time.sleep(15)
        print("upgrade passed: the data is there, every container runs the new release, the edge reports 8 ready cells; " + probe.finish(), flush=True)

        features.before_roll_back()
        # Roll back in the reverse order: the old tree and the environment file the upgrade kept.
        command = re.search(r"`(cp -p [^`]*before-upgrade[^`]*)`", back).group(1)
        install.check_out(old, OLD)
        # The guide asks for every profile that was turned on; the origin check worker was, meanwhile.
        for host, up in (("edge", edge_up.replace("--profile edge", "--profile edge --profile origin-probe")), ("dns", dns_up), ("control", control_steps.strip().splitlines()[-1])):
            shells[host].run_script(f"{command}\ndc config --quiet\n{up}")
        edge_report(shells)
        running(shells, old)
        control.run_script("curl --fail --silent --show-error http://127.0.0.1:8080/api/ready")
        assert query(control, counted) == before
        features.rolled_back()
        print(f"roll back to {OLD} passed: it runs on the upgraded database, and the edge reports 8 ready cells")
        print("manual_compose_upgrade=passed")
        return 0
    finally:
        if os.environ.get("CDNF_MANUAL_KEEP"):
            print(f"kept: containers and network {install.PREFIX}")
        else:
            manual_compose_features.Features.cleanup()
            install.cleanup()


if __name__ == "__main__":
    sys.exit(main())
