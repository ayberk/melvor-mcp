# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import bisect
import hashlib
import math
import os
import struct
import time
import uuid
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import brotli

from melvor_mcp.db import (
    DB,
    _auto_backup_interval_sec,
    _cfg_ids,
    _redact_path,
    _technique_xp_for_level,
    _user_data_dir,
    backup_dir,
    xp_to_level,
)

MAX_AUTO_BACKUPS = 200

QUEST_STATES = {0: "Unstarted", 1: "InProgress", 2: "Completed", 3: "Claimed"}
QUEST_STEP_STATES = {0: "Inactive", 1: "Active", 2: "Complete"}
FARMING_PLOT_STATES = {
    0: "Locked",
    1: "Empty",
    2: "Growing",
    3: "Grown",
    4: "Regrowing",
    5: "ProvidingBonus",
}
TICKS_PER_SEC = 60.0


# --- Binary SaveReader (exact match to GamesByMalcs.Melvor2.Saves.SaveReader) ---
class BinReader:
    __slots__ = ("buf", "pos")

    def __init__(self, data: bytes | memoryview) -> None:
        self.buf = memoryview(data)
        self.pos = 0

    def _unpack(self, fmt: str, size: int) -> Any:
        v = struct.unpack_from(fmt, self.buf, self.pos)[0]
        self.pos += size
        return v

    def read_bytes(self, n: int) -> memoryview:
        if n < 0 or self.pos + n > len(self.buf):
            raise EOFError("Unexpected EOF in SaveReader")
        out = self.buf[self.pos : self.pos + n]
        self.pos += n
        return out

    def read_bool(self) -> bool:
        return self._unpack("<?", 1)

    def read_i32(self) -> int:
        return self._unpack("<i", 4)

    def read_i64(self) -> int:
        return self._unpack("<q", 8)

    def read_f64(self) -> float:
        return self._unpack("<d", 8)

    def read_str(self) -> str:
        res = 0
        shift = 0
        while True:
            if shift > 35:
                raise ValueError("Invalid 7-bit string length in SaveReader")
            b = self.buf[self.pos]
            self.pos += 1
            res |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                break
            shift += 7
        return bytes(self.read_bytes(res)).decode("utf-8", "replace")

    def read_region(self) -> BinReader:
        n = self.read_i32()
        return BinReader(self.read_bytes(n))


def decompress_save(data: bytes) -> bytes:
    # Melvor's LocalSaveSource calls MemoryStream.ToArray() before BrotliStream.Dispose(),
    # omitting the trailing ISLAST bit; streaming Decompressor handles this cleanly.
    dec = brotli.Decompressor()
    chunks = [dec.process(data)]
    while extra := dec.process(b""):
        chunks.append(extra)
    return b"".join(chunks)


def find_save_files() -> list[Path]:
    root = _user_data_dir() / "steam"
    if not root.exists():
        return []
    saves = sorted(root.glob("*/saves/save_*.sav"), key=lambda p: p.stat().st_mtime, reverse=True)
    return saves or sorted(root.glob("*/saves/save_*.bak"), key=lambda p: p.stat().st_mtime, reverse=True)


