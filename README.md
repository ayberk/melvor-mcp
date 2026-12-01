# melvor-mcp

Give Claude, Codex, Cursor, Antigravity, or any MCP client **read-only** access to your **Melvor Idle 2** characters, bank, and the full in-game database—with **no mod loader**, **zero save/achievement risk**, and **automatic save backups**.

Tested on macOS and Windows, and supports Linux (native, Flatpak, and Steam Proton / Steam Deck).

### What you can ask
Anything, really! Here are some prompts I've used myself:

- *"Look through my bank—what's safe to sell for GP vs needed for quests or upgrades?"*
- *"Where do Mystic Gloves come from, and what raw materials am I missing to craft them?"*
- *"Can my Hardcore character AFK Hobgolbin Camp overnight with my current gear and food?"*
- *"What's the fastest upgrade I can craft or buy right now with my skill levels and materials?"*

### Will this corrupt my save, disable Steam achievements, or mark my character as modded?
No. `melvor-mcp` is strictly read-only against your game installation and only answers questions—it cannot play the game or modify saves.

- **No mods, zero game modification:** Never touches `Melvor2.exe` / `Melvor2.app`, Steamworks, Steam achievements, or Melvor Cloud. Strictly read-only against Melvor's files, so game patches never corrupt your save.
- **Live 10s sync (even offline, across all characters):** *Melvor Idle 2* autosaves locally every 10 seconds—your AI sees your current action, levels, gear, and bank whether the game is open or closed, and you can switch characters by name or gamemode (e.g. *"Check my Hardcore save"*).
- **Always matches the current Early Access patch:** Reads item stats, crafting recipes, drop tables, quests, and shop upgrades straight out of your local `Melvor2.pck`—no waiting on outdated wikis.
- **Automatic save backups (opt-out supported):** Quietly keeps up to 200 deduplicated rolling snapshots of your `.sav` files in its own state directory (`MELVOR_BACKUP_INTERVAL_SEC=0` to disable).
- **Privacy-aware output:** Automatically masks your OS home username and Steam64 ID in tool responses and `--summary` output.

---

## Install

Requires *Melvor Idle 2* installed via Steam (no `uv`, Python, or `git` needed for the standalone options):

### Claude Desktop (1-Click Bundle, No Terminal)

