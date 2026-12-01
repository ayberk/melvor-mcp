# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from melvor_mcp.analysis import (
    analyze_bank_cleanup,
    check_combat_safety,
    plan_crafting,
    search_game_data,
)
from melvor_mcp.db import DB, _cfg_ids, _redact_path
from melvor_mcp.save import (
    _list_save_headers,
    backup_saves_now,
    find_save_files,
    list_save_backups,
    parse_save,
)

READ_ONLY_TOOL = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
WRITE_TOOL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)


def get_character_summary(save_id: str = "") -> dict[str, Any]:
    """Read-only overview of the active Melvor Idle 2 character: current action, currencies, all skill levels/XP, combat summary, quest/shop counts, and all local save slots (`save_id` matches slot filename, character name, or gamemode). Refreshes from disk (~10s autosave cadence)."""
    data = parse_save(save_id)
    non_ph_stacks = sum(
        1 for t in data["bank_tabs"] for it in t["items"] if it["quantity"] > 0 or not it["placeholder"]
    )
    bank_gp = sum(it["stack_gp"] for t in data["bank_tabs"] for it in t["items"])
    q_counts = dict(Counter(q["state"] for q in data["quests"]))
    avail_saves = [
        {
            "slot": p.stem,
            "character_name": h["character_name"],
            "gamemode": DB.label(h["gamemode"]),
            "total_level": h["total_level"],
            "timestamp": h["timestamp"],
        }
        for p, h in _list_save_headers(find_save_files())
    ]
    out: dict[str, Any] = {
        "save_file": data["save_file"],
        "save_age_seconds": data["save_age_seconds"],
        "auto_backup_created": data["auto_backup_created"],
        "available_saves": avail_saves,
        "character": data["header"],
        "currencies": data["currencies"],
        "skills": {
            k: {
                "level": v["level"],
                "xp": v["xp"],
                "xp_to_next_level": v["xp_to_next_level"],
                "progress_percent": v["progress_percent"],
            }
            for k, v in data["skills"].items()
        },
        "bank_summary": {
            "tabs": len(data["bank_tabs"]),
            "occupied_stacks": non_ph_stacks,
            "total_sell_value_gp": bank_gp,
        },
        "combat_summary": {
            "current_hp": data["combat"].get("current_hp"),
            "selected_food": data["combat"].get("selected_food"),
            "equipped": data["combat"].get("equipped", []),
            "slayer_tasks": data["slayer_tasks"],
        },
        "quest_counts": q_counts,
        "shop_upgrades_bought": len(data["shop_upgrades"]),
        "passive_summary": {
            "farming_plots": data["farming"].get("counts", {}),
            "ranching_enclosures_active": sum(
                1 for lnd in data["ranching"].get("lands", []) if lnd.get("enclosure")
            ),
            "ranching_enclosures_needing_attention": sum(
                1 for lnd in data["ranching"].get("lands", []) if (lnd.get("enclosure") or {}).get("requires_attention")
            ),
        },
    }
    if data["decode_warnings"]:
        out["decode_warnings"] = data["decode_warnings"]
    return out


def get_bank(
    query: str = "",
    tab_index: int | None = None,
    include_placeholders: bool = False,
    limit: int = 200,
    save_id: str = "",
) -> dict[str, Any]:
    """Read-only bank inventory lookup. Filter by substring `query` (item name or ID) or `tab_index`, up to `limit` items."""
    data = parse_save(save_id)
    q = query.strip().lower()
    cap = max(1, min(limit, 1000))
    items: list[dict[str, Any]] = []
    for tab in data["bank_tabs"]:
        if tab_index is not None and tab["tab_index"] != tab_index:
            continue
        for it in tab["items"]:
            if not include_placeholders and it["quantity"] == 0 and it["placeholder"]:
                continue
            if q and q not in it["name"].lower() and q not in it["item_id"].lower():
                continue
            items.append({"tab": tab["tab_index"], "tab_label": tab["label"], **it})
    return {
        "match_count": len(items),
        "total_match_gp": sum(i["stack_gp"] for i in items),
        "truncated": len(items) > cap,
        "items": items[:cap],
    }


