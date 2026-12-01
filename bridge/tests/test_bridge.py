from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from melvor_mcp_bridge import client as bridge
from melvor_mcp_bridge.client import (
    bridge_url,
    resolve_action_target,
    validate_stop_condition,
)
from test_melvor_mcp import build_fake_melvor_pkg, build_fake_pck, build_fake_save


class MockBridgeState:
    def __init__(self, token: str, character_uuid: str) -> None:
        self.token = token
        self.character_uuid = character_uuid
        self.requests: list[tuple[str, str]] = []
        self.current_action: dict[str, Any] | None = None
        self.queue: list[dict[str, Any]] = []
        self.next_id = 1
        self.lock = threading.Lock()


def make_handler(state: MockBridgeState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def _auth_ok(self) -> bool:
            if self.headers.get("Authorization") != f"Bearer {state.token}":
                self._send(401, {"error": "Invalid or missing bearer token"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._auth_ok():
                return
            with state.lock:
                state.requests.append(("GET", self.path))
                if self.path == "/health":
                    self._send(
                        200,
                        {
                            "ok": True,
                            "bridge_version": "0.1.0",
                            "character_uuid": state.character_uuid,
                            "current_action": state.current_action,
                            "queue_length": len(state.queue),
                        },
                    )
                    return
                if self.path == "/queue":
                    self._send(
                        200,
                        {
                            "character_uuid": state.character_uuid,
                            "current_action": state.current_action,
                            "queue": list(state.queue),
                        },
                    )
                    return
            self._send(404, {"error": f"Unknown endpoint {self.path}"})

        def do_POST(self) -> None:
            if not self._auth_ok():
                return
            body = self._read_json()
            with state.lock:
                state.requests.append(("POST", self.path))
                if self.path == "/queue":
                    if body.get("character_uuid") != state.character_uuid:
                        self._send(409, {"error": "Active in-game character does not match requested character_uuid"})
                        return
                    eid = f"q_{state.next_id}"
                    state.next_id += 1
                    entry = {
                        "entry_id": eid,
                        "action": body["action"],
                        "stop_condition": body.get("stop_condition"),
                        "status": "queued",
                    }
                    if body.get("position") == "front":
                        state.queue.insert(0, entry)
                    else:
                        state.queue.append(entry)
                    self._send(200, {"ok": True, "entry": entry, "queue_length": len(state.queue)})
                    return
                if self.path == "/queue/clear":
                    cleared = len(state.queue)
                    state.queue.clear()
                    self._send(200, {"ok": True, "cleared": cleared})
                    return
                if self.path == "/action/start":
                    if body.get("character_uuid") != state.character_uuid:
                        self._send(409, {"error": "Active in-game character does not match requested character_uuid"})
                        return
                    state.current_action = body["action"]
                    self._send(200, {"ok": True, "current_action": state.current_action})
                    return
                if self.path == "/action/stop":
                    prev = state.current_action
                    state.current_action = None
                    self._send(200, {"ok": True, "stopped_action": prev})
                    return
            self._send(404, {"error": f"Unknown endpoint {self.path}"})

        def do_DELETE(self) -> None:
            if not self._auth_ok():
                return
            with state.lock:
                state.requests.append(("DELETE", self.path))
                if self.path.startswith("/queue/"):
                    eid = self.path.removeprefix("/queue/")
                    before = len(state.queue)
                    state.queue = [e for e in state.queue if e["entry_id"] != eid]
                    if len(state.queue) == before:
                        self._send(404, {"error": f"Queue entry {eid!r} not found"})
                        return
                    self._send(200, {"ok": True, "removed_entry_id": eid, "queue_length": len(state.queue)})
                    return
            self._send(404, {"error": f"Unknown endpoint {self.path}"})

    return Handler


async def verify_mcp_stdio(
    module: str,
    env_overrides: dict[str, str],
    *,
    call_queue: bool = False,
) -> dict[str, Any]:
    merged_env = {**os.environ, **env_overrides}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", module],
        env=merged_env,
    )
    async with stdio_client(params) as (read_stream, write_stream), ClientSession(read_stream, write_stream) as session:
        await session.initialize()
        tools = await session.list_tools()
        by_name = {t.name: t for t in tools.tools}
        if call_queue:
            qres = await session.call_tool(
                "queue_action",
                {
                    "skill": "Smithing",
                    "target": "Copper Bar",
                    "stop_type": "actions_count",
                    "stop_value": 10,
                },
            )
            assert not qres.is_error, f"queue_action failed: {qres}"
            gres = await session.call_tool("get_action_queue", {})
            assert not gres.is_error, f"get_action_queue failed: {gres}"
        return by_name


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        backup_dir = root / "backups"
        user_data = root / "userdata"
        saves_dir = user_data / "steam/76561198012345678/saves"
        saves_dir.mkdir(parents=True)
        pck_path = root / "Melvor2.pck"
        pck_path.write_bytes(build_fake_pck({"Data/Packages/MelvorBase.json": build_fake_melvor_pkg()}))

        save0 = saves_dir / "save_0.sav"
        save1 = saves_dir / "save_1.sav"
        save1.write_bytes(build_fake_save("IronMalcs", "MelvorBase:Hardcore"))
        save0.write_bytes(build_fake_save("Aether", "MelvorBase:Standard"))
        os.utime(save1, (1_700_000_000, 1_700_000_000))
        os.utime(save0, (1_700_000_100, 1_700_000_100))

        token_file = root / "bridge.token"
        token_file.write_text("secret-test-token\n", encoding="utf-8")

        char_uuid = "12345678-1234-5678-1234-567812345678"
        state = MockBridgeState("secret-test-token", char_uuid)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            tc = unittest.TestCase()
            os.environ["MELVOR_PCK_PATH"] = str(pck_path)
            os.environ["MELVOR_USER_DATA"] = str(user_data)
            os.environ["MELVOR_BACKUP_DIR"] = str(backup_dir)
            os.environ["MELVOR_BRIDGE_URL"] = f"http://127.0.0.1:{port}"
            os.environ["MELVOR_BRIDGE_TOKEN_FILE"] = str(token_file)

            # 1. Loopback-only URL validation
            for bad_url in ("http://192.168.1.10:47329", "https://localhost:47329", "https://example.com"):
                os.environ["MELVOR_BRIDGE_URL"] = bad_url
                with tc.assertRaisesRegex(ValueError, "loopback"):
                    bridge_url()
            os.environ["MELVOR_BRIDGE_URL"] = f"http://127.0.0.1:{port}"

            # 2. Missing / wrong token & unreachable bridge errors
            os.environ["MELVOR_BRIDGE_TOKEN_FILE"] = str(root / "missing.token")
            with tc.assertRaisesRegex(RuntimeError, "Bridge token file not found"):
                bridge.get_action_queue()

            os.environ["MELVOR_BRIDGE_TOKEN_FILE"] = str(token_file)
            token_file.write_text("wrong-token\n", encoding="utf-8")
            try:
                with tc.assertRaisesRegex(RuntimeError, "401"):
                    bridge.get_action_queue()
            finally:
                token_file.write_text("secret-test-token\n", encoding="utf-8")

            os.environ["MELVOR_BRIDGE_URL"] = f"http://127.0.0.1:{_unused_local_port()}"
            with tc.assertRaisesRegex(RuntimeError, "not reachable"):
                bridge.get_action_queue()
            os.environ["MELVOR_BRIDGE_URL"] = f"http://127.0.0.1:{port}"

            # 3. Action target & stop condition validation
            smith = resolve_action_target("Smithing", "Copper Bar")
            assert smith["target_id"] == "MelvorBase:SmeltCopperBarLow"
            hunt = resolve_action_target("Hunting", "Wild Chicken")
            assert hunt["target_id"] == "MelvorBase:WildChicken" and hunt["target_category"] == "HuntingAnimal"
            cbt = resolve_action_target("Combat", "Golbin Forest")
            assert cbt["target_id"] == "MelvorBase:GolbinForest" and cbt["target_category"] == "CombatArea"
            with tc.assertRaisesRegex(ValueError, "Smithing"):
                resolve_action_target("Woodcutting", "Copper Bar")

            sc_item = validate_stop_condition("item_quantity", "Copper Bar", 25)
            assert sc_item is not None and sc_item["item_id"] == "MelvorBase:CopperBar" and sc_item["quantity"] == 25
            with tc.assertRaisesRegex(ValueError, "Unsupported stop_type"):
                validate_stop_condition("bogus_mode")

            # 4. Hardcore combat safety gate (0 requests to bridge when blocked)
            req_before = len(state.requests)
            blocked = bridge.queue_action("Combat", "Tainted Treant", save_id="Hardcore")
            assert blocked.get("blocked") is True
            assert "Hardcore" in blocked["gamemode"]
            assert len(state.requests) == req_before

            # Override allowed when explicitly requested
            allowed_hc = bridge.queue_action("Combat", "Tainted Treant", save_id="Hardcore", allow_unsafe_combat=True)
            assert allowed_hc["ok"] is True

            # 5. Standard safe combat, skilling queue lifecycle, pre_action backup, and 409 mismatch
            safe_cbt = bridge.queue_action("Combat", "Golbin Forest", stop_type="duration_seconds", stop_value=600)
            assert safe_cbt["ok"] is True

            q_smith = bridge.queue_action(
                "Smithing",
                "Copper Bar",
                stop_type="item_quantity",
                stop_target="Copper Bar",
                stop_value=25,
                position="front",
            )
            assert q_smith["ok"] is True
            assert (backup_dir / "manual").exists()
            assert any("pre_action" in p.name for p in (backup_dir / "manual").glob("*.sav"))

            q_state = bridge.get_action_queue()
            assert len(q_state["queue"]) == 3
            assert q_state["queue"][0]["action"]["target_id"] == "MelvorBase:SmeltCopperBarLow"

            eid = q_state["queue"][0]["entry_id"]
            rem = bridge.remove_queued_action(eid)
            assert rem["ok"] is True and rem["queue_length"] == 2

            cleared = bridge.clear_action_queue()
            assert cleared["ok"] is True and cleared["cleared"] == 2

            started = bridge.start_action("Smithing", "Copper Bar")
            assert started["ok"] is True and started["current_action"]["target_id"] == "MelvorBase:SmeltCopperBarLow"
            stopped = bridge.stop_action()
            assert stopped["ok"] is True and stopped["stopped_action"]["target_id"] == "MelvorBase:SmeltCopperBarLow"

            state.character_uuid = "99999999-9999-9999-9999-999999999999"
            with tc.assertRaisesRegex(RuntimeError, "409"):
                bridge.start_action("Smithing", "Copper Bar")
            state.character_uuid = char_uuid

            # 6. MCP stdio separation: main melvor_mcp stays strictly 14 read-only tools,
            #    while melvor_mcp_bridge exposes the 6 action-queue tools
            base_env = {
                "MELVOR_PCK_PATH": str(pck_path),
                "MELVOR_USER_DATA": str(user_data),
                "MELVOR_BACKUP_DIR": str(backup_dir),
                "MELVOR_BRIDGE_URL": f"http://127.0.0.1:{port}",
                "MELVOR_BRIDGE_TOKEN_FILE": str(token_file),
            }
            main_tools = asyncio.run(verify_mcp_stdio("melvor_mcp", {**base_env, "MELVOR_ENABLE_ACTIONS": "1"}))
            assert len(main_tools) == 14 and "queue_action" not in main_tools

            bridge_tools = asyncio.run(verify_mcp_stdio("melvor_mcp_bridge", base_env, call_queue=True))
            expected_bridge = {
                "get_action_queue",
                "queue_action",
                "remove_queued_action",
                "clear_action_queue",
                "start_action",
                "stop_action",
            }
            assert set(bridge_tools.keys()) == expected_bridge
            assert bridge_tools["get_action_queue"].annotations.read_only_hint is True
            assert bridge_tools["queue_action"].annotations.read_only_hint is False
            assert bridge_tools["queue_action"].annotations.destructive_hint is False
            assert bridge_tools["clear_action_queue"].annotations.read_only_hint is False
            assert bridge_tools["clear_action_queue"].annotations.destructive_hint is True

            print("OK: bridge suite passed (14 read-only main MCP tools vs 6 bridge MCP tools, combat guard verified)")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
