"""Shared by the runtime qualification scripts: run them with every cell reading its hostnames from the runtime store.

CDNF_RUNTIME_STORE=1 turns the store on. The cells then read the small pointer file and the memory-mapped store that the
edge agent's own code (edge-agent --store-build) wrote, so the same assertions qualify both modes. CDNF_AGENT_IMAGE and
CDNF_RUNTIME_IMAGE name the images to use.
"""

import json
import os
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
STORE_MODE = os.environ.get("CDNF_RUNTIME_STORE") == "1"
AGENT_IMAGE = os.environ.get("CDNF_AGENT_IMAGE", "cdnfoundry/edge-agent:test")
RUNTIME_IMAGE = os.environ.get("CDNF_RUNTIME_IMAGE", "cdnfoundry/edge-runtime:test")


def _run(*args: str) -> None:
    result = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args)}\n{result.stdout}\n{result.stderr}")


def prepare(directory: pathlib.Path) -> None:
    """Makes the shared directory and the store directory writable by the images' unprivileged user."""
    if STORE_MODE:
        os.chmod(directory, 0o777)
        (directory / "store").mkdir(mode=0o777, exist_ok=True)
        os.chmod(directory / "store", 0o777)


def store_mount(directory) -> list[str]:
    return ["-v", f"{pathlib.Path(directory) / 'store'}:/var/lib/cdnfoundry/store"] if STORE_MODE else []


def publish_runtime(directory: pathlib.Path, name: str, document: str) -> None:
    """Writes a cell's runtime file; with the store on, builds the cell's store and writes the pointer file instead."""
    target = directory / f"{name}.json"
    try:
        parsed = json.loads(document)
        valid = isinstance(parsed, dict) and isinstance(parsed.get("hosts"), dict)
    except ValueError:
        valid = False
    if not STORE_MODE or not valid:
        target.write_text(document)  # an invalid file stays invalid in both modes; the store is not touched
        target.chmod(0o644)
        # A cell polls the stamp of a file; with no stamp it reads the file again on every tick, as the JSON path does.
        (directory / f"{name}.stamp").unlink(missing_ok=True)
        return
    full = directory / f"{name}.full"
    full.write_text(document)
    full.chmod(0o644)
    _run("docker", "run", "--rm", "--user", "10101:10101", "--entrypoint", "/usr/local/bin/edge-agent",
         "-v", f"{directory}:/work", "-v", f"{directory / 'store'}:/store", AGENT_IMAGE,
         "--store-build", f"/work/{name}.full", "/store", name, f"/work/{name}.json")
    target.chmod(0o644)