def get_skill_details(skill: str, save_id: str = "") -> dict[str, Any]:
    """Read-only details for a skill (e.g. 'Mining', 'Runecrafting', 'Crafting'): XP, level, toolbelt, pets, and recipes belonging to that skill."""
    data = parse_save(save_id)
    target = skill.strip().removeprefix("MelvorBase:").lower()
    matched = next((v for k, v in data["skills"].items() if k.lower() == target), None)
    if not matched:
        return {"error": f"Unknown skill {skill!r}", "available_skills": sorted(data["skills"].keys())}
    cfg = DB.entity_configs.get(matched["entity_id"], {})
    skill_name = matched["entity_id"].split(":", 1)[-1]
    recipe_cats = [c for c in DB.registries if c.endswith("Recipe")]
    rids = dict.fromkeys(
        [
            *_cfg_ids(cfg.get("Recipes")),
            *(r for r, s in DB.recipe_skill.items() if s == skill_name),
        ]
    )
    recipes: list[dict[str, Any]] = []
    for rid in rids:
        for rcat in recipe_cats:
            if robj := DB.registries[rcat].get(rid):
                recipes.append(
                    {
                        "id": rid,
                        "name": DB.label(rid, rcat),
                        "category": rcat,
                        "requirements": robj.get("Requirements"),
                        "ingredients": robj.get("Ingredients"),
                        "products": robj.get("Products") or robj.get("Product"),
                    }
                )
                break
    cfg_summary = {
        k: (len(v) if isinstance(v, list) else v)
        for k, v in cfg.items()
        if not isinstance(v, dict)
    }
    return {"skill": matched, "entity_config_summary": cfg_summary, "recipes": recipes}


def get_equipment_and_combat(save_id: str = "") -> dict[str, Any]:
    """Read-only combat state: HP, equipped gear, all equipment slots (with unlock requirements), alternate loadouts, combat toolbelt, selected food, and active Slayer tasks."""
    data = parse_save(save_id)
    slots = [
        {
            "id": sid,
            "name": DB.label(sid, "EquipmentSlot"),
            "fits_type": sobj.get("FitsType"),
            "unlock_requirements": sobj.get("UnlockRequirements") or [],
        }
        for sid, sobj in DB.registries.get("EquipmentSlot", {}).items()
    ]
    return {"combat": data["combat"], "equipment_slots": slots, "slayer_tasks": data["slayer_tasks"]}


def get_quests_and_shop(
    only_active_quests: bool = False,
    include_all_steps: bool = False,
    save_id: str = "",
) -> dict[str, Any]:
    """Read-only quest progress (including active step tasks, goal counters, and required item/currency costs) and purchased shop upgrades."""
    data = parse_save(save_id)
    qs = data["quests"]
    if only_active_quests:
        qs = [q for q in qs if q["state"] in ("InProgress", "Completed")]
    if not include_all_steps:
        qs = [{k: v for k, v in q.items() if k != "steps"} for q in qs]
    return {"quests": qs, "shop_upgrades": data["shop_upgrades"]}


def get_mastery_progress(skill: str = "", limit: int = 20, save_id: str = "") -> dict[str, Any]:
    """Read-only Mastery Guild ranks, points, and tasks closest to completion across all skills (or filtered to a single `skill`)."""
    data = parse_save(save_id)
    mg = data["mastery_guild"]
    target = skill.strip().removeprefix("MelvorBase:").lower()
    if target:
        matched_key = next((k for k in mg if k.lower() == target), None)
        if not matched_key:
            return {"error": f"No Mastery Guild data for {skill!r}", "available_skills": sorted(mg.keys())}
        selected = {matched_key: mg[matched_key]}
    else:
        selected = mg
    cap = max(1, min(limit, 100))
    summaries = {k: {sk: sv for sk, sv in v.items() if sk != "tasks"} for k, v in selected.items()}
    incomplete = [
        t
        for v in selected.values()
        for t in v["tasks"]
        if not t["complete"] and t["tracked"]
    ]
    incomplete.sort(key=lambda t: (t["percent"], t["points"]), reverse=True)
    return {
        "skills": summaries,
        "closest_tasks": incomplete[:cap],
    }


