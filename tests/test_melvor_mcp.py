from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import brotli
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from melvor_mcp.analysis import (
    analyze_bank_cleanup,
    check_combat_safety,
    plan_crafting,
    search_game_data,
)
from melvor_mcp.db import DB, _steam_library_dirs
from melvor_mcp.save import backup_saves_now, list_save_backups
from melvor_mcp.server import (
    get_active_bonuses,
    get_bank,
    get_character_summary,
    get_equipment_and_combat,
    get_farming_and_ranching,
    get_mastery_progress,
    get_quests_and_shop,
    get_skill_details,
)


class BinWriter:
    def __init__(self) -> None:
        self.parts: list[bytes] = []

    def b(self, v: bool) -> BinWriter:
        self.parts.append(struct.pack("<?", v))
        return self

    def i32(self, v: int) -> BinWriter:
        self.parts.append(struct.pack("<i", v))
        return self

    def i64(self, v: int) -> BinWriter:
        self.parts.append(struct.pack("<q", v))
        return self

    def f64(self, v: float) -> BinWriter:
        self.parts.append(struct.pack("<d", v))
        return self

    def raw(self, data: bytes) -> BinWriter:
        self.parts.append(data)
        return self

    def s(self, text: str) -> BinWriter:
        enc = text.encode("utf-8")
        n = len(enc)
        out = bytearray()
        while True:
            byte = n & 0x7F
            n >>= 7
            if n:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                break
        self.parts.append(bytes(out) + enc)
        return self

    def region(self, inner: BinWriter | bytes) -> BinWriter:
        payload = inner if isinstance(inner, bytes) else inner.to_bytes()
        return self.i32(len(payload)).raw(payload)

    def tick_timer(self, running: bool = True, wait_t: int = 180, left_t: int = 60) -> BinWriter:
        return self.b(True).i32(2 if running else 0).i32(wait_t).i32(left_t)

    def queued_timer(self, sched_t: int = 1300, wait_t: int = 600) -> BinWriter:
        return self.b(True).i32(2).i32(wait_t).i64(sched_t).i32(0)

    def to_bytes(self) -> bytes:
        return b"".join(self.parts)


def build_fake_pck(entries: dict[str, bytes]) -> bytes:
    file_base = 40
    payload = bytearray()
    index: list[tuple[str, int, int]] = []
    for name, content in entries.items():
        ofs = len(payload)
        payload.extend(content)
        index.append((name, ofs, len(content)))
    dir_offset = file_base + len(payload)
    directory = bytearray(struct.pack("<I", len(index)))
    for name, ofs, sz in index:
        nb = name.encode("utf-8") + b"\x00"
        directory.extend(struct.pack("<I", len(nb)) + nb + struct.pack("<QQ", ofs, sz) + b"\x00" * 20)
    header = b"GDPC" + struct.pack("<I", 3) + b"\x00" * 16 + struct.pack("<QQ", file_base, dir_offset)
    return bytes(header + payload + directory)


