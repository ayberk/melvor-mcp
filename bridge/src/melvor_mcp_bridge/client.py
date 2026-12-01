# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from melvor_mcp.analysis import check_combat_safety
from melvor_mcp.db import DB, _cfg_ids, _find_in_registries, _redact_path, _state_root
from melvor_mcp.save import backup_saves_now, parse_save

DEFAULT_BRIDGE_URL = "http://127.0.0.1:47329"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ACTION_TARGET_CATS = (
    "AstrologyConstellation",
    "AgilityCourse",
    "HuntingAnimal",
)


def bridge_url() -> str:
    raw = (os.environ.get("MELVOR_BRIDGE_URL") or DEFAULT_BRIDGE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"MELVOR_BRIDGE_URL must use http:// on a loopback host (127.0.0.1, localhost, or ::1); got {raw!r}"
        )
    return raw


def _read_bridge_token() -> str:
    env = os.environ.get("MELVOR_BRIDGE_TOKEN_FILE")
    path = Path(env).expanduser() if env else _state_root() / "melvor-mcp" / "bridge.token"
    if not path.is_file():
        raise RuntimeError(
            f"Bridge token file not found at {_redact_path(path)}. "
            "Start Melvor Idle 2 with the optional MelvorMcpBridge mod (or set MELVOR_BRIDGE_TOKEN_FILE)."
        )
    tok = path.read_text("utf-8").strip()
    if not tok:
        raise RuntimeError(f"Bridge token file at {_redact_path(path)} is empty.")
    return tok


def _bridge_request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    url = f"{bridge_url()}{path}"
    headers = {
        "Authorization": f"Bearer {_read_bridge_token()}",
        "Accept": "application/json",
    }
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif method == "POST":
        body = b""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            err_msg = json.loads(detail).get("error") or detail
        except (ValueError, AttributeError):
            err_msg = detail or exc.reason
        if exc.code == 401:
            raise RuntimeError(f"Bridge authentication failed (401): {err_msg}") from exc
        if exc.code == 409:
            raise RuntimeError(f"Bridge active character mismatch (409): {err_msg}") from exc
        raise RuntimeError(f"Bridge HTTP {exc.code} on {method} {path}: {err_msg}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Melvor Idle 2 bridge is not reachable at {bridge_url()} ({exc.reason}). "
            "Make sure Melvor Idle 2 is running with the optional MelvorMcpBridge mod enabled."
        ) from exc


def _canonical_skill(skill: str) -> str:
    raw = skill.strip().removeprefix("MelvorBase:")
    if not raw:
        raise ValueError("`skill` cannot be empty.")
    ql = raw.lower()
    known: dict[str, str] = {"combat": "Combat"}
    for ent_id in DB.entity_configs:
        short = ent_id.split(":", 1)[-1]
        known[short.lower()] = short
    for sk in DB.recipe_skill.values():
        known[sk.lower()] = sk
    for cat in DB.registries:
        if cat.endswith("Recipe"):
            prefix = cat.removesuffix("Recipe")
            if prefix:
                known.setdefault(prefix.lower(), prefix)
    if ql in known:
        return known[ql]
    raise ValueError(f"Unknown skill {skill!r}. Available skills: {sorted(known.values())}")


def resolve_action_target(skill: str, target: str) -> dict[str, Any]:
    DB.ensure_loaded(required=True)
    canonical = _canonical_skill(skill)
    q = target.strip()
    if not q:
        raise ValueError("`target` cannot be empty.")

    if canonical == "Combat":
        hit = _find_in_registries(q, ("Enemy", "CombatArea", "Dungeon"))
        if not hit:
            raise ValueError(f"Could not find Combat target (Enemy, CombatArea, or Dungeon) matching {target!r}.")
    else:
        candidate_cats = tuple(c for c in DB.registries if c.endswith("Recipe") or c in _ACTION_TARGET_CATS)
        cfg = DB.entity_configs.get(f"MelvorBase:{canonical}", {})
        cfg_ids = {fid for val in cfg.values() if isinstance(val, list) for fid in _cfg_ids(val)}

        def _belongs_to_skill(cat: str, fid: str) -> bool:
            r_skill = DB.recipe_skill.get(fid)
            return r_skill == canonical if r_skill else (fid in cfg_ids or cat.startswith(canonical))

        hit = _find_in_registries(q, candidate_cats, predicate=_belongs_to_skill)
        if not hit:
            if other := _find_in_registries(q, candidate_cats):
                ocat, ofid, _ = other
                raise ValueError(
                    f"Target {DB.label(ofid, ocat)!r} ({ofid}) belongs to {DB.recipe_skill.get(ofid) or ocat}, not {canonical}."
                )
            raise ValueError(f"Could not find {canonical} action target matching {target!r}.")

    cat, full_id, _ = hit
    return {
        "skill_id": f"MelvorBase:{canonical}",
        "skill": canonical,
        "target_category": cat,
        "target_id": full_id,
        "target_name": DB.label(full_id, cat),
    }