def get_farming_and_ranching(include_locked: bool = False, save_id: str = "") -> dict[str, Any]:
    """Read-only passive Farming plots (planted crops, growth/regrow timers, ready harvests, watering/compost/automation) and Ranching enclosures (animals, hunger, maintenance, sickness, pets, timers)."""
    data = parse_save(save_id)
    farming = dict(data["farming"])
    if not include_locked and "plots" in farming:
        farming["plots"] = [p for p in farming["plots"] if p["state"] != "Locked"]
    ranching = dict(data["ranching"])
    if not include_locked and "lands" in ranching:
        ranching["lands"] = [lnd for lnd in ranching["lands"] if lnd["purchased"] or lnd["enclosure"]]
    return {"farming": farming, "ranching": ranching}


def get_active_bonuses(save_id: str = "") -> dict[str, Any]:
    """Read-only summary of all non-gear and synergy bonuses currently active on the character: Combat Prayers, Magic Spells/Imbuements, Combat & Skill Toolbelts (potions/consumables), unlocked Astrology Constellation nodes, Agility Techniques/Course, and bonus-providing Farming plots."""
    data = parse_save(save_id)
    skill_toolbelts = {
        sk: info["toolbelt"]
        for sk, info in data["skills"].items()
        if info.get("toolbelt")
    }
    astro_unlocked = [
        c
        for c in data["astrology"].get("constellations", [])
        if c["unlocked_nodes"] or c["knowledge"] > 0
    ]
    farming_bonuses = [
        p for p in data["farming"].get("plots", []) if p["state"] == "ProvidingBonus"
    ]
    return {
        "combat_prayers": data["combat"].get("prayers", []),
        "combat_magic": data["combat"].get("magic", {}),
        "combat_toolbelt": data["combat"].get("toolbelt", []),
        "skill_toolbelts": skill_toolbelts,
        "astrology": {
            "studying": data["astrology"].get("studying"),
            "constellations_with_progress": astro_unlocked,
        },
        "agility": data["agility"],
        "farming_bonus_plots": farming_bonuses,
    }


_READ_ONLY_TOOLS = (
    get_character_summary,
    get_bank,
    get_skill_details,
    get_equipment_and_combat,
    get_quests_and_shop,
    get_mastery_progress,
    get_farming_and_ranching,
    get_active_bonuses,
    analyze_bank_cleanup,
    plan_crafting,
    check_combat_safety,
    search_game_data,
    list_save_backups,
)


def create_server() -> MCPServer:
    instructions = (
        "Read-only Melvor Idle 2 character & game database tools. Always call these MCP tools "
        "(get_character_summary, get_bank, analyze_bank_cleanup, plan_crafting, check_combat_safety, "
        "get_skill_details, get_mastery_progress, get_farming_and_ranching, get_active_bonuses, "
        "get_equipment_and_combat, get_quests_and_shop, search_game_data) instead of running ad-hoc scripts."
    )
    server = MCPServer("melvor-idle-2", instructions=instructions)
    for fn in _READ_ONLY_TOOLS:
        server.tool(annotations=READ_ONLY_TOOL)(fn)
    server.tool(annotations=WRITE_TOOL)(backup_saves_now)
    return server


