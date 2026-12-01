from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from melvor_mcp import db, server
from packaging.build_mcpb import build_mcpb, load_project_meta


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # 1. Auto-configure detected MCP clients without clobbering existing servers/keys
        claude_cfg = root / "Claude/claude_desktop_config.json"
        cursor_cfg = root / "cursor/mcp.json"
        antigravity_cfg = root / "gemini/config/mcp_config.json"

        cursor_cfg.parent.mkdir(parents=True)
        cursor_cfg.write_text(
            json.dumps({"theme": "dark", "mcpServers": {"other-server": {"command": "echo"}}}),
            encoding="utf-8",
        )
        claude_cfg.parent.mkdir(parents=True)

        paths = {
            "claude-desktop": claude_cfg,
            "cursor": cursor_cfg,
            "antigravity": antigravity_cfg,
        }
        spec = {"command": "/opt/bin/melvor-mcp"}
        res = server.install_mcp_clients("auto", config_paths=paths, server_spec=spec)
        installed_names = [item["client"] for item in res["installed"]]
        assert installed_names == ["claude-desktop", "cursor"], f"Unexpected auto targets: {installed_names}"
        assert not antigravity_cfg.exists()

        claude_data = json.loads(claude_cfg.read_text("utf-8"))
        assert claude_data["mcpServers"]["melvor-idle-2"] == spec

        cursor_data = json.loads(cursor_cfg.read_text("utf-8"))
        assert cursor_data["theme"] == "dark"
        assert cursor_data["mcpServers"]["other-server"] == {"command": "echo"}
        assert cursor_data["mcpServers"]["melvor-idle-2"] == spec

        # 2. Fallback to claude-desktop when no client directory exists yet
        fresh_paths = {
            "claude-desktop": root / "fresh_claude/claude_desktop_config.json",
            "cursor": root / "fresh_cursor/mcp.json",
        }
        fresh_res = server.install_mcp_clients("auto", config_paths=fresh_paths, server_spec=spec)
        assert [item["client"] for item in fresh_res["installed"]] == ["claude-desktop"]
        assert fresh_paths["claude-desktop"].is_file()

        # 3. Reject malformed non-object JSON without clobbering it
        bad_cfg = root / "bad/mcp.json"
        bad_cfg.parent.mkdir(parents=True)
        bad_cfg.write_text("[1, 2, 3]", encoding="utf-8")
        try:
            server.install_mcp_clients("cursor", config_paths={"cursor": bad_cfg}, server_spec=spec)
            raise AssertionError("Expected TypeError for non-object JSON config")
        except TypeError:
            pass
        assert bad_cfg.read_text("utf-8") == "[1, 2, 3]"

        # 4. Uninstall removes only melvor-idle-2 while preserving sibling servers
        rem = server.uninstall_mcp_clients("all", config_paths=paths)
        assert {item["client"] for item in rem["removed"]} == {"claude-desktop", "cursor"}
        cursor_after = json.loads(cursor_cfg.read_text("utf-8"))
        assert cursor_after["mcpServers"] == {"other-server": {"command": "echo"}}

        # 5. Frozen binary backup_dir() uses _state_root() instead of checking pyproject.toml
        prev_env = db.os.environ.pop("MELVOR_BACKUP_DIR", None)
        try:
            with patch.object(sys, "frozen", True, create=True):
                assert db.backup_dir() == db._state_root() / "melvor-mcp/backups"
        finally:
            if prev_env is not None:
                db.os.environ["MELVOR_BACKUP_DIR"] = prev_env

        # 6. .mcpb manifest & archive builder (darwin + win32)
        expected_version = str(load_project_meta()["version"])
        fake_mac_bin = root / "melvor-mcp-macos-arm64"
        fake_mac_bin.write_bytes(b"#!/bin/sh\necho ok\n")
        mac_mcpb = build_mcpb(fake_mac_bin, "darwin", root / "melvor-idle-2-macos.mcpb")
        with zipfile.ZipFile(mac_mcpb) as zf:
            names = set(zf.namelist())
            assert names == {"manifest.json", "bin/melvor-mcp"}
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["manifest_version"] == "0.3"
            assert manifest["version"] == expected_version
            assert manifest["server"]["type"] == "binary"
            assert manifest["server"]["entry_point"] == "bin/melvor-mcp"
            assert manifest["compatibility"] == {"platforms": ["darwin"]}
            bin_info = zf.getinfo("bin/melvor-mcp")
            assert (bin_info.external_attr >> 16) & 0o777 == 0o755

        fake_win_bin = root / "melvor-mcp-windows-x64.exe"
        fake_win_bin.write_bytes(b"MZ")
        win_mcpb = build_mcpb(fake_win_bin, "win32", root / "melvor-idle-2-windows.mcpb")
        with zipfile.ZipFile(win_mcpb) as zf:
            assert set(zf.namelist()) == {"manifest.json", "bin/melvor-mcp.exe"}
            win_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert win_manifest["server"]["mcp_config"]["command"] == "${__dirname}\\bin\\melvor-mcp.exe"

    print("OK: packaging suite passed (--install/--uninstall, frozen backup_dir, and .mcpb builder verified)")


if __name__ == "__main__":
    main()