1. Download the `.mcpb` file for your OS from [GitHub Releases](https://github.com/ayberk/melvor-mcp/releases/latest) (`melvor-idle-2-macos-arm64.mcpb`, `melvor-idle-2-windows-x64.mcpb`, or `melvor-idle-2-linux-x64.mcpb`).
2. Double-click it (or drag it into **Claude Desktop → Settings → Extensions**).

### Quick Install — macOS, Linux, or Windows (No `uv` / No Python)

Downloads the standalone executable and runs `melvor-mcp --install` to auto-configure Claude Desktop, Cursor, or Antigravity:

**macOS / Linux:**

```bash
curl -fsSL https://raw.githubusercontent.com/ayberk/melvor-mcp/main/packaging/install.sh | sh
```

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/ayberk/melvor-mcp/main/packaging/install.ps1 | iex
```

*(Run `melvor-mcp --uninstall` anytime to remove `melvor-idle-2` from those client configs.)*

### Python (`pip` or `uvx`)

If you already have Python 3.11+ or [uv](https://docs.astral.sh/uv/):

```bash
# With pip (or pipx):
pip install melvor-mcp && melvor-mcp --install

# Or update later:
pip install -U melvor-mcp
```

<details>
<summary>Manual JSON config (Claude Desktop, Cursor, Antigravity)</summary>

- **Claude Desktop (Windows):** `%APPDATA%\Claude\claude_desktop_config.json`
- **Claude Desktop (macOS):** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Cursor:** `~/.cursor/mcp.json`
- **Antigravity:** `~/.gemini/config/mcp_config.json`

```json
{
  "mcpServers": {
    "melvor-idle-2": {
      "command": "uvx",
      "args": ["melvor-mcp"]
    }
  }
}
```

> **Tip:** After a *Melvor Idle 2* Early Access update, use `"melvor-mcp@latest"` (or `["--from", "git+https://github.com/ayberk/melvor-mcp", "melvor-mcp"]` for unreleased `main`).

</details>

### Claude Code

```bash
claude mcp add --scope user melvor-idle-2 -- uvx melvor-mcp
# Or if installed via standalone binary / pip:
claude mcp add --scope user melvor-idle-2 -- melvor-mcp
```

### OpenAI Codex

```bash
codex mcp add melvor-idle-2 -- uvx melvor-mcp
```

### Local Clone or Nix

```bash
git clone https://github.com/ayberk/melvor-mcp
uv run --directory ./melvor-mcp melvor-mcp --summary

# Or with Nix Flakes:
nix run github:ayberk/melvor-mcp -- --summary
```

---

## Included MCP Tools

All query tools advertise MCP `readOnlyHint: true` so clients don't nag for confirmation on every question, and accept an optional `save_id` matching save slot, character name, or gamemode.

- `get_character_summary` — Active skill/action, currencies, all skill levels/XP, HP/gear/Slayer overview, passive Farming/Ranching status, quest & shop counts, and all local save slots.
- `get_bank` — Search/filter bank tabs, item stacks, and GP sell values.
- `analyze_bank_cleanup` — *"Safe to sell?"* hoarder analyzer: cross-references every bank stack against uncompleted Quest costs, unpurchased Shop upgrades, `ItemUpgrade` paths, and crafting recipes.
- `plan_crafting` — Recursive net shopping & crafting planner for any Item, `ItemUpgrade`, Recipe, Shop upgrade, or Quest—subtracts what's already in your Bank/Wallet and highlights skill level or quest prerequisites.
- `check_combat_safety` — *"Can I AFK this overnight?"* survival calculator against any Enemy, Combat Area, or Dungeon. Models Protection Ratings, Combat Triangle, Armour Break, Auto-Eat threshold, unbuffed baseline (if Prayers/potions run out overnight), and food hours. *(Note: Status effects like Stun/Freeze damage multipliers and Burn/Bleed/Poison DoTs are listed as warnings rather than simulated—always double-check in-game on Hardcore!)*
- `get_skill_details` — Skill XP/progress, Mastery Guild summary, equipped skill toolbelt items, unlocked pets, and skill recipes.
- `get_mastery_progress` — Mastery Guild ranks, points, and tasks closest to completion across all skills.
- `get_farming_and_ranching` — Passive Farming plots (crops, growth timers, ready harvests, compost/watering/automation) and Ranching enclosures (animals, hunger, maintenance, sickness, pets, timers).
- `get_active_bonuses` — Active Combat Prayers, Magic Spells/Imbuements, Combat & Skill Toolbelts, unlocked Astrology constellation nodes, Agility techniques/courses, and bonus Farming plots.
- `get_equipment_and_combat` — Equipped gear, Prayers/Spells, all equipment slots (with unlock requirements), loadouts, combat toolbelt, food, and Slayer tasks.
- `get_quests_and_shop` — Quest progress (including active step tasks, goal counters, and required costs) and purchased shop upgrades.
- `search_game_data` — Multi-word search across all game registries (items, slots, recipes, monster drops, shop upgrades) with crafting/shop sources attached.
- `backup_saves_now` / `list_save_backups` — Trigger an immediate save snapshot or list existing backups (`~/.local/state/melvor-mcp/backups` on macOS/Linux, `%LOCALAPPDATA%\melvor-mcp\backups` on Windows).

### Optional Action Bridge (`bridge/`)

`melvor-mcp` itself contains **zero** write or action-execution code and always runs **strictly read-only** (14 read-only/backup tools).

If you explicitly want your AI to start, stop, or queue actions in-game, see [`bridge/README.md`](./bridge/README.md) for the separate, opt-in `melvor-mcp-bridge` MCP server and companion C# mod (`MelvorMcpBridge` via Melvor Mod Loader).

## Configuration (Optional)

| Env Variable | Description |
| :--- | :--- |
| `MELVOR_USER_DATA` | Override *Melvor Idle 2* save directory (auto-detected across Steam libraries, Proton `3794500`, & Flatpak) |
| `MELVOR_PCK_PATH` | Override path to `Melvor2.pck` (auto-detected across Steam `libraryfolders.vdf` drives) |
| `MELVOR_LOCALE` | Game translation `.po` locale loaded from `Melvor2.pck` (e.g. `en_GB`, `zh_CN`) |
| `MELVOR_BACKUP_DIR` | Override directory where save snapshots are stored |
| `MELVOR_BACKUP_INTERVAL_SEC` | Minimum seconds between automatic per-slot backups (default: `300`; set `0` to disable) |

## Disclaimer & License

Unofficial community project—not affiliated with, endorsed, or sponsored by Games by Malcs or Jagex. *Melvor Idle 2* and its game data belong to their respective owners; no game files or assets are distributed in this repository (everything is read locally from your own Steam installation).

Copyright (C) 2026 Ayberk Yilmaz — Licensed under the [GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later)](./LICENSE).