def _client_config_paths() -> dict[str, Path]:
    if sys.platform == "darwin":
        claude = Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"
    elif sys.platform == "win32":
        claude = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "Claude/claude_desktop_config.json"
    else:
        claude = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "Claude/claude_desktop_config.json"
    return {
        "claude-desktop": claude,
        "cursor": Path.home() / ".cursor/mcp.json",
        "antigravity": Path.home() / ".gemini/config/mcp_config.json",
    }


def _server_launch_spec() -> dict[str, Any]:
    if getattr(sys, "frozen", False):
        return {"command": str(Path(sys.executable).resolve())}
    if exe := shutil.which("melvor-mcp"):
        return {"command": str(Path(exe).resolve())}
    return {"command": str(Path(sys.executable).resolve()), "args": ["-m", "melvor_mcp"]}


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text("utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in {_redact_path(path)}, got {type(data).__name__}")
    return data


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def install_mcp_clients(
    client: str = "auto",
    *,
    config_paths: dict[str, Path] | None = None,
    server_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    paths = config_paths if config_paths is not None else _client_config_paths()
    if client == "auto":
        targets = [k for k, p in paths.items() if p.exists() or p.parent.exists()]
        if not targets:
            targets = ["claude-desktop"] if "claude-desktop" in paths else list(paths.keys())
    elif client == "all":
        targets = list(paths.keys())
    elif client in paths:
        targets = [client]
    else:
        raise ValueError(f"Unknown client {client!r}. Choose from: auto, all, {', '.join(paths)}")

    spec = server_spec if server_spec is not None else _server_launch_spec()
    installed: list[dict[str, str]] = []
    for name in targets:
        p = paths[name]
        cfg = _load_json_dict(p)
        servers = cfg.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise TypeError(f"Expected 'mcpServers' object in {_redact_path(p)}")
        servers["melvor-idle-2"] = spec
        _write_json_atomic(p, cfg)
        installed.append({"client": name, "config_path": _redact_path(p)})
    return {"installed": installed, "server": spec}


def uninstall_mcp_clients(
    client: str = "all",
    *,
    config_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    paths = config_paths if config_paths is not None else _client_config_paths()
    if client == "all":
        targets = list(paths.keys())
    elif client in paths:
        targets = [client]
    else:
        raise ValueError(f"Unknown client {client!r}. Choose from: all, {', '.join(paths)}")

    removed: list[dict[str, str]] = []
    for name in targets:
        p = paths[name]
        if not p.exists():
            continue
        cfg = _load_json_dict(p)
        servers = cfg.get("mcpServers")
        if isinstance(servers, dict) and "melvor-idle-2" in servers:
            del servers["melvor-idle-2"]
            _write_json_atomic(p, cfg)
            removed.append({"client": name, "config_path": _redact_path(p)})
    return {"removed": removed}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Read-only Melvor Idle 2 MCP server & inspector")
    parser.add_argument("--summary", action="store_true", help="Print JSON character summary and exit")
    parser.add_argument("--backup", metavar="LABEL", nargs="?", const="cli", help="Back up saves now and exit")
    parser.add_argument(
        "--install",
        metavar="CLIENT",
        nargs="?",
        const="auto",
        choices=("auto", "all", "claude-desktop", "cursor", "antigravity"),
        help="Auto-configure local MCP clients (auto, all, claude-desktop, cursor, antigravity) and exit",
    )
    parser.add_argument(
        "--uninstall",
        metavar="CLIENT",
        nargs="?",
        const="all",
        choices=("all", "claude-desktop", "cursor", "antigravity"),
        help="Remove melvor-idle-2 from local MCP client configs and exit",
    )
    args = parser.parse_args(argv)
    if args.install:
        print(json.dumps(install_mcp_clients(args.install), indent=2))
        return
    if args.uninstall:
        print(json.dumps(uninstall_mcp_clients(args.uninstall), indent=2))
        return
    if args.backup:
        print(json.dumps(backup_saves_now(args.backup), indent=2))
        return
    if args.summary:
        print(json.dumps(get_character_summary(), indent=2))
        return
    create_server().run()
