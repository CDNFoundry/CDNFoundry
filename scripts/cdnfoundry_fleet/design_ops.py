"""The design of a fleet, wired to the engine: what the CLI and the Fleet web page both call.

Choosing, placing, and skipping change only the design (and, when a server is placed, the plan, through the same checked
`add_node` as `add-node`). Nothing here installs, moves, stops, or removes a node.
"""
from __future__ import annotations

from typing import Any, Callable

from . import design, design_templates, inventory as host_inventory
from .common import FleetError, ValidationError, validate_ip, validate_node_name
from .design_store import DesignStore
from .ssh import SshError, Target


class DesignOps:
    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.files = DesignStore(engine.work)

    def load(self) -> dict[str, Any] | None:
        return self.files.load()

    def _required(self) -> dict[str, Any]:
        found = self.files.load()
        if found is None:
            raise ValidationError("No design is chosen. Compare designs with `topology suggest`, then `topology choose --design NAME`")
        return found

    def _places(self, saved: dict[str, Any]) -> list[dict[str, Any]]:
        state = self.engine.state()
        journal = self.engine.node_lifecycle_ops().last_change()
        return design.states(design.fill(saved["places"], state), self.engine.installed(), journal)

    def suggest(self, answers: dict[str, Any]) -> dict[str, Any]:
        return design.suggest(answers, self.engine.state())

    def status(self) -> dict[str, Any] | None:
        """The places with their states, the stages, what the platform can do now, and the nodes outside the design."""
        saved = self.files.load()
        if saved is None:
            return None
        state = self.engine.state()
        places = self._places(saved)
        template = design_templates.template(saved["template"])
        stages = template.get("stages", design_templates.load()["stages"])
        control = any(n["role"] == "control" and name in self.engine.installed() for name, n in state["nodes"].items())
        for place in places:
            place["commands"] = design.install_commands(place, place["node"], control_installed=control) if place["state"] == "assigned" else []
        return {"template": saved["template"], "title": saved["title"], "answers": saved["answers"], "notes": saved["notes"], "revision": saved["revision"],
                "places": places, "current_stage": design.current_stage(places), "stages": design.progress(places, stages),
                "outside": design.outside(places, state), "review": design.review_design(saved, places, state)["findings"],
                "proposed_counts": design_templates.load()["status"] == "proposed"}

    def preview(self, template: str, answers: dict[str, Any]) -> dict[str, Any]:
        """What choosing this design would change, without saving it."""
        state = self.engine.state()
        built = design.build(template, answers, state)
        saved = self.files.load()
        built["places"] = design.carry_over(saved["places"], built["places"], state) if saved else design.fill(built["places"], state)
        built["changes"] = design.changes(saved["places"], built["places"]) if saved else None
        built["replaces"] = saved["title"] if saved else None
        return built

    def choose(self, template: str, answers: dict[str, Any]) -> dict[str, Any]:
        built = self.preview(template, answers)
        saved = self.files.save(built)
        return {"design": saved["title"], "template": saved["template"], "revision": saved["revision"], "places": len(saved["places"]),
                "imported": sorted(p["node"] for p in saved["places"] if p["node"]), "changes": built["changes"], "notes": saved["notes"]}

    def remove(self) -> bool:
        return self.files.remove()

    def _place(self, saved: dict[str, Any], place_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        places = self._places(saved)
        found = next((p for p in places if p["id"] == place_id), None)
        if found is None:
            raise ValidationError(f"The design has no place {place_id}; `topology status` lists them")
        return places, found

    def _save_places(self, saved: dict[str, Any], places: list[dict[str, Any]]) -> None:
        saved["places"] = [{k: v for k, v in p.items() if k not in {"state", "commands"}} for p in places]
        self.files.save(saved)

    def skip(self, place_id: str, skipped: bool = True) -> dict[str, Any]:
        saved = self._required()
        places, place = self._place(saved, place_id)
        if place["node"]:
            raise ValidationError(f"{place_id} is filled by {place['node']}; only a free place can be skipped. Fleet does not remove a node")
        place["skipped"] = skipped
        self._save_places(saved, places)
        return {"place": place_id, "skipped": skipped}

    def read_server(self, address: str, user: str = "root", port: int = 22) -> dict[str, Any]:
        """The hardware of a server that is not in the plan yet, over the same SSH login and pinned host key as any host."""
        validate_ip(address, required=True)
        target = Target("candidate", address, port, user)
        self.engine.public_key()
        self.engine.transport.pin_host_key(target)
        found = host_inventory.collect(self.engine.transport, target)
        if not found:
            raise SshError("The host answered, but not with an inventory")
        return found

    def propose(self, server: dict[str, Any], *, read: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
        """The best free place for one server. `server` may hold `node` (in the plan) or `address` to read its hardware."""
        saved = self._required()
        state = self.engine.state()
        places = self._places(saved)
        facts = {k: server.get(k) for k in ("name", "location", "region", "provider", "cpu_cores", "memory_gb")}
        note = ""
        found: dict[str, Any] = {}
        name = server.get("node")
        if name:
            node = state["nodes"].get(name)
            if node is None:
                raise ValidationError(f"{name} is not in the plan")
            facts.update(name=name, location=facts["location"] or node["location"], region=facts["region"] or node["region"], provider=facts["provider"] or node.get("provider"))
            found = self.engine.inventory().get(name, {})
        elif server.get("address") and not (facts["cpu_cores"] and facts["memory_gb"]):
            try:
                found = (read or self.read_server)(server["address"], server.get("ssh_user") or "root", int(server.get("ssh_port") or 22))
            except (FleetError, OSError) as exc:
                note = f"Fleet could not read the hardware: {str(exc)[:200]}"
        if found:
            facts["cpu_cores"] = facts["cpu_cores"] or found.get("cpu_cores")
            facts["memory_gb"] = facts["memory_gb"] or (round(found["mem_total_mb"] / 1024) if found.get("mem_total_mb") else None)
        result = design.propose(saved, places, state, facts)
        return {**result, "server": facts, "note": note}

    def assign(self, place_id: str, name: str, server: dict[str, Any]) -> dict[str, Any]:
        """Put a server in a free place. A new server joins the plan through `add_node`; it is installed by its own command."""
        saved = self._required()
        places, place = self._place(saved, place_id)
        if place["node"]:
            raise ValidationError(f"{place_id} is already filled by {place['node']}")
        if place["skipped"]:
            raise ValidationError(f"{place_id} is skipped; take it back with `topology skip --place {place_id} --undo`")
        validate_node_name(name)
        state = self.engine.state()
        control_installed = any(n["role"] == "control" and key in self.engine.installed() for key, n in state["nodes"].items())
        existing = state["nodes"].get(name)
        if existing is None:
            if place["purpose"] == "standby" and place["role"] == "control":
                command = design.install_commands(place, name, control_installed=control_installed)[0]
                raise ValidationError(f"A control standby is added and installed in one step: {command}. The place is filled when it runs")
            if not server.get("public_ipv4"):
                raise ValidationError("A new server needs its public IPv4 address")
            location = server.get("location") or place["location"]
            if not location:
                raise ValidationError("Name the location of this server; the place has none")
        elif existing["role"] != place["role"]:
            raise ValidationError(f"{name} has the role {existing['role']}; this place needs {place['role']}")
        facts = {"name": name, "location": server.get("location") or place["location"], "region": server.get("region") or place["region"],
                 "provider": server.get("provider"), "cpu_cores": server.get("cpu_cores"), "memory_gb": server.get("memory_gb")}
        warnings = design.warnings_for(saved, places, state, place_id, facts) if existing is None else []
        if existing is None:
            node = {"name": name, "role": place["role"], "region": design.slug(facts["region"]), "location": design.slug(facts["location"]),
                    "public_ipv4": server["public_ipv4"]}
            node.update({k: server[k] for k in ("public_ipv6", "provider", "private_address", "pop") if server.get(k)})
            if place["role"] == "database":
                node["database_member"] = place["purpose"]
            if place["role"] == "hub":
                node["draining"] = True  # `node add` activates it once it holds the change log
            state = self.engine.store.add_node(state, node)
            if server.get("ssh_user"):
                self.engine.set_node_ssh(name, server["public_ipv4"], int(server.get("ssh_port") or 22), server["ssh_user"])
        place["node"] = name
        self._save_places(saved, places)
        return {"place": place_id, "node": name, "warnings": warnings, "install": design.install_commands(place, name, control_installed=control_installed)}