def build_fake_melvor_pkg() -> bytes:
    pkg: dict[str, Any] = {
        "Namespace": "MelvorBase",
        "EntityConfig": {
            "MelvorBase:Astrology": {
                "MasteryGuildTasks": ["MelvorBase:AstroTask1"],
                "MasteryGuildRanks": ["MelvorBase:RankNovice", "MelvorBase:RankAdept"],
            },
            "MelvorBase:Woodcutting": {
                "MasteryGuildTasks": ["MelvorBase:WcTask1"],
                "MasteryGuildRanks": ["MelvorBase:RankNovice"],
            },
            "MelvorBase:Smithing": {
                "ArtisanRecipes": ["MelvorBase:SmeltCopperBarLow", "MelvorBase:SmeltCopperBarHigh"],
            },
            "MelvorBase:Hunting": {
                "Animals": ["MelvorBase:WildChicken"],
            },
        },
        "Objects": {
            "Gamemode": [
                {"Id": "Standard", "DisplayName": "Standard"},
                {"Id": "Hardcore", "DisplayName": "Hardcore"},
            ],
            "Item": [
                {"Id": "CopperOre", "DisplayName": "Copper Ore", "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 5}},
                {"Id": "CopperBar", "DisplayName": "Copper Bar", "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 20}},
                {"Id": "JunkTrinket", "DisplayName": "Dusty Trinket", "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 500}},
                {"Id": "MagicLogs", "DisplayName": "Magic Logs", "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 100}},
                {
                    "Id": "CookedShrimp",
                    "DisplayName": "Cooked Shrimp",
                    "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 10},
                    "Capabilities": {"MelvorBase:Food": {"BaseHealing": 30}},
                },
                {
                    "Id": "MagicGloves",
                    "DisplayName": "Mystic Gloves",
                    "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 250},
                    "Capabilities": {
                        "MelvorBase:Equipment": {
                            "Slots": ["MelvorBase:Gloves"],
                            "Stats": {
                                "Stats": [{"Stat": "MelvorBase:Armour", "Value": 10}],
                                "ProtectionRatings": [{"DamageType": "MelvorBase:Normal", "Value": 20}],
                            },
                        }
                    },
                },
                {
                    "Id": "BronzeSword",
                    "DisplayName": "Bronze Sword",
                    "SellsFor": {"Currency": "MelvorBase:GoldPieces", "Quantity": 50},
                    "Capabilities": {
                        "MelvorBase:Equipment": {"Slots": ["MelvorBase:Weapon"], "Stats": {"Stats": []}},
                        "MelvorBase:Weapon": {"Type": "MelvorBase:OneHandedSword"},
                    },
                },
            ],
            "EquipmentSlot": [
                {"Id": "Weapon", "DisplayName": "Weapon"},
                {"Id": "Gloves", "DisplayName": "Gloves"},
            ],
            "WeaponType": [{"Id": "OneHandedSword", "Stances": ["MelvorBase:Slash"]}],
            "AttackStance": [{"Id": "Slash", "CombatStyle": "MelvorBase:Melee"}],
            "CombatStyle": [
                {
                    "Id": "Melee",
                    "DisplayName": "Melee",
                    "MaxHitFormula": {
                        "Type": "MelvorBase:Strength",
                        "Data": {"StrengthBonusStat": "MelvorBase:StrengthBonus", "Levels": [{"Level": "MelvorBase:Strength", "Ratio": 1.0}]},
                    },
                }
            ],
            "CombatTriangleBonus": [],
            "ArtisanRecipe": [
                {
                    "Id": "SmeltCopperBarHigh",
                    "DisplayName": "Copper Bar (Alt)",
                    "Requirements": [
                        {"Type": "MelvorBase:Level", "Data": {"Component": {"Entity": "MelvorBase:Smithing"}, "Level": 80}}
                    ],
                    "Ingredients": {"Items": [{"Item": "MelvorBase:CopperOre", "Quantity": 1}]},
                    "Product": {"Item": "MelvorBase:CopperBar", "Quantity": 1},
                },
                {
                    "Id": "SmeltCopperBarLow",
                    "DisplayName": "Copper Bar",
                    "Requirements": [
                        {"Type": "MelvorBase:Level", "Data": {"Component": {"Entity": "MelvorBase:Smithing"}, "Level": 1}}
                    ],
                    "Ingredients": {"Items": [{"Item": "MelvorBase:CopperOre", "Quantity": 2}]},
                    "Product": {"Item": "MelvorBase:CopperBar", "Quantity": 1},
                },
                {
                    "Id": "CraftMagicGloves",
                    "DisplayName": "Mystic Gloves",
                    "Requirements": [
                        {"Type": "MelvorBase:Level", "Data": {"Component": {"Entity": "MelvorBase:Smithing"}, "Level": 5}}
                    ],
                    "Ingredients": {"Items": [{"Item": "MelvorBase:CopperBar", "Quantity": 3}]},
                    "Product": {"Item": "MelvorBase:MagicGloves", "Quantity": 1},
                },
            ],
            "ShopPurchase": [
                {
                    "Id": "IronPickaxeUpgrade",
                    "DisplayName": "Iron Pickaxe",
                    "DefaultBuyLimit": 1,
                    "Requirements": [{"Type": "MelvorBase:Quest", "Data": {"Quest": "MelvorBase:SeedsOfSustenance"}}],
                    "Costs": {
                        "Items": [{"Item": "MelvorBase:CopperBar", "Quantity": 2}],
                        "Currencies": [{"Currency": "MelvorBase:GoldPieces", "Quantity": 500}],
                    },
                }
            ],
            "Quest": [
                {
                    "Id": "SeedsOfSustenance",
                    "DisplayName": "Seeds of Sustenance",
                    "Steps": [
                        {
                            "Id": "0",
                            "Description": "Gather logs",
                            "TasksInOrder": [
                                {
                                    "Id": "0",
                                    "Goals": [{"Type": "MelvorBase:ObtainItem", "Data": {"Id": "0", "MaxProgress": 10, "Item": "MelvorBase:MagicLogs"}}],
                                    "Costs": {"Items": [{"Item": "MelvorBase:MagicLogs", "Quantity": 10}]},
                                }
                            ],
                        }
                    ],
                }
            ],
            "MasteryGuildCategory": [{"Id": "Easy", "DisplayName": "Easy", "BasePoints": 5}],
            "MasteryGuildRank": [
                {"Id": "RankNovice", "DisplayName": "Novice", "PointPercentRequired": 0.0},
                {"Id": "RankAdept", "DisplayName": "Adept", "PointPercentRequired": 0.5},
            ],
            "MasteryGuildTask": [
                {
                    "Id": "AstroTask1",
                    "Category": "MelvorBase:Easy",
                    "Goal": {"Type": "MelvorBase:Study", "Data": {"Id": "0", "MaxProgress": 100}},
                },
                {
                    "Id": "WcTask1",
                    "Category": "MelvorBase:Easy",
                    "Goal": {"Type": "MelvorBase:Cut", "Data": {"Id": "0", "MaxProgress": 50}},
                },
            ],
            "AstrologyConstellation": [{"Id": "Deedree", "DisplayName": "Deedree"}],
            "HuntingAnimal": [{"Id": "WildChicken", "DisplayName": "Wild Chicken"}],
            "AstrologyNode": [{"Id": "DeedreeMinor1", "DisplayName": "Accuracy I", "NodeType": "Minor", "Bonuses": {}}],
            "AgilityTechnique": [{"Id": f"Tech{i}", "DisplayName": f"Technique {i}", "LevelCap": 99} for i in range(5)],
            "FarmingPlot": [{"Id": "Allotment1", "DisplayName": "Allotment 1"}],
            "FarmingRecipe": [{"Id": "PotatoSeed", "DisplayName": "Potatoes"}],
            "RanchingLand": [{"Id": "Pasture1", "DisplayName": "Pasture 1"}],
            "RanchingEnclosure": [{"Id": "Coop", "DisplayName": "Chicken Coop", "AnimalLimit": 4}],
            "RanchingAnimal": [{"Id": "Chicken", "DisplayName": "Chicken"}],
            "RanchingAnimalVariant": [{"Id": "WhiteChicken", "DisplayName": "White"}],
            "PrayerSlot": [{"Id": "Primary", "DisplayName": "Primary"}],
            "Prayer": [
                {
                    "Id": "StoneWall",
                    "DisplayName": "Stone Wall",
                    "Bonuses": {
                        "Component": [
                            {
                                "Stat": {"Name": "FlatCombatStatValue"},
                                "LocalContext": {"Component": {"Entity": "MelvorBase:Combat"}, "CombatStat": "MelvorBase:Armour"},
                                "Value": 120.0,
                            }
                        ]
                    },
                }
            ],
            "Attack": [
                {
                    "Id": "Normal",
                    "DisplayName": "Normal Attack",
                    "Hits": [{"Count": 1, "Damage": [{"Formula": {"Type": "MelvorBase:NormalDamage", "Data": {"Percent": 1.0}}}]}],
                },
                {
                    "Id": "Venomlash",
                    "DisplayName": "Venomlash",
                    "OnHitEffects": [{"Effect": "MelvorBase:Poison"}],
                    "Hits": [{"Count": 1, "Damage": [{"Formula": {"Type": "MelvorBase:MaxHit", "Data": {"Percent": 1.0}}}]}],
                },
            ],
            "Enemy": [
                {
                    "Id": "GolbinGrunt",
                    "DisplayName": "Golbin Grunt",
                    "DamageType": "MelvorBase:Normal",
                    "Stances": [{"Stance": "MelvorBase:Slash"}],
                    "Levels": [{"Key": "MelvorBase:Strength", "Value": 5}, {"Key": "MelvorBase:Hitpoints", "Value": 10}],
                    "Stats": {
                        "Stats": [{"Stat": "MelvorBase:StrengthBonus", "Value": 10}, {"Stat": "MelvorBase:AttackInterval", "Value": 3000}],
                        "PowerRatings": [{"DamageType": "MelvorBase:Normal", "Value": 10}],
                    },
                },
                {
                    "Id": "TaintedTreant",
                    "DisplayName": "Tainted Treant",
                    "DamageType": "MelvorBase:Normal",
                    "Stances": [{"Stance": "MelvorBase:Slash"}],
                    "Levels": [{"Key": "MelvorBase:Strength", "Value": 80}, {"Key": "MelvorBase:Hitpoints", "Value": 60}],
                    "Stats": {
                        "Stats": [{"Stat": "MelvorBase:StrengthBonus", "Value": 60}, {"Stat": "MelvorBase:AttackInterval", "Value": 2400}],
                        "PowerRatings": [{"DamageType": "MelvorBase:Normal", "Value": 200}],
                    },
                    "Attacks": [{"Attack": "MelvorBase:Venomlash", "Chance": 0.25}],
                },
            ],
            "CombatArea": [
                {"Id": "GolbinForest", "DisplayName": "Golbin Forest", "Enemies": ["MelvorBase:GolbinGrunt"]},
            ],
            "Dungeon": [
                {
                    "Id": "HobgolbinCamp",
                    "DisplayName": "Hobgolbin Camp",
                    "Enemies": [{"Enemies": [{"Enemy": "MelvorBase:GolbinGrunt"}, {"Enemy": "MelvorBase:TaintedTreant"}]}],
                }
            ],
        },
    }
    return json.dumps(pkg).encode("utf-8")


def build_fake_save(
    char_name: str = "Aether",
    gamemode: str = "MelvorBase:Standard",
    *,
    corrupt_ranching: bool = False,
) -> bytes:
    def ent(ent_id: str, comps: list[tuple[str, bytes]]) -> bytes:
        ew = BinWriter().i32(len(comps))
        for cid, cbytes in comps:
            ew.s(cid).region(cbytes)
        return BinWriter().s(ent_id).region(ew).to_bytes()

    w = BinWriter()
    w.i32(32)
    w.raw(uuid.UUID("12345678-1234-5678-1234-567812345678").bytes_le)
    w.s(char_name).s(gamemode)
    w.i64(639000000000000000)
    w.s("Combat").s("").s("Golbin Forest").s("")
    w.i32(250).i64(125_000).i64(450).b(False)

    entities: list[bytes] = []
    for sk in ("Hitpoints", "Smithing", "Woodcutting", "Astrology", "Agility", "Farming", "Ranching"):
        comps: list[tuple[str, bytes]] = [("Experience", BinWriter().f64(15_000.0).to_bytes())]
        if sk in ("Astrology", "Woodcutting"):
            tid = "MelvorBase:AstroTask1" if sk == "Astrology" else "MelvorBase:WcTask1"
            goal_reg = BinWriter().f64(40.0).b(False).b(True)
            task_reg = BinWriter().b(True).s("0").region(goal_reg).b(False)
            mg = BinWriter().b(False).i32(1).s(tid).region(task_reg)
            comps.append(("MasteryGuild", mg.to_bytes()))
        if sk == "Astrology":
            const_r = BinWriter().f64(15.0).i32(1).s("MelvorBase:DeedreeMinor1").i32(0)
            act = BinWriter().b(True).tick_timer().b(False).b(False).i32(1).s("MelvorBase:Deedree").region(const_r)
            act.b(True).s("MelvorBase:Deedree").b(True).s("MelvorBase:Deedree")
            comps.append(("Action", act.to_bytes()))
        if sk == "Agility":
            tw = BinWriter().i32(5)
            for i in range(5):
                tw.s(f"MelvorBase:Tech{i}").region(BinWriter().f64(500.0))
            comps.append(("Techniques", tw.to_bytes()))
            comps.append(("Action", BinWriter().b(False).b(False).b(False).to_bytes()))
        if sk == "Farming":
            plot_r = BinWriter().b(True).b(True).b(True).b(False).b(False).b(False).b(False).b(False)
            plot_r.i32(2).s("MelvorBase:PotatoSeed").queued_timer()
            fp = BinWriter().b(False).i64(1000).i32(1).s("MelvorBase:Allotment1").region(plot_r)
            comps.append(("Passive", fp.to_bytes()))
        if sk == "Ranching":
            if corrupt_ranching:
                comps.append(("Passive", b"\x01\xff"))
            else:
                rp = BinWriter().tick_timer().tick_timer().tick_timer().tick_timer()
                for _ in range(9):
                    rp.b(False)
                anim_r = BinWriter().b(False).f64(0.9).f64(1.0).f64(0.95).b(False).i32(2)
                anim_r.s("MelvorBase:WhiteChicken").i32(0).f64(120.0).f64(0.0).f64(5.0)
                enc_r = BinWriter().queued_timer().f64(0.95).i32(1).s("MelvorBase:Chicken").region(anim_r)
                enc_r.i32(0).queued_timer().i32(0)
                land_r = BinWriter().b(True).b(True).s("MelvorBase:Coop").region(enc_r)
                rp.i64(1000).i32(1).s("MelvorBase:Pasture1").region(land_r)
                comps.append(("Passive", rp.to_bytes()))
        entities.append(ent(f"MelvorBase:{sk}", comps))

    # Bank
    wallet = BinWriter().i32(1).i64(125_000).s("MelvorBase:GoldPieces").to_bytes()
    inv = BinWriter().i32(0).i32(1).i32(100).i32(0).i32(999999).b(True).b(True)
    bank_items = [
        ("MelvorBase:CopperOre", 4),
        ("MelvorBase:JunkTrinket", 2),
        ("MelvorBase:MagicLogs", 5),
        ("MelvorBase:CookedShrimp", 500),
    ]
    inv.i32(len(bank_items))
    for iid, qty in bank_items:
        inv.i32(qty).b(False).b(False).s(iid)
    inv.s("Main").i32(0).b(False)
    entities.append(ent("MelvorBase:Bank", [("Wallet", wallet), ("Inventory", inv.to_bytes())]))

    # Combat (with active StoneWall prayer +120 Armour!)
    plr = BinWriter().region(BinWriter().i32(300)).to_bytes()
    eq = BinWriter().i32(2)
    eq.s("MelvorBase:Weapon").region(BinWriter().i32(1).b(False).b(True).s("MelvorBase:BronzeSword"))
    eq.s("MelvorBase:Gloves").region(BinWriter().i32(1).b(False).b(True).s("MelvorBase:MagicGloves"))
    eq.i32(0)
    food = BinWriter().b(True).s("MelvorBase:CookedShrimp").to_bytes()
    pr_slot = BinWriter().b(True).s("MelvorBase:StoneWall").b(True).i32(1).s("MelvorBase:StoneWall")
    prayer = BinWriter().i32(1).s("MelvorBase:Primary").region(pr_slot).to_bytes()
    magic = BinWriter().b(False).b(False).b(False).b(False).to_bytes()
    entities.append(
        ent(
            "MelvorBase:Combat",
            [("Player", plr), ("Equipment", eq.to_bytes()), ("Food", food), ("Prayer", prayer), ("MagicSpells", magic)],
        )
    )

    # Slayer, Quests, Shop
    slayer_m = BinWriter().b(True).s("MelvorBase:GolbinGrunt").i32(25).i32(10).b(False).b(True)
    entities.append(ent("MelvorBase:Slayer", [("Tasks", BinWriter().i32(1).s("MelvorBase:EasySlayer").region(slayer_m).to_bytes())]))

    q_goal = BinWriter().f64(5.0).b(False).b(True)
    q_task = BinWriter().i32(1).s("0").region(q_goal).b(True).b(False).b(True).i32(1)
    q_step = BinWriter().i32(1).s("0").region(q_task).b(True).i32(1)
    q_rec = BinWriter().i32(1).i32(1).s("0").region(q_step)
    entities.append(ent("MelvorBase:Quests", [("Quests", BinWriter().i32(1).s("MelvorBase:SeedsOfSustenance").region(q_rec).to_bytes())]))

    shop = BinWriter().b(False).b(False).b(False).i32(0).i32(0).i32(0).to_bytes()
    entities.append(ent("MelvorBase:Shop", [("Shop", shop)]))

    w.i32(len(entities))
    for eb in entities:
        w.raw(eb)
    w.i32(1).s("MelvorBase:Combat").s("Action")
    return brotli.compress(w.to_bytes())


async def verify_mcp_stdio(env_overrides: dict[str, str]) -> list[str]:
    merged_env = {**os.environ, **env_overrides}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "melvor_mcp"],
        env=merged_env,
    )
    async with stdio_client(params) as (read_stream, write_stream), ClientSession(read_stream, write_stream) as session:
        await session.initialize()
        tools = await session.list_tools()
        by_name = {t.name: t for t in tools.tools}
        assert by_name["get_character_summary"].annotations is not None
        assert by_name["get_character_summary"].annotations.read_only_hint is True
        assert by_name["backup_saves_now"].annotations is not None
        assert by_name["backup_saves_now"].annotations.read_only_hint is False
        res = await session.call_tool("get_character_summary", {})
        assert not res.is_error, f"MCP tool call failed: {res}"
        return list(by_name.keys())


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        backup_dir = root / "backups"
        user_data = root / "userdata"
        saves_dir = user_data / "steam/76561198012345678/saves"
        saves_dir.mkdir(parents=True)
        pck_path = root / "Melvor2.pck"

        zh_po = '# comment\nmsgctxt "Item"\nmsgid "Copper Ore"\nmsgstr ""\n"铜矿石"\n'.encode()
        pck_path.write_bytes(
            build_fake_pck(
                {
                    "Data/Packages/MelvorBase.json": build_fake_melvor_pkg(),
                    "Locale/zh_CN.po": zh_po,
                }
            )
        )
        save0 = saves_dir / "save_0.sav"
        save1 = saves_dir / "save_1.sav"
        save1.write_bytes(build_fake_save("IronMalcs", "MelvorBase:Hardcore", corrupt_ranching=True))
        save0.write_bytes(build_fake_save("Aether", "MelvorBase:Standard"))
        os.utime(save1, (1_700_000_000, 1_700_000_000))
        os.utime(save0, (1_700_000_100, 1_700_000_100))

        os.environ["MELVOR_PCK_PATH"] = str(pck_path)
        os.environ["MELVOR_USER_DATA"] = str(user_data)
        os.environ["MELVOR_BACKUP_DIR"] = str(backup_dir)

        # 1. Steam libraryfolders.vdf multi-drive parsing
        fake_steam = root / "Steam"
        (fake_steam / "steamapps").mkdir(parents=True)
        (fake_steam / "steamapps/libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n  "0" { "path" "D:\\\\SteamLibrary" }\n  "1" { "path" "/run/media/mmcblk0p1/SteamLibrary" }\n}\n',
            encoding="utf-8",
        )
        libs = _steam_library_dirs([fake_steam])
        assert Path("D:\\SteamLibrary") in libs and Path("/run/media/mmcblk0p1/SteamLibrary") in libs

        # 2. Summary, Steam64 ID redaction, backup creation + per-slot deduplication
        summary = get_character_summary()
        assert summary["character"]["character_name"] == "Aether"
        assert "76561198012345678" not in summary["save_file"] and "<steam_id>" in summary["save_file"]
        assert len(summary["available_saves"]) == 2
        assert summary["auto_backup_created"] is not None

        summary_dup = get_character_summary()
        assert summary_dup["auto_backup_created"] is None, "Expected deduplicated auto-backup for same slot"

        # 3. Multi-character lookup by gamemode/name + independent per-slot auto-backup + component fault tolerance
        hc_summary = get_character_summary(save_id="Hardcore")
        assert hc_summary["character"]["character_name"] == "IronMalcs"
        assert hc_summary["auto_backup_created"] is not None, "Slot 0 cooldown must not block Slot 1 backup"
        assert any("MelvorBase:Ranching/Passive" in w for w in hc_summary.get("decode_warnings", []))

        # 4. Opt-out of auto-backups
        os.environ["MELVOR_BACKUP_INTERVAL_SEC"] = "0"
        save0.write_bytes(build_fake_save("AetherUpdated", "MelvorBase:Standard"))
        assert get_character_summary()["auto_backup_created"] is None
        os.environ.pop("MELVOR_BACKUP_INTERVAL_SEC", None)

        # 5. Bank, Skill, Mastery, Farming/Ranching, Active Bonuses
        bank = get_bank(limit=2)
        assert bank["match_count"] == 4 and bank["truncated"] is True and len(bank["items"]) == 2

        astro = get_skill_details("Astrology")
        assert astro["skill"]["level"] >= 1 and astro["skill"]["mastery_guild"]["total_tasks"] == 1

        mg = get_mastery_progress(limit=5)
        assert len(mg["skills"]) == 2 and len(mg["closest_tasks"]) == 2

        fr = get_farming_and_ranching(include_locked=True)
        assert len(fr["farming"]["plots"]) == 1 and len(fr["ranching"]["lands"]) == 1

        bonuses = get_active_bonuses()
        assert len(bonuses["astrology"]["constellations_with_progress"]) == 1
        assert len(bonuses["agility"]["techniques"]) == 5

        # 6. Bank cleanup + missing .pck safety guard
        cleanup = analyze_bank_cleanup()
        assert cleanup["summary"]["safe_to_sell_no_uses_stacks"] == 1
        assert cleanup["safe_to_sell_no_uses"][0]["item_id"] == "MelvorBase:JunkTrinket"
        assert cleanup["summary"]["needed_for_quests_or_shop_stacks"] == 1

        os.environ["MELVOR_PCK_PATH"] = str(root / "nonexistent.pck")
        try:
            analyze_bank_cleanup()
            raise AssertionError("Expected FileNotFoundError when Melvor2.pck is missing")
        except FileNotFoundError:
            pass
        finally:
            os.environ["MELVOR_PCK_PATH"] = str(pck_path)

        # 7. Crafting planner: chooses Lv 1 recipe over Lv 80 alternate & flags Quest prerequisite on Shop upgrade
        plan_gloves = plan_crafting("Mystic Gloves", quantity=1, subtract_owned_target=False)
        assert plan_gloves["target"]["id"] == "MelvorBase:MagicGloves"
        assert any(s["recipe_id"] == "MelvorBase:SmeltCopperBarLow" for s in plan_gloves["crafting_steps_in_order"])
        assert not plan_gloves["skill_gaps"]

        plan_shop = plan_crafting("IronPickaxeUpgrade")
        assert plan_shop["ready_to_complete"] is False
        assert any(p["type"] == "Quest" for p in plan_shop.get("unmet_prerequisites", []))

        plan_quest = plan_crafting("Seeds of Sustenance")
        assert plan_quest["target"]["category"] == "Quest"

        # 8. Combat AFK safety: safe against Golbin Grunt, prayer-dependent / poison warning against Tainted Treant
        safety_area = check_combat_safety("Golbin Forest")
        assert safety_area["afk_verdict"]["safe_from_oneshot"] is True
        assert safety_area["afk_verdict"]["overnight_8h_food_safe"] is True

        safety_treant = check_combat_safety("Tainted Treant")
        assert safety_treant["afk_verdict"]["safe_from_oneshot"] is True
        assert safety_treant["afk_verdict"]["safe_if_prayers_or_potions_expire"] is False
        assert safety_treant["afk_verdict"]["has_unmodeled_status_or_passive_effects"] is True
        assert safety_treant["afk_verdict"]["overnight_8h_food_safe"] is False

        safety_dungeon = check_combat_safety("Hobgolbin Camp")
        assert safety_dungeon["target"]["kind"] == "Dungeon" and len(safety_dungeon["enemies"]) == 2

        # 9. Combat, Quests, Search, Localization (.po), Manual Backups, and MCP stdio protocol
        combat = get_equipment_and_combat()
        assert combat["combat"]["current_hp"] == 300 and len(combat["equipment_slots"]) == 2

        quests_full = get_quests_and_shop(include_all_steps=True)
        assert len(quests_full["quests"][0]["steps"][0]["tasks"]) == 1

        gloves_hit = search_game_data("mystic gloves", category="Item", limit=5)
        assert any("sources" in r for r in gloves_hit["results"])

        os.environ["MELVOR_LOCALE"] = "zh-CN"
        assert DB.label("MelvorBase:CopperOre", "Item") == "铜矿石"
        zh_hit = search_game_data("铜矿石", category="Item", limit=3)
        assert any(r["id"] == "MelvorBase:CopperOre" for r in zh_hit["results"])
        os.environ.pop("MELVOR_LOCALE", None)
        assert DB.label("MelvorBase:CopperOre", "Item") == "Copper Ore"

        manual = backup_saves_now("selftest")
        assert manual["backed_up_count"] == 2
        listed = list_save_backups()
        assert listed["total_sav_backups"] >= 4

        mcp_tools = asyncio.run(
            verify_mcp_stdio(
                {
                    "MELVOR_PCK_PATH": str(pck_path),
                    "MELVOR_USER_DATA": str(user_data),
                    "MELVOR_BACKUP_DIR": str(backup_dir),
                }
            )
        )
        assert "get_character_summary" in mcp_tools and len(mcp_tools) == 14
        print(f"OK: synthetic suite passed ({len(mcp_tools)} MCP tools, multi-save + Hardcore safety verified)")


if __name__ == "__main__":
    main()