def backup_save_bytes(save_path: Path, raw_compressed: bytes, *, tag: str = "auto") -> Path | None:
    is_auto = tag == "auto"
    interval = _auto_backup_interval_sec()
    if is_auto and interval <= 0:
        return None
    target_dir = backup_dir() / ("auto" if is_auto else "manual")
    target_dir.mkdir(parents=True, exist_ok=True)
    sha8 = hashlib.sha256(raw_compressed).hexdigest()[:8]
    stem = save_path.stem.removeprefix("save_")
    slot_existing = sorted(target_dir.glob(f"{stem}_*.sav"), key=lambda p: p.stat().st_mtime, reverse=True)
    if is_auto and slot_existing:
        newest = slot_existing[0]
        if newest.stem.endswith(f"_{sha8}") or time.time() - newest.stat().st_mtime < interval:
            return None
    if tag == "pre_action" and slot_existing and slot_existing[0].stem.endswith(f"_{sha8}"):
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"_{tag}" if not is_auto and tag != "manual" else ""
    dest = target_dir / f"{stem}_{stamp}{suffix}_{sha8}.sav"
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(raw_compressed)
    os.replace(tmp, dest)
    if is_auto:
        all_existing = sorted(target_dir.glob("*.sav"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in all_existing[MAX_AUTO_BACKUPS:]:
            old.unlink(missing_ok=True)
    return dest


def backup_saves_now(label: str = "manual") -> dict[str, Any]:
    """Create an immediate snapshot backup of all local Melvor Idle 2 `.sav` files into the melvor-mcp backup directory."""
    saves = find_save_files()
    created: list[str] = []
    safe_label = "".join(c for c in label if c.isalnum() or c in ("-", "_"))[:32] or "manual"
    for s in saves:
        if out := backup_save_bytes(s, s.read_bytes(), tag=safe_label):
            created.append(_redact_path(out))
    return {"backed_up_count": len(created), "files": created, "backup_root": _redact_path(backup_dir())}


def list_save_backups(limit: int = 30) -> dict[str, Any]:
    """List local save backups managed by melvor-mcp."""
    bdir = backup_dir()
    if not bdir.exists():
        return {"backup_root": _redact_path(bdir), "backups": []}
    files = sorted(bdir.rglob("*.sav"), key=lambda p: p.stat().st_mtime, reverse=True)
    return {
        "backup_root": _redact_path(bdir),
        "total_sav_backups": len(files),
        "backups": [
            {
                "path": p.relative_to(bdir).as_posix(),
                "size_bytes": p.stat().st_size,
                "modified": datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat(),
            }
            for p in files[: max(1, min(limit, 200))]
        ],
    }


# --- Component Decoders ---
def _dotnet_binary_to_iso(dt_bin: int) -> str:
    ticks = dt_bin & 0x3FFFFFFFFFFFFFFF
    return (datetime(1, 1, 1, tzinfo=UTC) + timedelta(microseconds=ticks / 10)).isoformat()


def _parse_toolbelt(cr: BinReader) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for _ in range(cr.read_i32()):
        slot_id = cr.read_str()
        sr = cr.read_region()
        qty = sr.read_i32()
        if sr.read_bool():
            item_id = sr.read_str()
            items.append({"slot": DB.label(slot_id), "item_id": item_id, "name": DB.label(item_id), "quantity": qty})
    return items


def _read_eq_list(r: BinReader, *, with_slot_id: bool = False) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for _ in range(r.read_i32()):
        slot_id = r.read_str()
        sr = r.read_region()
        qty, occupied = sr.read_i32(), sr.read_bool()
        if sr.read_bool():
            item_id = sr.read_str()
            if not occupied:
                entry: dict[str, Any] = {"slot": DB.label(slot_id)}
                if with_slot_id:
                    entry["slot_id"] = slot_id
                entry.update({"item_id": item_id, "name": DB.label(item_id), "quantity": qty})
                items.append(entry)
    return items


def _parse_equipment_slots(cr: BinReader) -> dict[str, Any]:
    equipped = _read_eq_list(cr, with_slot_id=True)
    loadouts: dict[str, list[dict[str, Any]]] = {}
    for _ in range(cr.read_i32()):
        lslot_id = cr.read_str()
        if l_items := _read_eq_list(cr.read_region()):
            loadouts[DB.label(lslot_id)] = l_items
    return {"equipped": equipped, "other_loadouts": loadouts}


def _format_costs(costs: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(costs, dict):
        return None
    items = [
        {"item_id": i["Item"], "name": DB.label(i["Item"], "Item"), "quantity": i.get("Quantity", 1)}
        for i in (costs.get("Items") or [])
        if isinstance(i, dict) and isinstance(i.get("Item"), str)
    ]
    currencies = [
        {"currency_id": c["Currency"], "name": DB.label(c["Currency"]), "quantity": c.get("Quantity", 0)}
        for c in [*(costs.get("Currencies") or ()), *(costs.get("Currency") or ())]
        if isinstance(c, dict) and isinstance(c.get("Currency"), str)
    ]
    return {"items": items, "currencies": currencies} if (items or currencies) else None


def _format_goal(gid: str, gdef: dict[str, Any], prog: float, done: bool, active: bool) -> dict[str, Any]:
    raw_data = gdef.get("Data")
    gdata: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    max_prog = gdata.get("MaxProgress")
    details: dict[str, Any] = {}
    for k, v in gdata.items():
        if k in ("Id", "MaxProgress", "Conditions") or v is None:
            continue
        if isinstance(v, str):
            details[k] = {"id": v, "name": DB.label(v)} if ":" in v else v
        elif isinstance(v, dict) and isinstance(ent := v.get("Entity"), str):
            details[k] = DB.label(ent)
        else:
            details[k] = v
    out: dict[str, Any] = {
        "goal_id": gid,
        "type": str(gdef.get("Type", "")).split(":", 1)[-1] or None,
        "progress": round(prog, 2),
        "max_progress": max_prog,
        "complete": done,
        "active": active,
    }
    if details:
        out["details"] = details
    return out


def _summarize_bonuses(bonuses: Any) -> list[dict[str, Any]]:
    if not isinstance(bonuses, dict):
        return []
    out: list[dict[str, Any]] = []
    for g in bonuses.get("Global") or []:
        if isinstance(g, dict):
            out.append({"scope": "global", "stat": g.get("StatGroup"), "value": g.get("Value")})
    for c in bonuses.get("Component") or []:
        if not isinstance(c, dict):
            continue
        stat_name = (c.get("Stat") or {}).get("Name") if isinstance(c.get("Stat"), dict) else c.get("Stat")
        lctx = c.get("LocalContext") if isinstance(c.get("LocalContext"), dict) else {}
        ent = ((lctx.get("Component") or {}).get("Entity") or "") if isinstance(lctx.get("Component"), dict) else ""
        ctx_tags = {
            k: DB.label(v)
            for k, v in lctx.items()
            if k != "Component" and isinstance(v, str) and v
        }
        entry: dict[str, Any] = {"stat": stat_name, "value": c.get("Value")}
        if ent:
            entry["entity"] = DB.label(ent)
        if ctx_tags:
            entry["context"] = ctx_tags
        out.append(entry)
    return out


def _read_tick_timer(r: BinReader) -> dict[str, Any]:
    _auto, state, wait_t, left_t = r.read_bool(), r.read_i32(), r.read_i32(), r.read_i32()
    return {
        "running": state == 2,
        "seconds_remaining": round(max(0, left_t) / TICKS_PER_SEC, 1),
        "total_seconds": round(max(1, wait_t) / TICKS_PER_SEC, 1),
    }


def _read_queued_timer(r: BinReader, cur_tick: int) -> dict[str, Any]:
    _auto, state, wait_t, sched_t, paused_t = r.read_bool(), r.read_i32(), r.read_i32(), r.read_i64(), r.read_i32()
    left_t = paused_t if state == 1 else (max(0, int(sched_t - cur_tick)) if state == 2 else 0)
    return {
        "running": state == 2,
        "seconds_remaining": round(left_t / TICKS_PER_SEC, 1),
        "total_seconds": round(max(1, wait_t) / TICKS_PER_SEC, 1),
        "progress_percent": round((1.0 - left_t / max(1, wait_t)) * 100.0, 1) if state != 0 else 0.0,
    }


def _parse_farming_passive(fpr: BinReader) -> dict[str, Any]:
    sel_cat = fpr.read_str() if fpr.read_bool() else None
    cur_tick = fpr.read_i64()
    plot_reg = DB.registries.get("FarmingPlot", {})
    plots: list[dict[str, Any]] = []
    for _ in range(fpr.read_i32()):
        plot_id = fpr.read_str()
        pr = fpr.read_region()
        watered = pr.read_bool()
        auto_plant, auto_harvest, auto_compost, auto_water = (
            pr.read_bool(),
            pr.read_bool(),
            pr.read_bool(),
            pr.read_bool(),
        )
        sel_rec = pr.read_str() if pr.read_bool() else None
        sel_comp = pr.read_str() if pr.read_bool() else None
        cur_comp = pr.read_str() if pr.read_bool() else None
        kind = pr.read_i32()
        state_name = FARMING_PLOT_STATES.get(kind, str(kind))
        p_obj = plot_reg.get(plot_id, {})
        p_cat = p_obj.get("Category")
        entry: dict[str, Any] = {
            "plot_id": plot_id,
            "name": DB.label(plot_id, "FarmingPlot"),
            "category": DB.label(p_cat, "FarmingCategory") if isinstance(p_cat, str) else None,
            "state": state_name,
            "watered": watered,
            "compost": DB.label(cur_comp, "Item") if cur_comp else None,
            "selected_recipe": DB.label(sel_rec, "FarmingRecipe") if sel_rec else None,
            "selected_compost": DB.label(sel_comp, "Item") if sel_comp else None,
            "automation": {
                "plant": auto_plant,
                "harvest": auto_harvest,
                "compost": auto_compost,
                "water": auto_water,
            },
        }
        if kind in (2, 3, 4, 5):
            entry["planted_crop"] = DB.label(pr.read_str(), "FarmingRecipe")
            if kind == 3:
                prod_qty, prod_item = pr.read_i32(), pr.read_str()
                entry["ready_harvest"] = {"item_id": prod_item, "name": DB.label(prod_item, "Item"), "quantity": prod_qty}
            else:
                entry["timer"] = _read_queued_timer(pr, cur_tick)
            if kind in (3, 4):
                entry["regrows_remaining"] = pr.read_i32()
        plots.append(entry)
    return {
        "selected_category": DB.label(sel_cat, "FarmingCategory") if sel_cat else None,
        "counts": dict(Counter(p["state"] for p in plots)),
        "plots": plots,
    }


def _parse_ranching_passive(rpr: BinReader) -> dict[str, Any]:
    timers = {
        "maintenance": _read_tick_timer(rpr),
        "food_consumption": _read_tick_timer(rpr),
        "product": _read_tick_timer(rpr),
        "treat": _read_tick_timer(rpr),
    }
    rpr.read_bytes(9)
    cur_tick = rpr.read_i64()
    enc_reg = DB.registries.get("RanchingEnclosure", {})
    lands: list[dict[str, Any]] = []
    for _ in range(rpr.read_i32()):
        land_id = rpr.read_str()
        lr = rpr.read_region()
        purchased = lr.read_bool()
        land_entry: dict[str, Any] = {
            "land_id": land_id,
            "name": DB.label(land_id, "RanchingLand"),
            "purchased": purchased,
            "enclosure": None,
        }
        if lr.read_bool():
            enc_id = lr.read_str()
            enr = lr.read_region()
            breed_timer = _read_queued_timer(enr, cur_tick)
            maint = round(enr.read_f64(), 4)
            animals: list[dict[str, Any]] = []
            for _ in range(enr.read_i32()):
                anim_id = enr.read_str()
                ar = enr.read_region()
                sick = ar.read_bool()
                hunger = round(max(0.0, ar.read_f64()), 3)
                safety = round(max(0.0, ar.read_f64()), 3)
                satisfaction = round(ar.read_f64(), 3)
                wants_pets = ar.read_bool()
                pet_cnt = ar.read_i32()
                var_id = ar.read_str()
                treats_fed: dict[str, bool] = {}
                for _ in range(ar.read_i32()):
                    fed = ar.read_bool()
                    t_item = ar.read_str()
                    treats_fed[DB.label(t_item, "Item")] = fed
                life_min, var_min, pet_min = ar.read_f64(), ar.read_f64(), ar.read_f64()
                animals.append(
                    {
                        "animal_id": anim_id,
                        "name": DB.label(anim_id, "RanchingAnimal"),
                        "variant": DB.label(var_id, "RanchingAnimalVariant"),
                        "sick": sick,
                        "hunger": hunger,
                        "safety": safety,
                        "satisfaction": satisfaction,
                        "wants_pets": wants_pets,
                        "pet_count": pet_cnt,
                        "lifespan_minutes_left": round(life_min, 1),
                        "growth_minutes_left": round(var_min, 1),
                        "pet_cooldown_minutes": round(pet_min, 1),
                        "treats_fed": treats_fed,
                    }
                )
            auto_buy = [DB.label(enr.read_str(), "RanchingAnimal") for _ in range(enr.read_i32())]
            _read_queued_timer(enr, cur_tick)
            upgrades = [DB.label(enr.read_str(), "RanchingEnclosureUpgrade") for _ in range(enr.read_i32())]
            enc_obj = enc_reg.get(enc_id, {})
            needs_attn = bool(animals) and (
                maint <= 0.75
                or any(a["sick"] or a["wants_pets"] or a["hunger"] <= 0.75 or a["satisfaction"] <= 0.75 for a in animals)
            )
            land_entry["enclosure"] = {
                "enclosure_id": enc_id,
                "name": DB.label(enc_id, "RanchingEnclosure"),
                "animal_limit": enc_obj.get("AnimalLimit"),
                "maintenance": maint,
                "requires_attention": needs_attn,
                "breed_timer": breed_timer,
                "auto_buy_animals": auto_buy,
                "upgrades": upgrades,
                "animals": animals,
            }
        lands.append(land_entry)
    return {"timers": timers, "lands": lands}


def _load_raw_save(path: Path) -> tuple[Path, bytes, bytes]:
    try:
        comp = path.read_bytes()
        return path, comp, decompress_save(comp)
    except (OSError, brotli.error, EOFError, ValueError) as primary_exc:
        # Fallback to sibling .bak if Melvor was mid-atomic-rename during its 10s autosave
        bak = path.with_suffix(".bak")
        if bak == path or not bak.exists():
            raise ValueError(f"Failed to read save file {_redact_path(path)}: {primary_exc}") from primary_exc
        comp = bak.read_bytes()
        return bak, comp, decompress_save(comp)


def _read_save_header(r: BinReader) -> dict[str, Any]:
    ver = r.read_i32()
    uid = str(uuid.UUID(bytes_le=bytes(r.read_bytes(16))))
    char_name = r.read_str()
    gamemode = r.read_str()
    ts_iso = _dotnet_binary_to_iso(r.read_i64())
    active_entity = r.read_str()
    _ = r.read_str()
    active_action = r.read_str()
    _ = r.read_str()
    total_level = r.read_i32()
    gp = r.read_i64()
    slayer_coins = r.read_i64()
    is_demo = r.read_bool() if ver >= 24 else False
    return {
        "save_version": ver,
        "uuid": uid,
        "character_name": char_name,
        "gamemode": gamemode,
        "timestamp": ts_iso,
        "active_skill": active_entity,
        "active_action": active_action,
        "total_level": total_level,
        "gp": gp,
        "slayer_coins": slayer_coins,
        "is_demo": is_demo,
    }


def _list_save_headers(candidates: list[Path]) -> list[tuple[Path, dict[str, Any]]]:
    out: list[tuple[Path, dict[str, Any]]] = []
    for cand in candidates:
        try:
            resolved_p, _comp, raw = _load_raw_save(cand)
            out.append((resolved_p, _read_save_header(BinReader(raw))))
        except (OSError, brotli.error, EOFError, ValueError, struct.error, IndexError):
            continue
    return out


def parse_save(save_id: str = "") -> dict[str, Any]:
    DB.ensure_loaded()
    candidates = find_save_files()
    if not candidates:
        raise FileNotFoundError(f"No Melvor Idle 2 save files found under {_redact_path(_user_data_dir())}")
    q = save_id.strip().lower()
    if not q:
        path = candidates[0]
    else:
        matched_path = next((p for p in candidates if q in p.name.lower()), None)
        if matched_path is None:
            headers = _list_save_headers(candidates)
            matched_path = next(
                (
                    p
                    for p, h in headers
                    if q in h["character_name"].lower()
                    or q in h["gamemode"].lower()
                    or q in DB.label(h["gamemode"]).lower()
                    or q in h["uuid"].lower()
                ),
                None,
            )
            if matched_path is None:
                avail = [f"{p.stem} ({h['character_name']} - {DB.label(h['gamemode'])})" for p, h in headers]
                raise ValueError(f"No save matching {save_id!r}. Available saves: {avail or [p.name for p in candidates]}")
        path = matched_path
    path, comp, raw = _load_raw_save(path)
    auto_backup_path = backup_save_bytes(path, comp, tag="auto")
    r = BinReader(raw)
    header = _read_save_header(r)
    ver = int(header["save_version"])

    decode_warnings: list[str] = []
    if not DB.registries:
        decode_warnings.append(
            f"Melvor2.pck not found at {_redact_path(DB.pck_path)}; using raw IDs and 0 GP sell values."
        )

    @contextmanager
    def _guard(scope: str) -> Generator[None]:
        try:
            yield
        except (EOFError, struct.error, ValueError, IndexError) as exc:
            decode_warnings.append(f"{scope} (save v{ver}): {exc}")

    skills: dict[str, dict[str, Any]] = {}
    currencies: list[dict[str, Any]] = []
    bank_tabs: list[dict[str, Any]] = []
    combat: dict[str, Any] = {}
    quests: list[dict[str, Any]] = []
    shop_upgrades: list[dict[str, Any]] = []
    slayer_tasks: list[dict[str, Any]] = []
    farming: dict[str, Any] = {}
    ranching: dict[str, Any] = {}
    astrology: dict[str, Any] = {}
    agility: dict[str, Any] = {}
    simple_stats: dict[str, float] = {}
    item_stats: dict[str, dict[str, float]] = {}
    unlocked_pet_ids: set[str] = set()
    raw_mastery: dict[str, tuple[str | None, dict[str, dict[str, Any]]]] = {}

    ent_count = r.read_i32()
    for _ in range(ent_count):
        ent_id = r.read_str()
        er = r.read_region()
        short_ent = ent_id.split(":", 1)[-1]
        comp_map: dict[str, BinReader] = {}
        for _ in range(er.read_i32()):
            cid = er.read_str()
            comp_map[cid] = er.read_region()

        if "Statistics" in comp_map:
            with _guard(f"{ent_id}/Statistics"):
                sr_stat = comp_map["Statistics"]
                for _ in range(sr_stat.read_i32()):
                    st_id = sr_stat.read_str()
                    simple_stats[st_id] = sr_stat.read_region().read_f64()
                for _ in range(sr_stat.read_i32()):
                    st_id = sr_stat.read_str()
                    ir_stat = sr_stat.read_region()
                    bucket = item_stats.setdefault(st_id, {})
                    for _ in range(ir_stat.read_i32()):
                        val = ir_stat.read_f64()
                        bucket[ir_stat.read_str()] = val

        if "MasteryGuild" in comp_map:
            with _guard(f"{ent_id}/MasteryGuild"):
                mgr = comp_map["MasteryGuild"]
                sel_cat = mgr.read_str() if mgr.read_bool() else None
                mg_tasks: dict[str, dict[str, Any]] = {}
                for _ in range(mgr.read_i32()):
                    tid = mgr.read_str()
                    tr_mg = mgr.read_region()
                    if tr_mg.read_bool():
                        gid = tr_mg.read_str()
                        gr_mg = tr_mg.read_region()
                        g_prog, g_done, _g_act = gr_mg.read_f64(), gr_mg.read_bool(), gr_mg.read_bool()
                    else:
                        gid, g_prog, g_done = "0", 0.0, False
                    mg_tasks[tid] = {"goal_id": gid, "progress": g_prog, "goal_done": g_done, "trig_met": tr_mg.read_bool()}
                raw_mastery[ent_id] = (sel_cat, mg_tasks)

        if "Experience" in comp_map:
            with _guard(f"{ent_id}/Experience"):
                xr = comp_map["Experience"]
                xp = max(0.0, xr.read_f64())
                lvl, to_next, pct = xp_to_level(xp)
                skill_info: dict[str, Any] = {
                    "entity_id": ent_id,
                    "name": DB.label(ent_id),
                    "level": lvl,
                    "xp": round(xp, 2),
                    "xp_to_next_level": to_next,
                    "progress_percent": pct,
                }
                if "Toolbelt" in comp_map:
                    with _guard(f"{ent_id}/Toolbelt"):
                        tb = _parse_toolbelt(comp_map["Toolbelt"])
                        if tb:
                            skill_info["toolbelt"] = tb
                if "Pets" in comp_map:
                    with _guard(f"{ent_id}/Pets"):
                        pr = comp_map["Pets"]
                        unlocked_pets: list[str] = []
                        for _ in range(pr.read_i32()):
                            pet_id = pr.read_str()
                            pet_r = pr.read_region()
                            if pet_r.read_bool():
                                unlocked_pet_ids.add(pet_id)
                                unlocked_pets.append(DB.label(pet_id))
                        if unlocked_pets:
                            skill_info["pets"] = unlocked_pets
                skills[short_ent] = skill_info

        if ent_id == "MelvorBase:Bank":
            if "Wallet" in comp_map:
                with _guard("MelvorBase:Bank/Wallet"):
                    wr = comp_map["Wallet"]
                    for _ in range(wr.read_i32()):
                        qty = wr.read_i64()
                        cid = wr.read_str()
                        currencies.append({"id": cid, "name": DB.label(cid), "quantity": qty})
            if "Inventory" in comp_map:
                with _guard("MelvorBase:Bank/Inventory"):
                    ir = comp_map["Inventory"]
                    _default_tab = ir.read_i32()
                    tcount = ir.read_i32()
                    for t_idx in range(tcount):
                        ir.read_bytes(14)
                        scount = ir.read_i32()
                        stacks: list[dict[str, Any]] = []
                        for _ in range(scount):
                            sqty = ir.read_i32()
                            is_ph = ir.read_bool()
                            is_lock = ir.read_bool()
                            item_id = ir.read_str()
                            unit_gp = DB.item_sell_gp(item_id)
                            stacks.append(
                                {
                                    "item_id": item_id,
                                    "name": DB.label(item_id),
                                    "quantity": sqty,
                                    "unit_gp": unit_gp,
                                    "stack_gp": unit_gp * sqty,
                                    "placeholder": is_ph,
                                    "locked": is_lock,
                                }
                            )
                        label = ir.read_str()
                        for _ in range(ir.read_i32()):
                            ir.read_bool()
                            ir.read_bool()
                            ir.read_str()
                        icon_item = ir.read_str() if (ver >= 32 and ir.read_bool()) else None
                        bank_tabs.append(
                            {"tab_index": t_idx, "label": label, "icon_item": icon_item, "items": stacks}
                        )

        elif ent_id == "MelvorBase:Combat":
            if "Player" in comp_map:
                with _guard("MelvorBase:Combat/Player"):
                    plr = comp_map["Player"]
                    gh = plr.read_region()
                    combat["current_hp"] = gh.read_i32()
            if "Equipment" in comp_map:
                with _guard("MelvorBase:Combat/Equipment"):
                    combat.update(_parse_equipment_slots(comp_map["Equipment"]))
            if "Toolbelt" in comp_map:
                with _guard("MelvorBase:Combat/Toolbelt"):
                    combat["toolbelt"] = _parse_toolbelt(comp_map["Toolbelt"])
            if "Food" in comp_map:
                with _guard("MelvorBase:Combat/Food"):
                    fr = comp_map["Food"]
                    food_id = fr.read_str() if fr.read_bool() else None
                    combat["selected_food_id"] = food_id
                    combat["selected_food"] = DB.label(food_id, "Item") if food_id else None
            if "Prayer" in comp_map:
                with _guard("MelvorBase:Combat/Prayer"):
                    pr_c = comp_map["Prayer"]
                    prayer_reg = DB.registries.get("Prayer", {})
                    prayer_slots: list[dict[str, Any]] = []
                    for _ in range(pr_c.read_i32()):
                        pslot_id = pr_c.read_str()
                        psr = pr_c.read_region()
                        sel_p = psr.read_str() if psr.read_bool() else None
                        act_state, act_p = (psr.read_i32(), psr.read_str()) if psr.read_bool() else (0, None)
                        pid = act_p or sel_p
                        if pid:
                            pobj = prayer_reg.get(pid, {})
                            prayer_slots.append(
                                {
                                    "slot": DB.label(pslot_id, "PrayerSlot"),
                                    "prayer_id": pid,
                                    "name": DB.label(pid, "Prayer"),
                                    "active": act_state != 0 and act_p is not None,
                                    "bonuses": _summarize_bonuses(pobj.get("Bonuses")),
                                }
                            )
                    combat["prayers"] = prayer_slots
            if "MagicSpells" in comp_map:
                with _guard("MelvorBase:Combat/MagicSpells"):
                    msr = comp_map["MagicSpells"]
                    sp_id = msr.read_str() if msr.read_bool() else None
                    imb_id = msr.read_str() if msr.read_bool() else None
                    book_id = msr.read_str() if msr.read_bool() else None
                    act_imb_id = msr.read_str() if msr.read_bool() else None
                    combat["magic"] = {
                        "spellbook": DB.label(book_id, "SpellBook") if book_id else None,
                        "selected_spell_id": sp_id,
                        "selected_spell": DB.label(sp_id, "MagicSpell") if sp_id else None,
                        "selected_imbuement": DB.label(imb_id, "Imbuement") if imb_id else None,
                        "active_imbuement_id": act_imb_id,
                        "active_imbuement": DB.label(act_imb_id, "Imbuement") if act_imb_id else None,
                    }

        elif ent_id == "MelvorBase:Slayer" and "Tasks" in comp_map:
            with _guard("MelvorBase:Slayer/Tasks"):
                tr = comp_map["Tasks"]
                for _ in range(tr.read_i32()):
                    master_id = tr.read_str()
                    mr = tr.read_region()
                    enemy_id = mr.read_str() if mr.read_bool() else None
                    t_len = mr.read_i32()
                    t_prog = mr.read_i32()
                    ext = mr.read_bool()
                    auto = mr.read_bool()
                    if enemy_id:
                        slayer_tasks.append(
                            {
                                "master": DB.label(master_id),
                                "enemy_id": enemy_id,
                                "enemy": DB.label(enemy_id),
                                "progress": t_prog,
                                "length": t_len,
                                "remaining": max(0, t_len - t_prog),
                                "extended": ext,
                                "auto_slayer": auto,
                            }
                        )

        elif ent_id == "MelvorBase:Quests" and "Quests" in comp_map:
            with _guard("MelvorBase:Quests/Quests"):
                qr = comp_map["Quests"]
                quest_reg = DB.registries.get("Quest", {})
                for _ in range(qr.read_i32()):
                    qid = qr.read_str()
                    aq = qr.read_region()
                    state_num = aq.read_i32()
                    q_state = QUEST_STATES.get(state_num, str(state_num))
                    step_cnt = aq.read_i32()
                    qobj = quest_reg.get(qid, {})
                    step_defs = {str(s.get("Id")): s for s in (qobj.get("Steps") or []) if isinstance(s, dict)}
                    decoded_steps: list[dict[str, Any]] = []
                    for _ in range(step_cnt):
                        sid = aq.read_str()
                        sr = aq.read_region()
                        sdef = step_defs.get(sid, {})
                        task_defs = {str(t.get("Id")): t for t in (sdef.get("TasksInOrder") or []) if isinstance(t, dict)}
                        decoded_tasks: list[dict[str, Any]] = []
                        for _ in range(sr.read_i32()):
                            tid = sr.read_str()
                            tr_reg = sr.read_region()
                            tdef = task_defs.get(tid, {})
                            goal_defs = {
                                str((g.get("Data") or {}).get("Id", idx)): g
                                for idx, g in enumerate(tdef.get("Goals") or [])
                                if isinstance(g, dict)
                            }
                            goals: list[dict[str, Any]] = []
                            for _ in range(tr_reg.read_i32()):
                                gid = tr_reg.read_str()
                                gr = tr_reg.read_region()
                                g_prog, g_done, g_act = gr.read_f64(), gr.read_bool(), gr.read_bool()
                                goals.append(_format_goal(gid, goal_defs.get(gid, {}), g_prog, g_done, g_act))
                            t_vis = tr_reg.read_bool()
                            costs_met = tr_reg.read_bool()
                            cond_ok = tr_reg.read_bool() if ver >= 29 else True
                            t_state = QUEST_STEP_STATES.get(tr_reg.read_i32(), "Unknown")
                            t_entry: dict[str, Any] = {
                                "task_id": tid,
                                "state": t_state,
                                "visible": t_vis,
                                "costs_met": costs_met,
                                "conditions_confirmed": cond_ok,
                                "goals": goals,
                            }
                            if t_costs := _format_costs(tdef.get("Costs")):
                                t_entry["costs"] = t_costs
                            if tdef.get("ConditionGoals"):
                                t_entry["condition_goals"] = tdef["ConditionGoals"]
                            decoded_tasks.append(t_entry)
                        s_vis = sr.read_bool()
                        s_state = QUEST_STEP_STATES.get(sr.read_i32(), "Unknown")
                        decoded_steps.append(
                            {
                                "step_id": sid,
                                "description": DB.tr(str(sdef.get("Description") or "")),
                                "state": s_state,
                                "visible": s_vis,
                                "tasks": decoded_tasks,
                            }
                        )
                    completed_steps = sum(1 for s in decoded_steps if s["state"] == "Complete")
                    cur_step = next((s for s in decoded_steps if s["state"] == "Active"), None) or next(
                        (s for s in decoded_steps if s["state"] != "Complete"), None
                    )
                    quests.append(
                        {
                            "quest_id": qid,
                            "name": DB.label(qid, "Quest"),
                            "category": DB.label(str(qobj.get("Category", ""))) if qobj.get("Category") else None,
                            "state": q_state,
                            "completed_steps": completed_steps,
                            "step_count": step_cnt or len(step_defs),
                            "current_step": cur_step if q_state == "InProgress" else None,
                            "rewards": _format_costs(qobj.get("Rewards")),
                            "steps": decoded_steps,
                        }
                    )

        elif ent_id == "MelvorBase:Shop" and "Shop" in comp_map:
            with _guard("MelvorBase:Shop/Shop"):
                shr = comp_map["Shop"]
                shr.read_bytes(11)
                for _ in range(shr.read_i32()):
                    cnt = shr.read_i32()
                    pid = shr.read_str()
                    shop_upgrades.append({"purchase_id": pid, "name": DB.label(pid), "purchased": cnt})

        elif ent_id == "MelvorBase:Farming" and "Passive" in comp_map:
            with _guard("MelvorBase:Farming/Passive"):
                farming = _parse_farming_passive(comp_map["Passive"])

        elif ent_id == "MelvorBase:Ranching" and "Passive" in comp_map:
            with _guard("MelvorBase:Ranching/Passive"):
                ranching = _parse_ranching_passive(comp_map["Passive"])

        if ent_id == "MelvorBase:Astrology" and "Action" in comp_map:
            with _guard("MelvorBase:Astrology/Action"):
                asr = comp_map["Action"]
                a_started = asr.read_bool()
                _read_tick_timer(asr)
                asr.read_bool()
                asr.read_bool()
                node_reg = DB.registries.get("AstrologyNode", {})
                constellations: list[dict[str, Any]] = []
                for _ in range(asr.read_i32()):
                    cid_ast = asr.read_str()
                    cr_ast = asr.read_region()
                    know = round(cr_ast.read_f64(), 2)
                    minors = [cr_ast.read_str() for _ in range(cr_ast.read_i32())]
                    majors = [cr_ast.read_str() for _ in range(cr_ast.read_i32())]
                    constellations.append(
                        {
                            "constellation_id": cid_ast,
                            "name": DB.label(cid_ast, "AstrologyConstellation"),
                            "knowledge": know,
                            "minor_nodes_unlocked": len(minors),
                            "major_nodes_unlocked": len(majors),
                            "unlocked_nodes": [
                                {
                                    "node_id": nid,
                                    "name": DB.label(nid, "AstrologyNode"),
                                    "type": (node_reg.get(nid) or {}).get("NodeType"),
                                    "bonuses": _summarize_bonuses((node_reg.get(nid) or {}).get("Bonuses")),
                                }
                                for nid in [*minors, *majors]
                            ],
                        }
                    )
                sel_const = asr.read_str() if asr.read_bool() else None
                stud_const = asr.read_str() if asr.read_bool() else None
                astrology = {
                    "studying": DB.label(stud_const, "AstrologyConstellation") if (a_started and stud_const) else None,
                    "selected_constellation": DB.label(sel_const, "AstrologyConstellation") if sel_const else None,
                    "constellations": constellations,
                }
                if "Astrology" in skills:
                    skills["Astrology"]["astrology_summary"] = {
                        "studying": astrology["studying"],
                        "minor_nodes_unlocked": sum(c["minor_nodes_unlocked"] for c in constellations),
                        "major_nodes_unlocked": sum(c["major_nodes_unlocked"] for c in constellations),
                    }

        if ent_id == "MelvorBase:Agility":
            tech_reg = DB.registries.get("AgilityTechnique", {})
            techniques: list[dict[str, Any]] = []
            if "Techniques" in comp_map:
                with _guard("MelvorBase:Agility/Techniques"):
                    tkr = comp_map["Techniques"]
                    for _ in range(tkr.read_i32()):
                        tech_id = tkr.read_str()
                        txr = tkr.read_region()
                        txp = max(0.0, txr.read_f64())
                        cap = int((tech_reg.get(tech_id) or {}).get("LevelCap", 99))
                        techniques.append(
                            {
                                "technique_id": tech_id,
                                "name": DB.label(tech_id, "AgilityTechnique"),
                                "level": max(1, bisect.bisect_right(range(cap + 1), txp, 1, key=_technique_xp_for_level) - 1),
                                "level_cap": cap,
                                "xp": round(txp, 2),
                            }
                        )
            ag_act: dict[str, Any] = {"techniques": techniques}
            if "Action" in comp_map:
                with _guard("MelvorBase:Agility/Action"):
                    agr = comp_map["Action"]
                    ag_started = agr.read_bool()
                    sel_loc = agr.read_str() if agr.read_bool() else None
                    cur_course = None
                    cur_path = None
                    if agr.read_bool():
                        cur_course = agr.read_str()
                        if agr.read_bool():
                            cur_path = agr.read_str()
                    ag_act.update(
                        {
                            "running": ag_started,
                            "selected_location": DB.label(sel_loc, "AgilityLocation") if sel_loc else None,
                            "current_course": DB.label(cur_course, "AgilityCourse") if cur_course else None,
                            "current_path": DB.label(cur_path, "AgilityCoursePath") if cur_path else None,
                        }
                    )
            agility = ag_act
            if "Agility" in skills:
                skills["Agility"]["agility_summary"] = ag_act

    mastery_guild: dict[str, dict[str, Any]] = {}
    task_reg = DB.registries.get("MasteryGuildTask", {})
    cat_reg = DB.registries.get("MasteryGuildCategory", {})
    rank_reg = DB.registries.get("MasteryGuildRank", {})
    for mg_ent_id, (sel_cat, mg_tasks) in raw_mastery.items():
        short_mg = mg_ent_id.split(":", 1)[-1]
        cfg = DB.entity_configs.get(mg_ent_id, {})
        task_ids = _cfg_ids(cfg.get("MasteryGuildTasks"))
        for tid in task_ids:
            linked = (task_reg.get(tid) or {}).get("LinkedTask")
            if (
                isinstance(linked, str)
                and tid in mg_tasks
                and linked in mg_tasks
                and mg_tasks[tid]["progress"] < mg_tasks[linked]["progress"]
            ):
                mg_tasks[tid]["progress"] = mg_tasks[linked]["progress"]
                max_p = (((task_reg.get(tid) or {}).get("Goal") or {}).get("Data") or {}).get("MaxProgress")
                if max_p and mg_tasks[tid]["progress"] >= max_p:
                    mg_tasks[tid]["goal_done"] = True
        total_pts = 0
        cur_pts = 0
        done_cnt = 0
        untracked_cnt = 0
        decoded_mg_tasks: list[dict[str, Any]] = []
        for tid in task_ids:
            tobj = task_reg.get(tid, {})
            cat_id = str(tobj.get("Category", ""))
            pts = int((cat_reg.get(cat_id) or {}).get("BasePoints", 1))
            total_pts += pts
            rt = mg_tasks.get(tid, {})
            tracked = True
            if tobj.get("Goal"):
                g = _format_goal(rt.get("goal_id", "0"), tobj["Goal"], float(rt.get("progress", 0.0)), bool(rt.get("goal_done")), True)
                prog, max_prog, done = float(g["progress"]), float(g["max_progress"] or 1.0), bool(g["complete"])
                desc: dict[str, Any] = {"type": g["type"], **(g.get("details") or {})}
            elif tobj.get("TriggerGoal"):
                done = bool(rt.get("trig_met"))
                prog, max_prog = (1.0 if done else 0.0), 1.0
                g = _format_goal("0", tobj["TriggerGoal"], prog, done, True)
                desc = {"type": g["type"], **(g.get("details") or {})}
            elif tobj.get("ConditionGoal"):
                cg = tobj["ConditionGoal"]
                ctype = str(cg.get("Type", ""))
                cdata = cg.get("Data") or {}
                if ctype == "MelvorBase:Level":
                    sk = str((cdata.get("Component") or {}).get("Entity", "")).split(":", 1)[-1]
                    prog = float((skills.get(sk) or {}).get("level", 1))
                    max_prog = float(cdata.get("Level", 1))
                    desc = {"type": "Level", "Skill": sk, "Level": int(max_prog)}
                elif ctype == "MelvorBase:PetUnlocked":
                    pet = str(cdata.get("Pet", ""))
                    prog, max_prog = (1.0 if pet in unlocked_pet_ids else 0.0), 1.0
                    desc = {"type": "PetUnlocked", "Pet": DB.label(pet)}
                elif ctype == "MelvorBase:ItemStatistic":
                    st_id, item_id = str(cdata.get("Statistic", "")), str(cdata.get("Item", ""))
                    prog = float((item_stats.get(st_id) or {}).get(item_id, 0.0))
                    max_prog = float(cdata.get("Value", 1))
                    desc = {"type": "ItemStatistic", "Statistic": st_id.split(":", 1)[-1], "Item": DB.label(item_id, "Item")}
                elif ctype == "MelvorBase:ValueStatistic":
                    st_id = str(cdata.get("Statistic", ""))
                    prog = float(simple_stats.get(st_id, 0.0))
                    max_prog = float(cdata.get("Value", 1))
                    desc = {"type": "ValueStatistic", "Statistic": st_id.split(":", 1)[-1]}
                elif ctype in ("MelvorBase:AstrologyMinorNodeUnlockCount", "MelvorBase:AstrologyMajorNodeUnlockCount"):
                    c_target = cdata.get("Constellation")
                    key_cnt = "minor_nodes_unlocked" if "Minor" in ctype else "major_nodes_unlocked"
                    prog = float(
                        sum(
                            c[key_cnt]
                            for c in astrology.get("constellations", [])
                            if not c_target or c["constellation_id"] == c_target
                        )
                    )
                    max_prog = float(cdata.get("Count") or cdata.get("Value") or 1)
                    desc = {"type": ctype.split(":", 1)[-1], "Constellation": DB.label(c_target) if c_target else "Any"}
                elif ctype == "MelvorBase:AgilityTechniqueLevel":
                    t_target = cdata.get("Technique")
                    prog = float(
                        next(
                            (t["level"] for t in agility.get("techniques", []) if t["technique_id"] == t_target),
                            1,
                        )
                    )
                    max_prog = float(cdata.get("Level", 1))
                    desc = {"type": "AgilityTechniqueLevel", "Technique": DB.label(str(t_target)), "Level": int(max_prog)}
                else:
                    prog, max_prog, tracked = 0.0, 1.0, False
                    untracked_cnt += 1
                    desc = {"type": ctype.split(":", 1)[-1]}
                done = prog >= max_prog
            else:
                prog, max_prog, done, tracked = 0.0, 1.0, False, False
                desc = {"type": "Unknown"}
            if done:
                cur_pts += pts
                done_cnt += 1
            pct = 100.0 if done else round(min(99.99, prog / max(1.0, max_prog) * 100.0), 2)
            decoded_mg_tasks.append(
                {
                    "task_id": tid,
                    "skill": short_mg,
                    "tier": DB.label(cat_id, "MasteryGuildCategory"),
                    "points": pts,
                    "progress": round(prog, 2),
                    "max_progress": max_prog,
                    "percent": pct,
                    "complete": done,
                    "tracked": tracked,
                    "objective": desc,
                }
            )
        ranks = sorted(
            (rank_reg[rid] for rid in _cfg_ids(cfg.get("MasteryGuildRanks")) if rid in rank_reg),
            key=lambda r_obj: float(r_obj.get("PointPercentRequired", 0.0)),
        )
        cur_rank_idx = 0
        for idx, r_obj in enumerate(ranks):
            if cur_pts >= math.ceil(total_pts * float(r_obj.get("PointPercentRequired", 0.0))):
                cur_rank_idx = idx
        cur_rank_name = DB.tr(str(ranks[cur_rank_idx].get("DisplayName", ""))) if ranks else None
        nxt_rank_obj = ranks[min(cur_rank_idx + 1, len(ranks) - 1)] if ranks else None
        nxt_pts = math.ceil(total_pts * float(nxt_rank_obj.get("PointPercentRequired", 0.0))) if nxt_rank_obj else total_pts
        mg_summary = {
            "rank": cur_rank_name,
            "next_rank": DB.tr(str(nxt_rank_obj.get("DisplayName", ""))) if nxt_rank_obj and cur_rank_idx + 1 < len(ranks) else None,
            "points": cur_pts,
            "total_points": total_pts,
            "points_to_next_rank": max(0, nxt_pts - cur_pts) if cur_rank_idx + 1 < len(ranks) else 0,
            "completed_tasks": done_cnt,
            "total_tasks": len(task_ids),
            "untracked_condition_tasks": untracked_cnt,
            "selected_category": DB.label(sel_cat, "MasteryGuildCategory") if sel_cat else None,
        }
        if short_mg in skills:
            skills[short_mg]["mastery_guild"] = mg_summary
        mastery_guild[short_mg] = {**mg_summary, "tasks": decoded_mg_tasks}

    active_components: list[dict[str, str]] = []
    if ver >= 24:
        with _guard("ActiveComponents"):
            for _ in range(r.read_i32()):
                a_ent = r.read_str()
                a_comp = r.read_str()
                active_components.append({"entity_id": a_ent, "entity": DB.label(a_ent), "component": a_comp})

    mtime = path.stat().st_mtime
    return {
        "save_file": _redact_path(path),
        "save_age_seconds": round(time.time() - mtime, 1),
        "auto_backup_created": _redact_path(auto_backup_path) if auto_backup_path else None,
        "decode_warnings": decode_warnings,
        "header": {**header, "active_components": active_components},
        "currencies": currencies,
        "skills": skills,
        "bank_tabs": bank_tabs,
        "combat": combat,
        "slayer_tasks": slayer_tasks,
        "quests": quests,
        "shop_upgrades": shop_upgrades,
        "mastery_guild": mastery_guild,
        "farming": farming,
        "ranching": ranching,
        "astrology": astrology,
        "agility": agility,
    }
