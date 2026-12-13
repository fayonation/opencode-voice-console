"""Read-only local worker discovery. Never start, stop or switch an engine."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

PROVIDER = "bifrost-local"
UNASSIGNED = "loki-unassigned"


class WorkerUnavailable(ValueError):
    """A preflight rejection: no worker prompt was attempted."""


@dataclass(frozen=True)
class WorkerSlot:
    state: str
    model: str = ""
    reason: str = ""
    gateway_id: str = ""

    def public(self) -> dict:
        return {"state": self.state, "model": self.model, "reason": self.reason}


def choose(capacity: dict, models: list, registry: dict, preferred: str = "") -> WorkerSlot:
    gate = capacity.get("gate") or {}
    if (capacity.get("ok") is not True or capacity.get("stale") is not False
            or not capacity.get("gateway_reachable") or capacity.get("error")):
        return WorkerSlot("unavailable", reason="Local capacity could not be verified.")
    if gate.get("paused") is not False or gate.get("blockers"):
        return WorkerSlot("blocked", reason="Local inference is paused or reserved.")
    residents = [r for r in capacity.get("residents", [])
                 if r.get("state") == "active" and r.get("health") is True and r.get("served")]
    if not residents:
        return WorkerSlot("unavailable", reason="No healthy local model is loaded.")
    candidates = {}
    for resident in residents:
        entry = registry.get(resident["id"], {})
        validation = entry.get("validation") or {}
        if not entry.get("enabled") or not (validation.get("status") == "pass" or entry.get("qualified") is True):
            continue
        if "tool_calls" in validation and not str(validation["tool_calls"]).lower().startswith(("pass", "true")):
            continue
        for model in models:
            if model.get("providerID") != PROVIDER or model.get("disabled") or not model.get("id"):
                continue
            caps = model.get("capabilities") or {}
            if (caps.get("tools") is not True or "text" not in caps.get("input", [])
                    or "text" not in caps.get("output", [])):
                continue
            url = (model.get("settings") or {}).get("baseURL", "").rstrip("/")
            if url not in ("http://127.0.0.1:18081/v1", "http://localhost:18081/v1"):
                continue
            provider, _, served = model.get("modelID", "").partition("/")
            if provider not in ("local-llama", f"local-llama-{resident.get('port')}"):
                continue
            if served and served in resident["served"].split(","):
                candidates[model["id"]] = model["modelID"]
    if not candidates:
        return WorkerSlot("unavailable", reason="No loaded local model supports this worker route.")
    model = preferred if preferred in candidates else next(iter(candidates))
    if gate.get("slots_available", 0) < 1 or gate.get("queued", 0):
        return WorkerSlot("busy", model, "Local inference is busy. Try again when it is free.", candidates[model])
    return WorkerSlot("ready", model, gateway_id=candidates[model])


def discover(client, preferred: str = "") -> WorkerSlot:
    try:
        raw = subprocess.check_output(["local-admit-client", "capacity"], timeout=2,
                                      stderr=subprocess.DEVNULL)
        capacity = json.loads(raw)
        # The OpenCode model list includes credentials. Keep it transient and
        # return only the selected ID, never a provider config or HTTP body.
        if not capacity.get("residents"):
            return choose(capacity, [], {})
        registry = json.loads((Path.home() / ".config/local-models/models.json").read_text())
        models = client._json("GET", "/api/model", timeout=2)["data"]
        return choose(capacity, models, {m["id"]: m for m in registry["models"]}, preferred)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return WorkerSlot("unavailable", reason="Local worker discovery is unavailable.")
