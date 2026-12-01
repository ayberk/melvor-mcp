# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Generator
from typing import Any

from melvor_mcp.db import DB, _find_in_registries
from melvor_mcp.save import parse_save

CRAFTABLE_SOURCE_TYPES = (
    "ArtisanRecipe",
    "ItemUpgrade",
    "CookingRecipe",
    "HerbloreRecipe",
    "GrainMillRecipe",
)


def _open_quest_costs(qobj: dict[str, Any], sq: dict[str, Any] | None) -> Generator[dict[str, Any]]:
    if sq and sq["state"] in ("Completed", "Claimed"):
        return
    saved_steps = {s["step_id"]: s for s in (sq or {}).get("steps", [])}
    for sdef in qobj.get("Steps") or []:
        if not isinstance(sdef, dict):
            continue
        s_saved = saved_steps.get(str(sdef.get("Id")))
        if s_saved and s_saved["state"] == "Complete":
            continue
        saved_tasks = {t["task_id"]: t for t in (s_saved or {}).get("tasks", [])}
        for tdef in sdef.get("TasksInOrder") or []:
            if not isinstance(tdef, dict):
                continue
            t_saved = saved_tasks.get(str(tdef.get("Id")))
            if not (t_saved and (t_saved["state"] == "Complete" or t_saved["costs_met"])) and isinstance(
                costs := tdef.get("Costs"), dict
            ):
                yield costs