def validate_stop_condition(
    stop_type: str,
    stop_target: str = "",
    stop_value: float | None = None,
    *,
    default_skill: str = "",
) -> dict[str, Any] | None:
    st = stop_type.strip().lower()
    if st in ("", "manual", "indefinite"):
        return None
    if st == "out_of_materials":
        return {"type": "out_of_materials"}
    if field := {"duration_seconds": "seconds", "actions_count": "count"}.get(st):
        if stop_value is None or int(stop_value) <= 0:
            raise ValueError(f"`stop_value` must be a positive integer for `{st}`.")
        return {"type": st, field: int(stop_value)}
    if st == "skill_level":
        if stop_value is None or int(stop_value) < 2:
            raise ValueError("`stop_value` must be >= 2 for `skill_level`.")
        sk = _canonical_skill(stop_target or default_skill)
        return {
            "type": "skill_level",
            "skill_id": f"MelvorBase:{sk}",
            "skill": sk,
            "level": int(stop_value),
        }
    if st == "item_quantity":
        if stop_value is None or int(stop_value) < 1:
            raise ValueError("`stop_value` must be >= 1 for `item_quantity`.")
        hit = _find_in_registries(stop_target, ("Item",))
        if not hit:
            raise ValueError(f"Could not find Item matching `stop_target`={stop_target!r} for `item_quantity`.")
        _cat, iid, _ = hit
        return {
            "type": "item_quantity",
            "item_id": iid,
            "item_name": DB.label(iid, "Item"),
            "quantity": int(stop_value),
        }
    raise ValueError(
        f"Unsupported stop_type {stop_type!r}. Expected one of: "
        "'', 'manual', 'out_of_materials', 'duration_seconds', 'actions_count', 'skill_level', 'item_quantity'."
    )


def _preflight_action(
    resolved: dict[str, Any],
    *,
    save_id: str = "",
    allow_unsafe_combat: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    data = parse_save(save_id)
    header = data["header"]
    meta = {
        "character_uuid": header["uuid"],
        "pre_action_backup": backup_saves_now("pre_action"),
    }
    if resolved["skill"] == "Combat" and not allow_unsafe_combat:
        safety = check_combat_safety(resolved["target_id"], save_id=save_id)
        verdict = safety.get("afk_verdict", {})
        is_hardcore = "hardcore" in str(header.get("gamemode", "")).lower()
        reasons: list[str] = []
        if not verdict.get("safe_from_oneshot"):
            reasons.append("not safe from one-shot")
        if is_hardcore and not verdict.get("safe_if_prayers_or_potions_expire"):
            reasons.append("unsafe if Prayers/potions expire on Hardcore")
        if is_hardcore and verdict.get("has_unmodeled_status_or_passive_effects"):
            reasons.append("enemy has unmodeled status/passive effects on Hardcore")
        if reasons:
            return (
                {
                    "blocked": True,
                    "reason": (
                        f"Blocked unsafe Combat action against {resolved['target_name']} "
                        f"({'; '.join(reasons)}). Pass allow_unsafe_combat=True to override."
                    ),
                    "gamemode": DB.label(header["gamemode"]),
                    "action": resolved,
                    "combat_safety": safety,
                },
                meta,
            )
    return None, meta


def _send_action(
    path: str,
    resolved: dict[str, Any],
    *,
    save_id: str = "",
    allow_unsafe_combat: bool = False,
    extra_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blocked, meta = _preflight_action(resolved, save_id=save_id, allow_unsafe_combat=allow_unsafe_combat)
    if blocked is not None:
        return blocked
    payload = {"character_uuid": meta["character_uuid"], "action": resolved, **(extra_payload or {})}
    return {"pre_action_backup": meta["pre_action_backup"], **_bridge_request("POST", path, payload)}


def get_action_queue() -> dict[str, Any]:
    """Read-only view of the live MelvorMcpBridge status and queued actions."""
    health = _bridge_request("GET", "/health")
    queue = _bridge_request("GET", "/queue")
    return {"health": health, **queue}


def queue_action(
    skill: str,
    target: str,
    stop_type: str = "",
    stop_target: str = "",
    stop_value: float | None = None,
    position: str = "back",
    save_id: str = "",
    allow_unsafe_combat: bool = False,
) -> dict[str, Any]:
    """Append or prepend a validated Melvor Idle 2 action with an optional stop condition to the live bridge queue."""
    pos = position.strip().lower()
    if pos not in ("back", "front"):
        raise ValueError(f"`position` must be 'back' or 'front'; got {position!r}.")
    resolved = resolve_action_target(skill, target)
    stop_cond = validate_stop_condition(stop_type, stop_target, stop_value, default_skill=resolved["skill"])
    return _send_action(
        "/queue",
        resolved,
        save_id=save_id,
        allow_unsafe_combat=allow_unsafe_combat,
        extra_payload={"stop_condition": stop_cond, "position": pos},
    )


def remove_queued_action(entry_id: str) -> dict[str, Any]:
    """Remove a queued action from the live bridge queue by `entry_id`."""
    eid = entry_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", eid):
        raise ValueError(f"Invalid `entry_id`: {entry_id!r}")
    return _bridge_request("DELETE", f"/queue/{eid}")


def clear_action_queue() -> dict[str, Any]:
    """Clear all pending items in the live bridge action queue."""
    return _bridge_request("POST", "/queue/clear")


def start_action(
    skill: str,
    target: str,
    save_id: str = "",
    allow_unsafe_combat: bool = False,
) -> dict[str, Any]:
    """Immediately start a validated skill or combat action via the live bridge mod."""
    return _send_action(
        "/action/start",
        resolve_action_target(skill, target),
        save_id=save_id,
        allow_unsafe_combat=allow_unsafe_combat,
    )


def stop_action() -> dict[str, Any]:
    """Stop the currently running action via the live bridge mod."""
    return _bridge_request("POST", "/action/stop")
