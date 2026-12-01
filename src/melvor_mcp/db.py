# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import bisect
import json
import math
import os
import re
import struct
import sys
from collections.abc import Callable
from itertools import accumulate
from pathlib import Path
from typing import Any


def _steam_roots() -> list[Path]:
    if sys.platform == "darwin":
        return [Path.home() / "Library/Application Support/Steam"]
    if sys.platform == "win32":
        roots: list[Path] = []
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                if val := winreg.QueryValueEx(key, "SteamPath")[0]:
                    roots.append(Path(str(val)))
        except OSError:
            pass
        roots.append(Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam")
        roots.append(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Steam")
        return roots
    xdg = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    return [
        xdg / "Steam",
        Path.home() / ".steam/steam",
        Path.home() / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]


def _steam_library_dirs(roots: list[Path] | None = None) -> list[Path]:
    libs: dict[Path, None] = {}
    for root in roots if roots is not None else _steam_roots():
        libs[root] = None
        for rel in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
            vdf = root / rel
            if vdf.is_file():
                for raw in re.findall(r'"path"\s+"([^"]+)"', vdf.read_text("utf-8", "ignore")):
                    libs[Path(raw.replace(r"\\", "\\"))] = None
    return list(libs)


def _user_data_dir() -> Path:
    if env := os.environ.get("MELVOR_USER_DATA"):
        return Path(env).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Games By Malcs/Melvor Idle 2"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "Games By Malcs/Melvor Idle 2"
    xdg = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    proton_rel = "steamapps/compatdata/3794500/pfx/drive_c/users/steamuser/AppData/Roaming/Games By Malcs/Melvor Idle 2"
    candidates = [
        xdg / "Games By Malcs/Melvor Idle 2",
        Path.home() / ".var/app/com.valvesoftware.Steam/data/Games By Malcs/Melvor Idle 2",
        *(lib / proton_rel for lib in _steam_library_dirs()),
    ]
    with_saves = [c for c in candidates if (c / "steam").exists()]
    if with_saves:
        return with_saves[0]
    return next((c for c in candidates if c.exists()), candidates[0])


def _pck_path() -> Path:
    if env := os.environ.get("MELVOR_PCK_PATH"):
        return Path(env).expanduser()
    rel = (
        "steamapps/common/Melvor Idle 2/Melvor2.app/Contents/Resources/Melvor2.pck"
        if sys.platform == "darwin"
        else "steamapps/common/Melvor Idle 2/Melvor2.pck"
    )
    libs = _steam_library_dirs()
    return next((lib / rel for lib in libs if (lib / rel).exists()), libs[0] / rel)


def _redact_path(p: Path) -> str:
    try:
        s = f"~/{p.resolve().relative_to(Path.home().resolve()).as_posix()}"
    except ValueError:
        s = p.as_posix()
    return re.sub(r"(?<=steam/)\d{15,20}(?=/)", "<steam_id>", s)


def _auto_backup_interval_sec() -> int:
    raw = os.environ.get("MELVOR_BACKUP_INTERVAL_SEC", "300").strip()
    try:
        return int(raw) if raw else 300
    except ValueError:
        return 300


def _state_root() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))


def backup_dir() -> Path:
    if env := os.environ.get("MELVOR_BACKUP_DIR"):
        return Path(env).expanduser()
    if not getattr(sys, "frozen", False):
        parents = Path(__file__).resolve().parents
        if len(parents) > 2 and (parents[2] / "pyproject.toml").exists():
            return parents[2] / "backups"
    return _state_root() / "melvor-mcp/backups"


# --- StandardExperienceTable (exact match to GamesByMalcs.Melvor2.Components.Experience) ---
_XP_BASE = 2.0 ** (1.0 / 7.0)
XP_TABLE: list[float] = [
    0.0,
    *(math.floor(0.25 * s) for s in accumulate(math.floor(i + 300.0 * _XP_BASE**i) for i in range(1, 120))),
]


