"""Replacing the authority behind edge identities while every host stays enrolled.

Edge agents, hubs and DNS agents prove who they are with a certificate of this authority. A replacement has three steps,
and `apply-config` deploys each one:

- `start`: a next authority is created and trusted beside the current one. Nothing is issued from it yet.
- `issue`: new identities come from the next authority. Every agent sees that and renews by itself.
- `finish`: only the next authority is left.

`back` undoes the last step. Each step asks the control plane first who has followed the one before it.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
from typing import Any

from .certs import PKI
from .common import FleetError, ValidationError, utc_now

FEATURE = "identity_authority"
CURRENT, NEXT = "edge-identity-ca", "edge-identity-next-ca"
ISSUERS = ("current", "next")
STATUS_COMMAND = "cdnf:edge-identity:status"


def section(state: dict[str, Any]) -> dict[str, Any] | None:
    """None while no replacement runs."""
    return state.get("features", {}).get(FEATURE)


def validate(features: dict[str, Any]) -> None:
    found = features.get(FEATURE)
    if found is not None and (not isinstance(found, dict) or set(found) - {"issuer", "started_at"} or found.get("issuer") not in ISSUERS):
        raise ValidationError("Invalid identity authority replacement")


def environment(state: dict[str, Any]) -> dict[str, str]:
    """What the control and application bundles get. Nothing is added while no replacement runs."""
    found = section(state)
    return {"EDGE_IDENTITY_NEXT_CA_PRIVATE_KEY": f"./pki/{NEXT}.key", "EDGE_IDENTITY_ISSUER": found["issuer"]} if found else {}


def read(engine: Any) -> dict[str, Any]:
    """The running control plane's own view: the authorities it trusts, and which host holds an identity from which."""
    from . import actions  # it imports the state, which imports this module

    state = engine.state()
    node = engine._control_node(state)
    result = engine.transport.run(engine.targets(state)[node], f"cd {actions.REMOTE_ROOT} && docker compose --env-file .env.prod exec -T core php artisan {shlex.quote(STATUS_COMMAND)}", timeout=120)
    try:
        answer = json.loads((result.stdout or "").strip().splitlines()[-1])
        answer["hosts"], answer["replacing"], answer["issuer"]  # noqa: B018  an older control plane prints something else
        return answer
    except (ValueError, IndexError, KeyError, TypeError) as exc:
        raise FleetError(f"{node} did not report the identity authorities; the control plane needs the release that can replace them") from exc


def _step(state: dict[str, Any]) -> str:
    found = section(state)
    return "none" if found is None else "start" if found["issuer"] == "current" else "issue"


def _deployed_step(answer: dict[str, Any]) -> str:
    return "none" if not answer["replacing"] else "start" if answer["issuer"] == "current" else "issue"


def status(engine: Any) -> dict[str, Any]:
    state, answer = engine.state(), read(engine)
    step, deployed = _step(state), _deployed_step(answer)
    waiting = {"start": answer["not_informed"], "issue": answer["on_current"]}.get(step, [])
    if step != deployed:
        following = "run `apply-config` to deploy the last step"
    elif step == "none":
        following = "nothing is being replaced; `identity-authority start` begins a replacement"
    elif waiting:
        following = f"wait for {len(waiting)} host(s): {', '.join(waiting[:10])}"
    else:
        following = f"run `identity-authority {'issue' if step == 'start' else 'finish'}`"
    return {"step": step, "deployed_step": deployed, "waiting_for": waiting, "next": following, **answer}


def change(engine: Any, action: str, leave_behind: bool = False) -> dict[str, Any]:
    """Record one step in the plan. Nothing reaches a host before `apply-config`."""
    state, answer = engine.state(), read(engine)
    step = _step(state)
    wanted = {"start": "none", "issue": "start", "finish": "issue"}.get(action, step)
    if step != wanted or (action == "back" and step == "none"):
        raise ValidationError(f"`{action}` is not possible now: " + {"none": "no replacement is running", "start": "a replacement is running and nothing is issued from the next authority yet",
                                                                  "issue": "identities already come from the next authority"}[step])
    if _deployed_step(answer) != step and action != "back":
        raise ValidationError("The last step is not deployed yet; run `apply-config` first")
    behind = {"issue": answer["not_informed"], "finish": answer["on_current"]}.get(action, [])
    if behind and not leave_behind:
        raise ValidationError(f"{len(behind)} host(s) have not followed yet: {', '.join(behind)}. Wait for them, or repeat with --leave-behind: "
                              "a host that is left behind has to be enrolled again")
    pki = engine.store.pki_dir
    if action == "start":
        # Two authorities with one name cannot be told apart when a certificate is checked, so the next one gets a name of its own.
        authorities = PKI(pki)
        authorities.ensure()
        authorities.create_ca(NEXT, f"CDNFoundry Edge Identity CA {secrets.token_hex(4)}")
        settings: dict[str, Any] | None = {"issuer": "current", "started_at": utc_now()}
    elif action == "issue":
        settings = {**section(state), "issuer": "next"}  # type: ignore[dict-item]
    elif action == "back" and step == "issue":
        settings = {**section(state), "issuer": "current"}  # type: ignore[dict-item]
    elif action == "back":
        if _deployed_step(answer) == "issue":
            raise ValidationError("The control plane still issues from the next authority; run `apply-config` first")
        if answer["on_next"]:
            raise ValidationError(f"{len(answer['on_next'])} host(s) still hold an identity from the next authority: {', '.join(answer['on_next'])}. They return by themselves; wait for them")
        for suffix in ("crt", "key"):
            (pki / f"{NEXT}.{suffix}").unlink(missing_ok=True)
        settings = None
    else:
        retired = pki / "retired"
        retired.mkdir(mode=0o700, exist_ok=True)
        stamp = utc_now().replace(":", "").replace("-", "")
        for suffix in ("crt", "key"):
            os.replace(pki / f"{CURRENT}.{suffix}", retired / f"{CURRENT}-{stamp}.{suffix}")
            os.replace(pki / f"{NEXT}.{suffix}", pki / f"{CURRENT}.{suffix}")
        settings = None
    engine.store.configure_feature(state, FEATURE, settings or {})
    return {"status": "planned", "action": action, "left_behind": behind, "next": "run `apply-config`"}