def _remaining_quest_and_shop_item_needs(data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    needs: dict[str, list[dict[str, Any]]] = {}
    saved_quests = {q["quest_id"]: q for q in data["quests"]}
    for qid, qobj in DB.registries.get("Quest", {}).items():
        q_name = DB.label(qid, "Quest")
        for costs in _open_quest_costs(qobj, saved_quests.get(qid)):
            for ic in costs.get("Items") or []:
                if isinstance(ic, dict) and isinstance(item_id := ic.get("Item"), str):
                    needs.setdefault(item_id, []).append(
                        {"source": "Quest", "name": q_name, "quantity": int(ic.get("Quantity", 1))}
                    )
    bought = {s["purchase_id"]: int(s["purchased"]) for s in data["shop_upgrades"]}
    for pid, pobj in DB.registries.get("ShopPurchase", {}).items():
        limit = int(pobj.get("DefaultBuyLimit") or 0)
        if limit <= 0 or (pobj.get("Provides") or {}).get("Items"):
            continue
        rem_buys = limit - bought.get(pid, 0)
        if rem_buys <= 0:
            continue
        p_name = DB.label(pid, "ShopPurchase")
        for ic in ((pobj.get("Costs") or {}).get("Items") or []):
            if isinstance(ic, dict) and isinstance(item_id := ic.get("Item"), str):
                needs.setdefault(item_id, []).append(
                    {"source": "ShopPurchase", "name": p_name, "quantity": int(ic.get("Quantity", 1)) * rem_buys}
                )
    return needs


def analyze_bank_cleanup(include_locked: bool = False, limit: int = 30, save_id: str = "") -> dict[str, Any]:
    """Analyze bank stacks to find what is safe to sell vs worth hoarding. Cross-references every bank item against uncompleted Quest task costs, unpurchased permanent Shop upgrades, ItemUpgrades, crafting/cooking/herblore/runecrafting/ranching recipes, and item capabilities."""
    DB.ensure_loaded(required=True)
    data = parse_save(save_id)
    needs_map = _remaining_quest_and_shop_item_needs(data)
    item_reg = DB.registries.get("Item", {})
    cap = max(1, min(limit, 100))

    safe_junk: list[dict[str, Any]] = []
    standalone_gear: list[dict[str, Any]] = []
    quest_or_shop_keep: list[dict[str, Any]] = []
    crafting_or_utility: list[dict[str, Any]] = []

    for tab in data["bank_tabs"]:
        for it in tab["items"]:
            if it["quantity"] <= 0:
                continue
            if it["locked"] and not include_locked:
                continue
            iid = it["item_id"]
            iobj = item_reg.get(iid, {})
            desc = DB.tr(str(iobj.get("Description") or "")) or None
            caps = [k.split(":", 1)[-1] for k in (iobj.get("Capabilities") or {})]
            uses = DB.item_uses.get(iid, [])
            q_needs = needs_map.get(iid, [])
            base_info: dict[str, Any] = {
                "tab": tab["tab_index"],
                "item_id": iid,
                "name": it["name"],
                "quantity": it["quantity"],
                "unit_gp": it["unit_gp"],
                "stack_gp": it["stack_gp"],
                "locked": it["locked"],
            }
            if desc:
                base_info["description"] = desc
            if q_needs:
                total_needed = sum(n["quantity"] for n in q_needs)
                quest_or_shop_keep.append(
                    {
                        **base_info,
                        "total_needed": total_needed,
                        "surplus_quantity": max(0, it["quantity"] - total_needed),
                        "needed_by": q_needs[:8],
                        "also_used_in": sorted({u["category"] for u in uses}),
                    }
                )
            elif uses:
                use_cats = sorted({u["category"] for u in uses})
                crafting_or_utility.append(
                    {
                        **base_info,
                        "use_categories": use_cats,
                        "sample_uses": [f"{u['category']}: {u['name']}" for u in uses[:5]],
                    }
                )
            elif any(c in caps for c in ("Equipment", "Weapon")):
                standalone_gear.append({**base_info, "capabilities": caps})
            elif caps or (desc and "keep" in desc.lower()):
                crafting_or_utility.append(
                    {**base_info, "use_categories": caps or ["FutureContentNote"], "sample_uses": []}
                )
            else:
                safe_junk.append(base_info)

    for bucket in (safe_junk, standalone_gear, quest_or_shop_keep, crafting_or_utility):
        bucket.sort(key=lambda x: x["stack_gp"], reverse=True)

    return {
        "summary": {
            "safe_to_sell_no_uses_stacks": len(safe_junk),
            "safe_to_sell_no_uses_gp": sum(x["stack_gp"] for x in safe_junk),
            "standalone_gear_stacks": len(standalone_gear),
            "standalone_gear_gp": sum(x["stack_gp"] for x in standalone_gear),
            "needed_for_quests_or_shop_stacks": len(quest_or_shop_keep),
            "crafting_or_utility_stacks": len(crafting_or_utility),
        },
        "safe_to_sell_no_uses": safe_junk[:cap],
        "standalone_gear_candidates": standalone_gear[:cap],
        "keep_for_quests_or_shop": quest_or_shop_keep[:cap],
        "top_value_crafting_or_utility": crafting_or_utility[: min(cap, 15)],
    }


def _check_requirements(
    reqs: Any,
    skill_levels: dict[str, int],
    completed_quests: set[str],
    bought_shop: dict[str, int],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for req in reqs or []:
        if not isinstance(req, dict):
            continue
        rtype = str(req.get("Type") or "")
        rdata = req.get("Data") if isinstance(req.get("Data"), dict) else {}
        if rtype == "MelvorBase:Level":
            sk = str((rdata.get("Component") or {}).get("Entity", "")).split(":", 1)[-1]
            need_lvl = int(rdata.get("Level", 1))
            cur_lvl = skill_levels.get(sk, 1)
            out.append(
                {
                    "type": "Level",
                    "skill": sk,
                    "required_level": need_lvl,
                    "current_level": cur_lvl,
                    "met": cur_lvl >= need_lvl,
                    "levels_missing": max(0, need_lvl - cur_lvl),
                }
            )
        elif rtype in ("MelvorBase:Quest", "MelvorBase:QuestCompleted"):
            qid = str(rdata.get("Quest") or rdata.get("Id") or "")
            out.append(
                {
                    "type": "Quest",
                    "quest_id": qid,
                    "name": DB.label(qid, "Quest") if qid else None,
                    "met": bool(qid and qid in completed_quests),
                }
            )
        elif rtype == "MelvorBase:ShopPurchase":
            pid = str(rdata.get("Purchase") or rdata.get("ShopPurchase") or rdata.get("Id") or "")
            need_cnt = int(rdata.get("Count") or rdata.get("Quantity") or 1)
            have_cnt = bought_shop.get(pid, 0)
            out.append(
                {
                    "type": "ShopPurchase",
                    "purchase_id": pid,
                    "name": DB.label(pid, "ShopPurchase") if pid else None,
                    "required_count": need_cnt,
                    "purchased_count": have_cnt,
                    "met": bool(pid and have_cnt >= need_cnt),
                }
            )
        elif rtype:
            out.append({"type": rtype.split(":", 1)[-1], "met": False, "details": rdata})
    return out


def _recipe_sort_key(
    src: dict[str, Any],
    skill_levels: dict[str, int],
    completed_quests: set[str],
    bought_shop: dict[str, int],
) -> tuple[int, int, int]:
    checked = _check_requirements(src.get("requirements"), skill_levels, completed_quests, bought_shop)
    unmet_other = sum(1 for r in checked if not r["met"] and r.get("type") != "Level")
    missing_lvls = sum(int(r.get("levels_missing", 0)) for r in checked if r.get("type") == "Level")
    max_lvl = max((int(r.get("required_level", 1)) for r in checked if r.get("type") == "Level"), default=1)
    return (unmet_other, missing_lvls, max_lvl)


def plan_crafting(
    target: str,
    quantity: int = 1,
    subtract_owned_target: bool = True,
    save_id: str = "",
) -> dict[str, Any]:
    """Build a net shopping & crafting plan for an Item, ItemUpgrade, Recipe, ShopPurchase, or Quest. Recursively subtracts items and currencies already in the player's Bank and Wallet, reporting exact missing raw materials, intermediate crafting steps, and skill level gaps."""
    DB.ensure_loaded(required=True)
    data = parse_save(save_id)
    found = _find_in_registries(target, ("Item", "ItemUpgrade", "ShopPurchase", "Quest", *CRAFTABLE_SOURCE_TYPES))
    if not found:
        return {"error": f"Could not find item, recipe, shop upgrade, or quest matching {target!r}"}
    cat, full_id, obj = found
    qty = max(1, quantity)

    bank_rem: Counter[str] = Counter()
    for tab in data["bank_tabs"]:
        for it in tab["items"]:
            if it["quantity"] > 0:
                bank_rem[it["item_id"]] += int(it["quantity"])

    wallet_have: dict[str, int] = {
        "MelvorBase:GoldPieces": int(data["header"]["gp"]),
        "MelvorBase:SlayerCoins": int(data["header"]["slayer_coins"]),
    }
    for c in data["currencies"]:
        wallet_have[c["id"]] = int(c["quantity"])

    skill_levels = {sk: int(v["level"]) for sk, v in data["skills"].items()}
    completed_quests = {q["quest_id"] for q in data["quests"] if q["state"] in ("Completed", "Claimed")}
    bought_shop = {s["purchase_id"]: int(s["purchased"]) for s in data["shop_upgrades"]}
    currency_needed: Counter[str] = Counter()
    raw_missing: Counter[str] = Counter()
    skill_gaps: dict[str, dict[str, int]] = {}
    unmet_prereqs: list[dict[str, Any]] = []
    craft_steps: list[dict[str, Any]] = []

    def record_reqs(reqs: Any) -> list[dict[str, Any]]:
        checked = _check_requirements(reqs, skill_levels, completed_quests, bought_shop)
        for r in checked:
            if not r["met"]:
                if r.get("type") == "Level":
                    prev = skill_gaps.get(r["skill"])
                    if not prev or r["required_level"] > prev["required_level"]:
                        skill_gaps[r["skill"]] = {
                            "current_level": r["current_level"],
                            "required_level": r["required_level"],
                            "levels_missing": r["levels_missing"],
                        }
                elif r not in unmet_prereqs:
                    unmet_prereqs.append(r)
        return checked

    def resolve_item(item_id: str, need: int, visited: frozenset[str], consume_bank: bool = True) -> dict[str, Any]:
        used = min(need, bank_rem[item_id]) if consume_bank else 0
        if consume_bank and used:
            bank_rem[item_id] -= used
        rem = need - used
        node: dict[str, Any] = {
            "item_id": item_id,
            "name": DB.label(item_id, "Item"),
            "needed": need,
            "from_bank": used,
            "missing": rem,
        }
        if rem <= 0:
            return node
        sources = DB.item_sources.get(item_id, [])
        craft_candidates = [
            s
            for s in sources
            if s["source_type"] in CRAFTABLE_SOURCE_TYPES
            and s.get("ingredients")
            and item_id not in visited
        ]
        craft_src = (
            min(
                craft_candidates,
                key=lambda s: _recipe_sort_key(s, skill_levels, completed_quests, bought_shop),
            )
            if craft_candidates
            else None
        )
        if not craft_src:
            raw_missing[item_id] += rem
            gather = [
                {"type": s["source_type"], "name": s["name"], "skill": s.get("skill")}
                for s in sources
                if s["source_type"] not in CRAFTABLE_SOURCE_TYPES
            ]
            if gather:
                node["gather_via"] = gather[:4]
            return node

        out_qty = int(craft_src.get("output_quantity") or 1)
        batches = math.ceil(rem / max(1, out_qty))
        reqs = record_reqs(craft_src.get("requirements"))
        ing = craft_src.get("ingredients") or {}
        nxt_vis = visited | {item_id}
        sub_items = [
            resolve_item(ic["Item"], int(ic.get("Quantity", 1)) * batches, nxt_vis)
            for ic in (ing.get("Items") or [])
            if isinstance(ic, dict) and isinstance(ic.get("Item"), str)
        ]
        for cc in [*(ing.get("Currencies") or ()), *(ing.get("Currency") or ())]:
            if isinstance(cc, dict) and isinstance(cc.get("Currency"), str):
                currency_needed[cc["Currency"]] += int(cc.get("Quantity", 0)) * batches
        craft_steps.append(
            {
                "recipe_type": craft_src["source_type"],
                "recipe_id": craft_src["id"],
                "name": craft_src["name"],
                "skill": craft_src.get("skill"),
                "batches": batches,
                "produces": batches * out_qty,
                "requirements": reqs,
            }
        )
        node["craft_via"] = {
            "recipe_type": craft_src["source_type"],
            "skill": craft_src.get("skill"),
            "batches": batches,
            "ingredients": sub_items,
        }
        return node

    root_reqs = record_reqs(obj.get("Requirements"))
    breakdown: list[dict[str, Any]] = []
    already_owned = 0

    if cat == "Item":
        already_owned = bank_rem[full_id]
        tree = resolve_item(full_id, qty, frozenset(), consume_bank=subtract_owned_target)
        breakdown.append(tree)
    elif cat in (*CRAFTABLE_SOURCE_TYPES, "ShopPurchase"):
        ing = obj.get("Ingredients") or obj.get("Costs") or {}
        for ic in ing.get("Items") or []:
            if isinstance(ic, dict) and isinstance(ic.get("Item"), str):
                breakdown.append(resolve_item(ic["Item"], int(ic.get("Quantity", 1)) * qty, frozenset()))
        for cc in [*(ing.get("Currencies") or ()), *(ing.get("Currency") or ())]:
            if isinstance(cc, dict) and isinstance(cc.get("Currency"), str):
                currency_needed[cc["Currency"]] += int(cc.get("Quantity", 0)) * qty
    elif cat == "Quest":
        sq = next((q for q in data["quests"] if q["quest_id"] == full_id), None)
        q_items: Counter[str] = Counter()
        for costs in _open_quest_costs(obj, sq):
            for ic in costs.get("Items") or []:
                if isinstance(ic, dict) and isinstance(ic.get("Item"), str):
                    q_items[ic["Item"]] += int(ic.get("Quantity", 1))
            for cc in [*(costs.get("Currencies") or ()), *(costs.get("Currency") or ())]:
                if isinstance(cc, dict) and isinstance(cc.get("Currency"), str):
                    currency_needed[cc["Currency"]] += int(cc.get("Quantity", 0))
        for iid, nq in q_items.items():
            breakdown.append(resolve_item(iid, nq, frozenset()))

    currencies_summary = [
        {
            "currency_id": cid,
            "name": DB.label(cid),
            "needed": need_c,
            "have": wallet_have.get(cid, 0),
            "missing": max(0, need_c - wallet_have.get(cid, 0)),
        }
        for cid, need_c in currency_needed.items()
    ]
    missing_raw_list = [
        {"item_id": iid, "name": DB.label(iid, "Item"), "missing_quantity": mq}
        for iid, mq in raw_missing.most_common()
    ]
    ready = (
        not missing_raw_list
        and not skill_gaps
        and not unmet_prereqs
        and all(c["missing"] == 0 for c in currencies_summary)
    )
    out_plan: dict[str, Any] = {
        "target": {"category": cat, "id": full_id, "name": DB.label(full_id, cat), "quantity": qty},
        "already_in_bank": already_owned if cat == "Item" else None,
        "ready_to_complete": ready,
        "skill_gaps": skill_gaps,
        "target_requirements": root_reqs,
        "currencies": currencies_summary,
        "missing_raw_materials": missing_raw_list,
        "crafting_steps_in_order": craft_steps,
        "ingredient_tree": breakdown,
    }
    if unmet_prereqs:
        out_plan["unmet_prerequisites"] = unmet_prereqs
    return out_plan


def _iter_active_player_bonuses(
    data: dict[str, Any],
    food_qty: int,
    *,
    include_depletable: bool = True,
) -> list[dict[str, Any]]:
    item_reg = DB.registries.get("Item", {})
    prayer_reg = DB.registries.get("Prayer", {})
    shop_reg = DB.registries.get("ShopPurchase", {})
    node_reg = DB.registries.get("AstrologyNode", {})
    bonuses: list[dict[str, Any]] = []

    for eq in data["combat"].get("equipped", []):
        caps = (item_reg.get(eq["item_id"]) or {}).get("Capabilities") or {}
        if (eq_cap := caps.get("MelvorBase:Equipment")) and isinstance(eq_cap.get("Bonuses"), dict):
            bonuses.append(eq_cap["Bonuses"])
    if include_depletable:
        for tb in data["combat"].get("toolbelt", []):
            caps = (item_reg.get(tb["item_id"]) or {}).get("Capabilities") or {}
            if (tb_cap := caps.get("MelvorBase:Toolbelt")) and isinstance(tb_cap.get("Bonuses"), dict):
                bonuses.append(tb_cap["Bonuses"])
        if food_qty > 0 and (fid := data["combat"].get("selected_food_id")):
            fcap = ((item_reg.get(fid) or {}).get("Capabilities") or {}).get("MelvorBase:Food") or {}
            fbon = (fcap.get("Bonuses") or {}).get("Modifiers")
            if isinstance(fbon, dict):
                bonuses.append(fbon)
        for pr in data["combat"].get("prayers", []):
            if pr.get("active"):
                pbon = (prayer_reg.get(pr["prayer_id"]) or {}).get("Bonuses")
                if isinstance(pbon, dict):
                    bonuses.append(pbon)
    for sh in data["shop_upgrades"]:
        cnt = int(sh.get("purchased") or 0)
        sbon = ((shop_reg.get(sh["purchase_id"]) or {}).get("Provides") or {}).get("Bonuses")
        if cnt > 0 and isinstance(sbon, dict):
            for _ in range(cnt):
                bonuses.append(sbon)
    for const in data["astrology"].get("constellations", []):
        for nd in const.get("unlocked_nodes", []):
            nbon = (node_reg.get(nd["node_id"]) or {}).get("Bonuses")
            if isinstance(nbon, dict):
                bonuses.append(nbon)
    return bonuses


def _compute_defense_profile(
    data: dict[str, Any],
    food_qty: int,
    player_style: str,
    gear_armour: float,
    base_heal: int,
    food_id: str | None,
    *,
    include_depletable: bool,
) -> dict[str, Any]:
    stats: defaultdict[tuple[str, str | None], float] = defaultdict(float)
    for bon in _iter_active_player_bonuses(data, food_qty, include_depletable=include_depletable):
        for g in bon.get("Global") or []:
            if isinstance(g, dict) and g.get("Condition") is None and isinstance(sg := g.get("StatGroup"), str):
                stats[(sg.removeprefix("Global"), None)] += float(g.get("Value", 0.0))
        for c in bon.get("Component") or []:
            if not isinstance(c, dict) or c.get("Condition") is not None:
                continue
            lctx = c.get("LocalContext") or {}
            comp = lctx.get("Component") or {}
            if comp.get("Entity") and comp.get("Entity") != "MelvorBase:Combat":
                continue
            if comp.get("Component") == "Enemy" or (lctx.get("CombatStyle") and lctx["CombatStyle"] != player_style):
                continue
            sname = (c.get("Stat") or {}).get("Name")
            if not isinstance(sname, str):
                continue
            dt_ctx = lctx.get("DamageType")
            qual = (
                lctx.get("CombatStat")
                if sname in ("FlatCombatStatValue", "PercentCombatStatValue")
                else (dt_ctx if sname in ("FlatProtectionRating", "PercentProtectionRating") and isinstance(dt_ctx, str) else None)
            )
            stats[(sname, qual)] += float(c.get("Value", 0.0))

    hp_lvl = int((data["skills"].get("Hitpoints") or {}).get("level", 10))
    max_hp = max(1, math.floor(hp_lvl * 10 * (1.0 + stats[("PercentMaxHitpoints", None)]) + stats[("FlatMaxHitpoints", None)]))
    armour = max(
        0,
        round((gear_armour + stats[("FlatCombatStatValue", "MelvorBase:Armour")]) * (1.0 + stats[("PercentCombatStatValue", "MelvorBase:Armour")])),
    )
    ae_threshold = min(1.0, max(0.0, 0.25 + stats[("FlatAutoEatThreshold", None)]))
    ae_eff = max(0.01, 1.0 + stats[("FlatAutoEatEfficiency", None)])
    heal_per_food = (
        max(1, int(max(1, int(base_heal * (1.0 + stats[("PercentHealing", None)]) + stats[("FlatHealing", None)])) * ae_eff))
        if food_id
        else 0
    )
    return {
        "max_hp": max_hp,
        "armour": armour,
        "ae_threshold": ae_threshold,
        "ae_hp": math.floor(ae_threshold * max_hp + 0.5),
        "heal_per_food": heal_per_food,
        "stats": stats,
    }


def _resolve_combat_targets(target: str, data: dict[str, Any]) -> tuple[str, str, list[str]] | None:
    q = target.strip() or (data["header"].get("active_action", "") if data["header"].get("active_skill") == "Combat" else "")
    hit = _find_in_registries(q, ("Enemy", "CombatArea", "Dungeon"))
    if not hit:
        return None
    cat, matched_id, obj = hit
    if cat == "Enemy":
        return cat, matched_id, [matched_id]
    if cat == "CombatArea":
        return cat, matched_id, [e for e in (obj.get("Enemies") or []) if isinstance(e, str)]
    waves = [
        w_e["Enemy"]
        for wave in (obj.get("Enemies") or [])
        if isinstance(wave, dict)
        for w_e in (wave.get("Enemies") or [])
        if isinstance(w_e, dict) and isinstance(w_e.get("Enemy"), str)
    ]
    return cat, matched_id, list(dict.fromkeys(waves))


def check_combat_safety(enemy_or_area: str = "", save_id: str = "") -> dict[str, Any]:
    """Deterministic 'Can I AFK This Overnight?' combat survival check against an Enemy, CombatArea, or Dungeon (defaults to current active combat target). Models Melvor Idle 2 Protection Ratings, Combat Triangle, Armour Break, Auto-Eat threshold, and food supply duration."""
    DB.ensure_loaded(required=True)
    data = parse_save(save_id)
    resolved = _resolve_combat_targets(enemy_or_area, data)
    if not resolved:
        return {
            "error": (
                f"Could not match {enemy_or_area!r} to an Enemy, CombatArea, or Dungeon"
                if enemy_or_area
                else "Not currently in combat; pass an `enemy_or_area` name or ID (e.g. 'Tainted Treant', 'Golbin Forest', 'Hobgolbin Camp')."
            )
        }
    target_kind, target_id, enemy_ids = resolved

    item_reg = DB.registries.get("Item", {})
    wt_reg = DB.registries.get("WeaponType", {})
    stance_reg = DB.registries.get("AttackStance", {})
    style_reg = DB.registries.get("CombatStyle", {})
    enemy_reg = DB.registries.get("Enemy", {})
    atk_reg = DB.registries.get("Attack", {})

    player_style = "MelvorBase:Melee"
    weapon_styles: list[str] = []
    for eq in data["combat"].get("equipped", []):
        wcap = ((item_reg.get(eq["item_id"]) or {}).get("Capabilities") or {}).get("MelvorBase:Weapon")
        if isinstance(wcap, dict) and isinstance(wt_id := wcap.get("Type"), str):
            stances = (wt_reg.get(wt_id) or {}).get("Stances") or []
            weapon_styles = list(
                dict.fromkeys(
                    st_style
                    for s in stances
                    if isinstance(st_style := (stance_reg.get(s) or {}).get("CombatStyle"), str)
                )
            )
            if weapon_styles:
                player_style = weapon_styles[0]
                break

    food_id = data["combat"].get("selected_food_id")
    food_qty = (
        sum(int(it["quantity"]) for t in data["bank_tabs"] for it in t["items"] if it["item_id"] == food_id)
        if food_id
        else 0
    )
    base_heal = int((((item_reg.get(food_id or "") or {}).get("Capabilities") or {}).get("MelvorBase:Food") or {}).get("BaseHealing", 0))

    gear_armour = 0.0
    gear_prot: Counter[str] = Counter()
    for eq in data["combat"].get("equipped", []):
        estats = (((item_reg.get(eq["item_id"]) or {}).get("Capabilities") or {}).get("MelvorBase:Equipment") or {}).get("Stats") or {}
        for st in estats.get("Stats") or []:
            if isinstance(st, dict) and st.get("Stat") == "MelvorBase:Armour":
                gear_armour += float(st.get("Value", 0))
        for pr in estats.get("ProtectionRatings") or []:
            if isinstance(pr, dict) and isinstance(dt := pr.get("DamageType"), str):
                gear_prot[dt] += int(pr.get("Value", 0))

    buffed = _compute_defense_profile(
        data, food_qty, player_style, gear_armour, base_heal, food_id, include_depletable=True
    )
    unbuffed = _compute_defense_profile(
        data, food_qty, player_style, gear_armour, base_heal, food_id, include_depletable=False
    )

    def _effective_hit(
        prof: dict[str, Any], dt: str, atk_pwr: int, res_tri_val: float, raw_dmg_val: int
    ) -> tuple[int, int, bool]:
        st = prof["stats"]
        p_prot = max(
            0,
            int(
                (gear_prot[dt] + st[("FlatProtectionRating", None)] + st[("FlatProtectionRating", dt)])
                * (1.0 + st[("PercentProtectionRating", None)] + st[("PercentProtectionRating", dt)])
            ),
        )
        denom = atk_pwr + p_prot
        base_r = (p_prot / denom) if denom > 0 else 0.0
        res = min(
            1.0,
            max(
                0.0,
                min(0.7, max(0.0, (base_r + st[("FlatResistance", None)]) * (1.0 + st[("PercentResistance", None)])))
                * (1.0 + res_tri_val),
            ),
        )
        arm = prof["armour"]
        h_int = max(1, int(raw_dmg_val * (1.0 - res) - arm))
        broken = arm > 0 and h_int >= arm
        h_final = max(1, int(raw_dmg_val * (1.0 - res))) if broken else h_int
        return h_final, h_int, broken

    triangle_map: dict[tuple[str, str], float] = {}
    for ct in DB.registries.get("CombatTriangleBonus", {}).values():
        p_st, e_st = ct.get("PlayerStyle"), ct.get("EnemyStyle")
        for c in (ct.get("Bonuses") or {}).get("Component") or []:
            if (c.get("Stat") or {}).get("Name") == "ResistanceCombatTriangle" and isinstance(p_st, str) and isinstance(e_st, str):
                triangle_map[(p_st, e_st)] = float(c.get("Value", 0.0))

    enemy_reports: list[dict[str, Any]] = []
    any_status_or_passive = False
    for eid in enemy_ids:
        eobj = enemy_reg.get(eid)
        if not eobj:
            continue
        elevs = {lv["Key"]: int(lv.get("Value", 1)) for lv in (eobj.get("Levels") or []) if isinstance(lv, dict) and "Key" in lv}
        estats_raw = eobj.get("Stats") or {}
        estat_map = {st["Stat"]: float(st.get("Value", 0.0)) for st in (estats_raw.get("Stats") or []) if isinstance(st, dict) and "Stat" in st}
        epower_map = {pr["DamageType"]: int(pr.get("Value", 0)) for pr in (estats_raw.get("PowerRatings") or []) if isinstance(pr, dict) and "DamageType" in pr}
        e_dmg_type = str(eobj.get("DamageType") or "MelvorBase:Normal")
        e_stances = eobj.get("Stances") or []
        e_stance_id = e_stances[0].get("Stance") if e_stances and isinstance(e_stances[0], dict) else "MelvorBase:Stab"
        e_style = str((stance_reg.get(str(e_stance_id)) or {}).get("CombatStyle") or "MelvorBase:Melee")
        style_obj = style_reg.get(e_style) or {}
        mhf = style_obj.get("MaxHitFormula") or {}
        mhf_data = mhf.get("Data") or {}
        e_lvl = sum(elevs.get(lr["Level"], 1) * float(lr.get("Ratio", 1.0)) for lr in (mhf_data.get("Levels") or []) if isinstance(lr, dict))
        if mhf.get("Type") == "MelvorBase:DamageBonus":
            sp_max = estat_map.get(str(mhf_data.get("MaxHitStat")), 0.0)
            dmg_b = estat_map.get(str(mhf_data.get("DamageBonusStat")), 0.0)
            e_base_max = math.floor(sp_max * (1.0 + dmg_b) * (1.0 + (e_lvl + 1.0) / 200.0))
        else:
            str_b = estat_map.get(str(mhf_data.get("StrengthBonusStat")), 0.0)
            e_base_max = math.floor(22.0 + e_lvl + (e_lvl + 17.0) * str_b / 64.0)
        e_base_max = max(1, e_base_max)
        e_hp = elevs.get("MelvorBase:Hitpoints", 1) * 10

        atk_entries = [("MelvorBase:Normal", 1.0)] + [
            (ac["Attack"], float(ac.get("Chance", 0.0)))
            for ac in (eobj.get("Attacks") or [])
            if isinstance(ac, dict) and isinstance(ac.get("Attack"), str)
        ]
        worst_hit = 1
        worst_hit_unbuffed = 1
        worst_hit_intact = 1
        worst_atk_name = "Normal Attack"
        any_armour_break = False
        special_notes: list[str] = []

        res_tri = triangle_map.get((player_style, e_style), 0.0)
        for atk_id, _chance in atk_entries:
            aobj = atk_reg.get(atk_id) or {}
            aname = DB.label(atk_id, "Attack")
            dt = str(aobj.get("DamageType") or e_dmg_type)
            atk_pwr = epower_map.get(dt, 0)

            for eff_list_key in ("PreHitEffects", "OnHitEffects"):
                for eff in aobj.get(eff_list_key) or []:
                    if isinstance(eff, dict) and eff.get("Effect"):
                        raw_eff = eff["Effect"]
                        if isinstance(raw_eff, dict):
                            eff_id = (raw_eff.get("Data") or {}).get("Effect") or raw_eff.get("Type") or ""
                        else:
                            eff_id = str(raw_eff)
                        eff_label = f"{aname}: {DB.label(str(eff_id))}"
                        if eff_id and eff_label not in special_notes:
                            special_notes.append(eff_label)

            for hit_grp in aobj.get("Hits") or []:
                if not isinstance(hit_grp, dict):
                    continue
                hit_cnt = int(hit_grp.get("Count", 1))
                raw_dmg = 0
                raw_dmg_unbuffed = 0
                for dmg_part in hit_grp.get("Damage") or []:
                    if not isinstance(dmg_part, dict):
                        continue
                    form = dmg_part.get("Formula") or {}
                    f_pct = float((form.get("Data") or {}).get("Percent", 1.0))
                    ftype = form.get("Type")
                    if ftype in ("MelvorBase:NormalDamage", "MelvorBase:MaxHit"):
                        d_part = math.floor(e_base_max * f_pct)
                        raw_dmg += d_part
                        raw_dmg_unbuffed += d_part
                    elif ftype == "MelvorBase:CurrentHitpoints":
                        is_def = dmg_part.get("Character") == "Defender"
                        raw_dmg += math.floor((buffed["max_hp"] if is_def else e_hp) * f_pct)
                        raw_dmg_unbuffed += math.floor((unbuffed["max_hp"] if is_def else e_hp) * f_pct)
                raw_dmg = max(1, raw_dmg)
                raw_dmg_unbuffed = max(1, raw_dmg_unbuffed)
                h_eff, h_intact, b_arm = _effective_hit(buffed, dt, atk_pwr, res_tri, raw_dmg)
                h_unb, _, _ = _effective_hit(unbuffed, dt, atk_pwr, res_tri, raw_dmg_unbuffed)
                if hit_cnt > 1:
                    note = f"{aname} hits {hit_cnt}x per turn"
                    if note not in special_notes:
                        special_notes.append(note)
                if h_eff > worst_hit:
                    worst_hit = h_eff
                    worst_hit_intact = h_intact
                    worst_atk_name = aname
                    any_armour_break = b_arm
                worst_hit_unbuffed = max(worst_hit_unbuffed, h_unb)

        for pas in eobj.get("Passives") or []:
            if isinstance(pas, str):
                special_notes.append(f"Passive: {DB.label(pas)}")
        if special_notes:
            any_status_or_passive = True

        interval_ms = max(250.0, estat_map.get("MelvorBase:AttackInterval", 3000.0))
        turns_hr = 3600000.0 / interval_ms
        min_food_hours = (
            round((food_qty * buffed["heal_per_food"]) / max(1.0, worst_hit * turns_hr), 2)
            if (food_id and food_qty > 0 and buffed["heal_per_food"] > 0)
            else 0.0
        )
        safe = bool(food_id and food_qty > 0 and worst_hit <= buffed["ae_hp"])
        safe_unbuffed = bool(food_id and food_qty > 0 and worst_hit_unbuffed <= unbuffed["ae_hp"])
        warnings: list[str] = []
        if not food_id or food_qty <= 0:
            warnings.append("No combat food equipped or 0 food remaining in Bank!")
        if worst_hit > buffed["ae_hp"]:
            warnings.append(
                f"ONE-SHOT RISK: Worst hit ({worst_hit}) exceeds Auto-Eat threshold ({buffed['ae_hp']} HP) by {worst_hit - buffed['ae_hp']} HP!"
            )
        elif not safe_unbuffed:
            warnings.append(
                f"PRAYER/CONSUMABLE DEPENDENT: If Prayer points or Combat Toolbelt consumables run out overnight, "
                f"max hit rises to {worst_hit_unbuffed} (exceeds unbuffed Auto-Eat {unbuffed['ae_hp']} HP)!"
            )
        if any_armour_break:
            warnings.append(
                f"Armour Break: Intact hit ({worst_hit_intact}) >= Armour ({buffed['armour']}), breaking Armour so follow-up hits deal {worst_hit}!"
            )
        if res_tri < 0:
            warnings.append(
                f"Combat Triangle disadvantage ({DB.label(player_style, 'CombatStyle')} vs {DB.label(e_style, 'CombatStyle')}: {res_tri:+.0%} Resistance)."
            )
        if len(weapon_styles) > 1:
            warnings.append(
                f"Equipped weapon supports multiple styles ({', '.join(DB.label(s, 'CombatStyle') for s in weapon_styles)}); modeled as {DB.label(player_style, 'CombatStyle')}."
            )
        warnings.extend(special_notes)

        enemy_reports.append(
            {
                "enemy_id": eid,
                "name": DB.label(eid, "Enemy"),
                "combat_style": DB.label(e_style, "CombatStyle"),
                "damage_type": DB.label(e_dmg_type, "DamageType"),
                "unmitigated_max_hit": e_base_max,
                "worst_attack": worst_atk_name,
                "max_hit_intact_armour": worst_hit_intact,
                "breaks_player_armour": any_armour_break,
                "effective_max_hit": worst_hit,
                "unbuffed_max_hit": worst_hit_unbuffed,
                "safe_against_oneshot": safe,
                "safe_if_prayers_or_potions_expire": safe_unbuffed,
                "hp_safety_margin": buffed["ae_hp"] - worst_hit,
                "worst_case_food_hours": min_food_hours,
                "warnings": warnings,
            }
        )

    all_safe = bool(enemy_reports) and all(e["safe_against_oneshot"] for e in enemy_reports)
    all_safe_unbuffed = bool(enemy_reports) and all(e["safe_if_prayers_or_potions_expire"] for e in enemy_reports)
    min_hours_any = min((e["worst_case_food_hours"] for e in enemy_reports), default=0.0)
    return {
        "target": {"kind": target_kind, "id": target_id, "name": DB.label(target_id, target_kind)},
        "afk_verdict": {
            "safe_from_oneshot": all_safe,
            "safe_if_prayers_or_potions_expire": all_safe_unbuffed,
            "has_unmodeled_status_or_passive_effects": any_status_or_passive,
            "overnight_8h_food_safe": all_safe and all_safe_unbuffed and min_hours_any >= 8.0 and not any_status_or_passive,
            "worst_effective_max_hit": max((e["effective_max_hit"] for e in enemy_reports), default=0),
            "worst_unbuffed_max_hit": max((e["unbuffed_max_hit"] for e in enemy_reports), default=0),
            "auto_eat_threshold_hp": buffed["ae_hp"],
            "worst_case_food_hours": min_hours_any,
            "hardcore_note": (
                "Models direct/special hit formulas, Protection Ratings, Combat Triangle, and Armour Break. "
                "Status effects (Stun/Freeze bonus damage, Burn/Bleed/Poison DoTs) and enemy passives are listed "
                "in warnings—always verify in-game on Hardcore."
            ),
        },
        "player_defense": {
            "combat_style": DB.label(player_style, "CombatStyle"),
            "current_hp": data["combat"].get("current_hp"),
            "max_hp": buffed["max_hp"],
            "auto_eat_threshold_percent": round(buffed["ae_threshold"] * 100.0, 1),
            "auto_eat_threshold_hp": buffed["ae_hp"],
            "unbuffed_auto_eat_threshold_hp": unbuffed["ae_hp"],
            "armour": buffed["armour"],
            "selected_food": data["combat"].get("selected_food"),
            "food_quantity": food_qty,
            "heal_per_food": buffed["heal_per_food"],
            "total_healing_in_bank": food_qty * buffed["heal_per_food"],
        },
        "enemies": enemy_reports,
    }


def search_game_data(query: str, category: str = "", limit: int = 25) -> dict[str, Any]:
    """Read-only multi-word search over Melvor Idle 2's static database (items, slots, capabilities, recipes, skills, enemies, quests, shop upgrades). Matches tokens across names, IDs, slots/bonuses, and attaches crafting/shop sources to Item hits and skill names to Recipe hits."""
    DB.ensure_loaded(required=True)
    tokens = [t for t in query.strip().lower().split() if t]
    cat_filter = category.strip().lower()
    cap = max(1, min(limit, 100))
    scored: list[tuple[int, dict[str, Any]]] = []
    for cat, reg in DB.registries.items():
        if cat_filter and cat.lower() != cat_filter:
            continue
        for full_id, obj in reg.items():
            blob = DB.search_blobs.get((cat, full_id), "")
            if tokens and not all(tok in blob for tok in tokens):
                continue
            name = DB.names.get((cat, full_id), "")
            header_text = f"{full_id} {name}".lower()
            score = sum(2 if tok in header_text else 1 for tok in tokens)
            if cat == "Item":
                score += 1
            entry: dict[str, Any] = {"id": full_id, "category": cat, "name": name}
            if skill := DB.recipe_skill.get(full_id):
                entry["skill"] = skill
            if cat == "Item" and full_id in DB.item_sources:
                entry["sources"] = DB.item_sources[full_id]
            entry["data"] = obj
            scored.append((score, entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    results = [entry for _, entry in scored[:cap]]
    return {
        "query": query,
        "category_filter": category or None,
        "total_matches": len(scored),
        "available_categories": sorted(DB.registries.keys()) if not results else None,
        "results": results,
    }