def xp_to_level(xp: float, cap: int = 99) -> tuple[int, float, float]:
    lvl = bisect.bisect_right(XP_TABLE, xp, 1, min(cap, len(XP_TABLE)))
    if lvl >= cap:
        return cap, 0.0, 100.0
    cur_floor, nxt_floor = XP_TABLE[lvl - 1], XP_TABLE[lvl]
    return lvl, round(nxt_floor - xp, 2), round((xp - cur_floor) / max(1.0, nxt_floor - cur_floor) * 100.0, 2)


def _technique_xp_for_level(level: int) -> float:
    if level < 1:
        return 0.0
    c = 2.0 ** (1.0 / 3.25)
    return math.floor((level * level - level + 600.0 * ((2.0 ** (level / 3.25) - c) / (c - 1.0))) / 6.0)


# --- Read-only Godot 4 .pck MelvorBase.json + .po localization loader ---
_PO_STR = r'(?:[ \t]*"(?:[^"\\]|\\.)*"[ \t]*\r?\n?)+'
_PO_ENTRY = re.compile(
    rf"^[ \t]*msgid[ \t]+({_PO_STR})(?:^[ \t]*msgid_plural[ \t]+{_PO_STR})?^[ \t]*msgstr(?:\[0\])?[ \t]+({_PO_STR})",
    re.MULTILINE,
)
_PO_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')


def _parse_po(data: bytes) -> dict[str, str]:
    clean = re.sub(r"(?m)^[ \t]*#.*\r?\n?", "", data.decode("utf-8", "replace"))
    out: dict[str, str] = {}
    for m in _PO_ENTRY.finditer(clean):
        k = "".join(json.loads(q) for q in _PO_QUOTED.findall(m[1]))
        v = "".join(json.loads(q) for q in _PO_QUOTED.findall(m[2]))
        if k and v and k != v:
            out[k] = v
    return out


def _cfg_ids(val: Any) -> list[str]:
    if not isinstance(val, list):
        return []
    return [
        x if isinstance(x, str) else x["Id"]
        for x in val
        if isinstance(x, str) or (isinstance(x, dict) and isinstance(x.get("Id"), str))
    ]


