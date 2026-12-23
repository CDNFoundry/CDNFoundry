"""Optional Octane mode of one control or application node: the panels and the API are served by Laravel Octane (Swoole)
instead of PHP-FPM. It is off unless the node says `application_server: octane`, and a node that never set it renders
exactly as before. `edge-control` keeps using the PHP-FPM of `core`, which keeps running.

`compose.octane.yml` is the same change for a manual installation.
"""
from __future__ import annotations

from typing import Any

from .common import RenderError, ValidationError
from .ha import enabled as ha_enabled

FIELD = "application_server"
FPM = "fpm"
OCTANE = "octane"
MODES = (FPM, OCTANE)
ROLES = ("control", "application")
PROFILE = "octane"
SERVICE = "octane"
WEB_COMMAND = ["nginx", "-c", "/etc/nginx/cdnf/octane.conf", "-g", "daemon off;"]


def enabled(node: dict[str, Any]) -> bool:
    return node.get(FIELD) == OCTANE


def validate(state: dict[str, Any]) -> None:
    for name, node in state.get("nodes", {}).items():
        mode = node.get(FIELD)
        if mode is None:
            continue
        if mode not in MODES:
            raise ValidationError(f"{name}: the application server is fpm or octane, not {mode!r}")
        if mode == OCTANE and node.get("role") not in ROLES:
            raise ValidationError(f"{name}: only a control or application node can run Octane")
        if mode == OCTANE and ha_enabled(state):
            raise ValidationError(f"{name}: Octane does not work with a two-node control plane yet. Set it to fpm with update-node --application-server fpm")


def apply_compose(node: dict[str, Any], services: dict[str, Any]) -> None:
    """Send the node's web server to Octane. `core` and `edge-control` are left as they are."""
    if not enabled(node):
        return
    web = services.get("web")
    if web is None or SERVICE not in services:
        raise RenderError(f"{node['name']}: this release has no Octane mode. Upgrade, or set update-node --application-server fpm")
    web["command"] = list(WEB_COMMAND)
    web["depends_on"] = {**web.get("depends_on", {}), SERVICE: {"condition": "service_healthy"}}


def start_script(node: dict[str, Any], profiles: str) -> str:
    """Start Octane and wait until it answers before anything else is recreated. Compose replaces a container before it
    waits for its dependencies, so without this a failed start would leave the web server stopped."""
    if not enabled(node):
        return ""
    return f"docker compose --env-file .env.prod {profiles} up -d --wait --wait-timeout 300 {SERVICE}\n"


def stop_script(node: dict[str, Any]) -> str:
    """Remove the Octane container of a node that went back to fpm, after the web server no longer uses it. Compose does
    not remove a service that left the file. A node that never chose a mode gets nothing."""
    if node.get(FIELD) != FPM or node.get("role") not in ROLES:
        return ""
    return ('\nfor octane in $(docker ps -aq --filter label=com.docker.compose.project=cdnfoundry --filter label=com.docker.compose.service=octane); do\n'
            '    docker stop --time 75 "$octane" >/dev/null\n'
            '    docker rm "$octane" >/dev/null\n'
            'done')
