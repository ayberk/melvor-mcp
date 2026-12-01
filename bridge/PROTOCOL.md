# MelvorMcpBridge Local HTTP/JSON Protocol

`MelvorMcpBridge` exposes a strictly local HTTP/JSON control surface on loopback only so the separate opt-in `melvor-mcp-bridge` MCP server can drive an in-game Action Queue without editing `.sav` files.

## Transport & Security

- **Bind address:** `http://127.0.0.1:47329/` (overridable via `MELVOR_BRIDGE_URL`, which `melvor-mcp` restricts to `http://` on `127.0.0.1`, `localhost`, or `::1`).
- **Authentication:** Every request must include:
  ```text
  Authorization: Bearer <token>
  ```
  On startup, `MelvorMcpBridge` generates a 32-byte CSPRNG URL-safe token and writes it to:
  - **macOS / Linux:** `$XDG_STATE_HOME/melvor-mcp/bridge.token` (default `~/.local/state/melvor-mcp/bridge.token`, mode `0600`)
  - **Windows:** `%LOCALAPPDATA%\melvor-mcp\bridge.token`
  - Overridable in both mod & client via `MELVOR_BRIDGE_TOKEN_FILE`.
- **Character lock (`409 Conflict`):** Mutating endpoints (`POST /queue`, `POST /action/start`) require `character_uuid` matching the currently loaded in-game character; otherwise the bridge returns `409`.
- **Error envelope:** Any `4xx`/`5xx` response returns JSON `{"error": "<message>"}`.

## Action & Stop-Condition Schemas

### `ActionSpec`

Validated against `Melvor2.pck` by `melvor-mcp` before sending:

```json
{
  "skill_id": "MelvorBase:Smithing",
  "skill": "Smithing",
  "target_category": "ArtisanRecipe",
  "target_id": "MelvorBase:SmeltCopperBarLow",
  "target_name": "Copper Bar"
}
```

For Combat, `skill_id` is `"MelvorBase:Combat"` and `target_category` is `"Enemy"`, `"CombatArea"`, or `"Dungeon"`.

### `StopCondition` (`null` or object)

- `null` — Run indefinitely / until manually stopped.
- `{"type": "out_of_materials"}` — Advance queue when the active action stops because required ingredients/runes/ammo/food ran out.
- `{"type": "duration_seconds", "seconds": 600}` — Advance after elapsed active seconds.
- `{"type": "actions_count", "count": 50}` — Advance after N completed action ticks/crafts/kills.
- `{"type": "skill_level", "skill_id": "MelvorBase:Smithing", "skill": "Smithing", "level": 40}` — Advance once the skill reaches `level`.
- `{"type": "item_quantity", "item_id": "MelvorBase:CopperBar", "item_name": "Copper Bar", "quantity": 100}` — Advance once bank + inventory quantity of `item_id` is `>= quantity`.

## Endpoints

### `GET /health`

Returns bridge status, loaded character UUID, active action, and queue depth.

```json
{
  "ok": true,
  "bridge_version": "0.1.0",
  "character_uuid": "12345678-1234-5678-1234-567812345678",
  "current_action": { "...": "ActionSpec or null" },
  "queue_length": 2
}
```

### `GET /queue`

Returns active action and all pending queue entries (`"status"` is `"active"` or `"queued"`).

```json
{
  "character_uuid": "12345678-1234-5678-1234-567812345678",
  "current_action": { "...": "ActionSpec or null" },
  "queue": [
    {
      "entry_id": "q_1",
      "action": { "...": "ActionSpec" },
      "stop_condition": { "type": "item_quantity", "item_id": "MelvorBase:CopperBar", "item_name": "Copper Bar", "quantity": 25 },
      "status": "queued"
    }
  ]
}
```

### `POST /queue`

Request:

```json
{
  "character_uuid": "12345678-1234-5678-1234-567812345678",
  "action": { "...": "ActionSpec" },
  "stop_condition": null,
  "position": "back"
}
```

`position` is `"back"` (append) or `"front"` (insert next). Response: `{"ok": true, "entry": {...}, "queue_length": 1}`.

### `DELETE /queue/{entry_id}`

Removes a queued entry by `entry_id`. Response: `{"ok": true, "removed_entry_id": "q_1", "queue_length": 0}` (or `404`).

### `POST /queue/clear`

Clears all pending entries in the queue. Response: `{"ok": true, "cleared": 2}`.

### `POST /action/start`

Request:

```json
{
  "character_uuid": "12345678-1234-5678-1234-567812345678",
  "action": { "...": "ActionSpec" }
}
```

Starts the action immediately via the game's native skill/combat start method. Response: `{"ok": true, "current_action": {...}}`.

### `POST /action/stop`

Stops the currently running action. Response: `{"ok": true, "stopped_action": {...}}`.