class GameDB:
    def __init__(self) -> None:
        self.pck_path = Path()
        self._loaded_pck: Path | None = None
        self._mtime: float = -1.0
        self._locale: str = ""
        self.translations: dict[str, str] = {}
        self._clear()

    def _clear(self) -> None:
        self.registries: dict[str, dict[str, dict[str, Any]]] = {}
        self.names: dict[tuple[str, str], str] = {}
        self.any_name: dict[str, str] = {}
        self.entity_configs: dict[str, Any] = {}
        self.recipe_skill: dict[str, str] = {}
        self.item_sources: dict[str, list[dict[str, Any]]] = {}
        self.item_uses: dict[str, list[dict[str, str]]] = {}
        self.search_blobs: dict[tuple[str, str], str] = {}

    def _load_translations(self, locale: str, f: Any, index: dict[str, tuple[int, int]]) -> dict[str, str]:
        loc = locale.replace("-", "_").strip() or "en_GB"
        candidates = [f"Locale/{loc}.po"]
        if "_" not in loc:
            candidates.extend(p for p in index if p.startswith(f"Locale/{loc}_") and p.endswith(".po"))
        for entry in candidates:
            if entry in index:
                ofs, sz = index[entry]
                f.seek(ofs)
                return _parse_po(f.read(sz))
        return {}

    def tr(self, text: str) -> str:
        return self.translations.get(text, text) if text else text

    def ensure_loaded(self, *, required: bool = False) -> None:
        pck = _pck_path()
        self.pck_path = pck
        if not pck.exists():
            if self._loaded_pck is not None:
                self._loaded_pck = None
                self._mtime = -1.0
                self._clear()
            if required:
                raise FileNotFoundError(
                    f"Melvor2.pck not found at {_redact_path(pck)}. "
                    "Install Melvor Idle 2 via Steam or set MELVOR_PCK_PATH."
                )
            return
        mtime = pck.stat().st_mtime
        locale = os.environ.get("MELVOR_LOCALE", "en_GB").strip() or "en_GB"
        if pck == self._loaded_pck and mtime == self._mtime and locale == self._locale:
            return
        with pck.open("rb") as f:
            index = self._read_pck_index(f)
            self.translations = self._load_translations(locale, f, index)
            if "Data/Packages/MelvorBase.json" not in index:
                raise FileNotFoundError(f"Data/Packages/MelvorBase.json not found in {pck}")
            pkg_ofs, pkg_sz = index["Data/Packages/MelvorBase.json"]
            f.seek(pkg_ofs)
            pkg = json.loads(f.read(pkg_sz))
        ns = pkg.get("Namespace", "MelvorBase")
        self._clear()
        self.entity_configs = pkg.get("EntityConfig", {})
        self.recipe_skill = {
            rid: ent_id.split(":", 1)[-1]
            for ent_id, cfg in self.entity_configs.items()
            if isinstance(cfg, dict)
            for key, val in cfg.items()
            if "Recipe" in key
            for rid in _cfg_ids(val)
        }

        for cat, items in pkg.get("Objects", {}).items():
            if not isinstance(items, list):
                continue
            reg: dict[str, dict[str, Any]] = {}
            for item in items:
                if not isinstance(item, dict) or "Id" not in item:
                    continue
                local_id = item["Id"]
                full_id = local_id if ":" in local_id else f"{ns}:{local_id}"
                reg[full_id] = item
                dn = item.get("DisplayName") or item.get("Name")
                if isinstance(dn, dict):
                    dn = next((dn[k] for k in ("Singular", "Text", "Name", "Plural") if isinstance(dn.get(k), str) and dn[k]), "")
                raw_disp = dn if isinstance(dn, str) and dn else full_id.split(":", 1)[-1]
                disp = self.tr(raw_disp)
                self.names[(cat, full_id)] = disp
                if full_id not in self.any_name or cat == "Item":
                    self.any_name[full_id] = disp
                skill = self.recipe_skill.get(full_id) or next(
                    (
                        ent.split(":", 1)[-1]
                        for req in item.get("Requirements") or []
                        if isinstance(req, dict)
                        and isinstance(ent := ((req.get("Data") or {}).get("Component") or {}).get("Entity"), str)
                        and ent
                    ),
                    "",
                )
                if skill:
                    self.recipe_skill[full_id] = skill
                self.search_blobs[(cat, full_id)] = (
                    f"{cat} {full_id} {raw_disp} {disp} {skill} {json.dumps(item, separators=(',', ':'))}".lower()
                )
                prods_with_qty: list[tuple[str, int]] = [
                    (p["Item"], int(p.get("Quantity", 1)))
                    for p in item.get("Products") or []
                    if isinstance(p, dict) and isinstance(p.get("Item"), str)
                ]
                prod = item.get("Product")
                if isinstance(prod, dict) and isinstance(prod.get("Item"), str):
                    prods_with_qty.append((prod["Item"], int(prod.get("Quantity", 1))))
                elif isinstance(prod, str):
                    prods_with_qty.append((prod, 1))
                if cat == "ItemUpgrade" and isinstance(item.get("UpgradedItem"), str):
                    prods_with_qty.append((item["UpgradedItem"], int(item.get("QuantityPerUpgrade") or 1)))
                if cat == "ShopPurchase":
                    prods_with_qty.extend(
                        (p["Item"], int(p.get("Quantity", 1)))
                        for p in (item.get("Provides") or {}).get("Items") or []
                        if isinstance(p, dict) and isinstance(p.get("Item"), str)
                    )
                for prod_id, prod_qty in prods_with_qty:
                    self.item_sources.setdefault(prod_id, []).append(
                        {
                            "source_type": cat,
                            "id": full_id,
                            "name": disp,
                            "skill": skill or None,
                            "output_quantity": max(1, prod_qty),
                            "requirements": item.get("Requirements"),
                            "ingredients": item.get("Ingredients") or item.get("Costs"),
                        }
                    )
                is_repeatable_shop = cat == "ShopPurchase" and (
                    int(item.get("DefaultBuyLimit") or 0) <= 0 or bool((item.get("Provides") or {}).get("Items"))
                )
                if cat not in ("Quest", "ShopPurchase") or is_repeatable_shop:
                    cost_lists = [
                        (item.get("Ingredients") or {}).get("Items"),
                        (item.get("Costs") or {}).get("Items"),
                        (item.get("AutomationCosts") or {}).get("Items"),
                        (item.get("ShortcutCosts") or {}).get("Items"),
                        (item.get("EntryCost") or {}).get("Items"),
                        (item.get("PurchaseCosts") or {}).get("Items"),
                        item.get("RuneCosts"),
                        item.get("Eats"),
                        item.get("Treats"),
                    ]
                    seen_in_obj: set[str] = set()
                    for clist in cost_lists:
                        for entry_c in clist or []:
                            if isinstance(entry_c, dict) and isinstance(used_id := entry_c.get("Item"), str) and used_id not in seen_in_obj:
                                seen_in_obj.add(used_id)
                                self.item_uses.setdefault(used_id, []).append({"category": cat, "id": full_id, "name": disp})
            self.registries[cat] = reg
        self._loaded_pck = pck
        self._mtime = mtime
        self._locale = locale

    def _read_pck_index(self, f: Any) -> dict[str, tuple[int, int]]:
        magic = f.read(4)
        if magic != b"GDPC":
            raise ValueError(f"Unexpected .pck magic: {magic!r}")
        pack_ver = struct.unpack("<I", f.read(4))[0]
        f.seek(24)
        if pack_ver >= 3:
            file_base, dir_offset = struct.unpack("<QQ", f.read(16))
            f.seek(dir_offset)
        else:
            file_base = struct.unpack("<Q", f.read(8))[0]
            f.seek(96)
        count = struct.unpack("<I", f.read(4))[0]
        skip = 20 if pack_ver >= 2 else 16
        entries: dict[str, tuple[int, int]] = {}
        for _ in range(count):
            slen = struct.unpack("<I", f.read(4))[0]
            name = f.read(slen).decode("utf-8", "ignore").rstrip("\x00")
            ofs, sz = struct.unpack("<QQ", f.read(16))
            f.read(skip)
            entries[name] = (file_base + ofs, sz)
        return entries

    def label(self, full_id: str, category: str = "") -> str:
        self.ensure_loaded()
        if category and (category, full_id) in self.names:
            return self.names[(category, full_id)]
        return self.any_name.get(full_id, full_id.split(":", 1)[-1])

    def item_sell_gp(self, full_id: str) -> int:
        self.ensure_loaded()
        obj = self.registries.get("Item", {}).get(full_id)
        if not obj:
            return 0
        sells = obj.get("SellsFor") or {}
        return int(sells.get("Quantity", 0)) if sells.get("Currency") == "MelvorBase:GoldPieces" else 0


DB = GameDB()


def _find_in_registries(
    target: str,
    categories: tuple[str, ...],
    predicate: Callable[[str, str], bool] | None = None,
) -> tuple[str, str, dict[str, Any]] | None:
    q = target.strip()
    if not q:
        return None
    ql = q.lower()
    q_prefixed = q if ":" in q else f"MelvorBase:{q}"
    for cat in categories:
        reg = DB.registries.get(cat, {})
        if q_prefixed in reg and (predicate is None or predicate(cat, q_prefixed)):
            return cat, q_prefixed, reg[q_prefixed]
        for fid, obj in reg.items():
            if predicate and not predicate(cat, fid):
                continue
            if fid.lower() == ql or fid.split(":", 1)[-1].lower() == ql or DB.label(fid, cat).lower() == ql:
                return cat, fid, obj
    for cat in categories:
        for fid, obj in DB.registries.get(cat, {}).items():
            if predicate and not predicate(cat, fid):
                continue
            if ql in DB.label(fid, cat).lower() or ql in fid.lower():
                return cat, fid, obj
    return None
