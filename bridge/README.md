# melvor-mcp-bridge (Optional Action Bridge)

`bridge/` houses an **optional, completely separate** action-queue MCP server (`melvor-mcp-bridge`) and companion C# mod (`MelvorMcpBridge`) for **Melvor Idle 2**.

The main [`melvor-mcp`](../README.md) server contains **zero** game-write or mod-control code and remains **strictly read-only**. Only users who intentionally install the companion mod **and** register `melvor-mcp-bridge` in their MCP client gain action control.

---

## What the Bridge Can Do

### MCP Tools (`6` tools)
- `get_action_queue` (`readOnlyHint: true`) — Check bridge health, loaded character UUID, active action, and pending queue steps.
- `queue_action` — Append (`back`) or prepend (`front`) a validated skill or combat action with an optional stop condition.
- `remove_queued_action` — Remove a pending entry from the queue by `entry_id`.
- `clear_action_queue` (`destructiveHint: true`) — Clear all pending entries in the queue.
- `start_action` — Immediately start a validated skill or combat action.
- `stop_action` — Stop the currently running action.

### Supported Skills & Targets
- **Gathering:** Woodcutting, Mining, Fishing, Thieving, Hunting (auto-selects an owned compatible trap or trapless if none is selected).
- **Artisan / Processing:** Smithing, Crafting, Fletching, Runecrafting, Beastcrafting, Cooking, Firemaking, Herblore.
- **Other Active Skills:** Agility (courses; picks a default path if none is selected), Astrology (constellations).
- **Combat:** Specific `Enemy`, `CombatArea`, or `Dungeon`.

### Supported Stop Conditions (for `queue_action`)
- **Manual / indefinite** (`""` or `"manual"`) — Run until stopped or until the game stops (e.g. bank full or out of materials).
- **`out_of_materials`** — Advance once the game stops the action because ingredients/supplies ran out.
- **`duration_seconds`** — Advance after *N* active seconds.
- **`actions_count`** — Advance after *N* completed action ticks/crafts/kills (or *N* Agility laps / Dungeon clears).
- **`skill_level`** — Advance once the target skill reaches level *N*.
- **`item_quantity`** — Advance once your Bank contains at least *N* of an item.

### What It Does *Not* Do
- Does **not** sell, delete, lock, or move bank items.
- Does **not** buy shop upgrades, swap equipment loadouts, equip food, or toggle Prayers/Spells.
- Does **not** harvest/replant Farming plots or manage Ranching enclosures.
- Does **not** edit `.sav` files or bypass game level, unlock, or material requirements (all actions invoke Melvor Idle 2's native managers).

---

## Safety & Security Model

- **Loopback-only HTTP/JSON:** `MelvorMcpBridge` listens exclusively on `127.0.0.1:47329` (configurable via `MELVOR_BRIDGE_URL`, restricted to `http://` on `127.0.0.1`, `localhost`, or `::1`).
- **Bearer token auth:** On startup, the mod generates a fresh 32-byte CSPRNG token (`0600` on macOS/Linux) at `~/.local/state/melvor-mcp/bridge.token` (or `%LOCALAPPDATA%\melvor-mcp\bridge.token`).
- **Character UUID lock (`409 Conflict`):** Mutating requests verify that the active in-game character UUID matches the save being inspected; per-character queues will never run on a different loaded character.
- **Pre-flight validation & backups:** Every `queue_action` / `start_action` validates `skill` and `target` against `Melvor2.pck`, creates a deduplicated `pre_action` `.sav` snapshot, and runs `check_combat_safety` to block unsafe Combat targets unless `allow_unsafe_combat=True`.

---

## Platform Support

While `melvor-mcp-bridge`, `MelvorMcpBridge.dll`, and the main read-only [`melvor-mcp`](../README.md) server are cross-platform (working across macOS, Windows, and Linux), upstream [`falorfrozen-cmd/MelvorModLoader`](https://github.com/falorfrozen-cmd/MelvorModLoader) currently ships prebuilt for **Windows (`win-x64`) only**. Running the live companion mod on macOS requires building `MelvorModLoader` yourself for `osx-arm64`/`osx-x64` and placing it inside `Melvor2.app/Contents/Resources/`.

---

## Setup

### 1. Build & Install the Companion C# Mod
Requires [.NET 10 SDK](https://dotnet.microsoft.com/) and [falorfrozen-cmd/MelvorModLoader](https://github.com/falorfrozen-cmd/MelvorModLoader) installed in your Melvor Idle 2 folder.

```bash
dotnet build bridge/MelvorMcpBridge/MelvorMcpBridge.csproj -c Release \
  -p:MelvorManagedDir="/path/to/MelvorManaged" \
  -p:MelvorModLoaderDll="/path/to/MelvorModLoader.dll"

# Copy ONLY MelvorMcpBridge.dll into Melvor Idle 2's mods/ folder:
mkdir -p "/path/to/Melvor Idle 2/mods/MelvorMcpBridge"
cp bridge/MelvorMcpBridge/bin/Release/net10.0/MelvorMcpBridge.dll "/path/to/Melvor Idle 2/mods/MelvorMcpBridge/"
```

*(Omitting `-p:MelvorModLoaderDll` builds cleanly against the compile-time reference declarations in [`MelvorModLoaderRef`](./MelvorModLoaderRef) for local development without touching your game directory.)*

### 2. Register `melvor-mcp-bridge` as a Separate MCP Server
Clone this repository locally and add `melvor-idle-2-bridge` alongside your existing read-only `melvor-idle-2` server:

```json
{
  "mcpServers": {
    "melvor-idle-2-bridge": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/melvor-mcp/bridge", "melvor-mcp-bridge"]
    }
  }
}
```

---

## Configuration (Optional)

`melvor-mcp-bridge` inherits all `MELVOR_*` environment variables from [`melvor-mcp`](../README.md#configuration-optional) (`MELVOR_USER_DATA`, `MELVOR_PCK_PATH`, `MELVOR_LOCALE`, `MELVOR_BACKUP_DIR`, `MELVOR_BACKUP_INTERVAL_SEC`) plus:

| Env Variable | Description |
| :--- | :--- |
| `MELVOR_BRIDGE_URL` | Override loopback bridge URL (default: `http://127.0.0.1:47329`; `http://` loopback only) |
| `MELVOR_BRIDGE_TOKEN_FILE` | Override path to the bridge session bearer token file |

---

## Architecture & Development

- [`PROTOCOL.md`](./PROTOCOL.md) — Local HTTP/JSON endpoints, schemas, and auth specification.
- [`MelvorMcpBridge/`](./MelvorMcpBridge) — C# companion mod (`ModEntry.cs`, `BridgeServer.cs`, `GameAdapter.cs`).
- [`src/melvor_mcp_bridge/`](./src/melvor_mcp_bridge) — Standalone Python MCP bridge package.
- [`tests/test_bridge.py`](./tests/test_bridge.py) — Mock-bridge & MCP stdio test suite (`uv run --project bridge python bridge/tests/test_bridge.py`).
