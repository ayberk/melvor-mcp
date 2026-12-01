# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

SUPPORTED_PLATFORMS = ("darwin", "win32", "linux")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def load_project_meta(pyproject_path: Path | None = None) -> dict[str, Any]:
    path = pyproject_path or (_REPO_ROOT / "pyproject.toml")
    return tomllib.loads(path.read_text("utf-8")).get("project", {})


def build_manifest(
    version: str,
    description: str,
    platform: str,
    *,
    license_id: str = "AGPL-3.0-or-later",
    repo_url: str = "https://github.com/ayberk/melvor-mcp",
) -> dict[str, Any]:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Unsupported platform {platform!r}; expected one of {SUPPORTED_PLATFORMS}")
    bin_name = "melvor-mcp.exe" if platform == "win32" else "melvor-mcp"
    entry_point = f"bin/{bin_name}"
    cmd = f"${{__dirname}}\\bin\\{bin_name}" if platform == "win32" else f"${{__dirname}}/{entry_point}"
    return {
        "manifest_version": "0.3",
        "name": "melvor-idle-2",
        "display_name": "Melvor Idle 2",
        "version": version,
        "description": description,
        "author": {"name": "Ayberk Yilmaz", "url": "https://github.com/ayberk"},
        "license": license_id,
        "repository": {"type": "git", "url": repo_url},
        "compatibility": {"platforms": [platform]},
        "server": {
            "type": "binary",
            "entry_point": entry_point,
            "mcp_config": {
                "command": cmd,
                "args": [],
                "env": {
                    "MELVOR_LOCALE": "${user_config.locale}",
                    "MELVOR_USER_DATA": "${user_config.user_data}",
                    "MELVOR_PCK_PATH": "${user_config.pck_path}",
                    "MELVOR_BACKUP_INTERVAL_SEC": "${user_config.backup_interval_sec}",
                },
            },
        },
        "user_config": {
            "locale": {
                "type": "string",
                "title": "Game Locale",
                "description": "Translation .po locale loaded from Melvor2.pck (e.g. en_GB, zh_CN).",
                "default": "en_GB",
                "required": False,
            },
            "user_data": {
                "type": "directory",
                "title": "Melvor Save Directory Override",
                "description": "Leave empty for automatic Steam/Proton/Flatpak discovery.",
                "default": "",
                "required": False,
            },
            "pck_path": {
                "type": "file",
                "title": "Melvor2.pck Path Override",
                "description": "Leave empty for automatic Steam library discovery.",
                "default": "",
                "required": False,
            },
            "backup_interval_sec": {
                "type": "string",
                "title": "Auto-Backup Interval (Seconds)",
                "description": "Minimum seconds between automatic per-slot .sav backups (0 to disable).",
                "default": "300",
                "required": False,
            },
        },
    }


def build_mcpb(
    binary: Path,
    platform: str,
    output: Path,
    *,
    validate_with_mcpb: bool = False,
    pyproject_path: Path | None = None,
) -> Path:
    if not binary.is_file():
        raise FileNotFoundError(f"Binary not found: {binary}")
    meta = load_project_meta(pyproject_path)
    manifest = build_manifest(
        version=str(meta.get("version", "0.1.0")),
        description=str(meta.get("description", "Read-only MCP server for Melvor Idle 2")),
        platform=platform,
        license_id=str(meta.get("license", "AGPL-3.0-or-later")),
        repo_url=str((meta.get("urls") or {}).get("Repository", "https://github.com/ayberk/melvor-mcp")),
    )
    bin_name = "melvor-mcp.exe" if platform == "win32" else "melvor-mcp"
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        manifest_path = stage / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        bin_dir = stage / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        staged_bin = bin_dir / bin_name
        shutil.copy2(binary, staged_bin)
        if os.name != "nt":
            staged_bin.chmod(0o755)

        if validate_with_mcpb:
            npx = shutil.which("npx") or shutil.which("npx.cmd")
            if not npx:
                raise RuntimeError("`npx` is required when --validate-with-mcpb is set")
            subprocess.run(
                [npx, "--yes", "@anthropic-ai/mcpb", "pack", str(stage), str(output.resolve())],
                check=True,
            )
            return output

        tmp_out = output.with_suffix(output.suffix + ".tmp")
        with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for src, arcname, mode in (
                (manifest_path, "manifest.json", 0o100644),
                (staged_bin, f"bin/{bin_name}", 0o100755 if platform != "win32" else 0o100644),
            ):
                zi = zipfile.ZipInfo.from_file(src, arcname)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = mode << 16
                zf.writestr(zi, src.read_bytes())
        os.replace(tmp_out, output)
    return output


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build a .mcpb Claude Desktop extension bundle for melvor-mcp")
    parser.add_argument("--binary", required=True, type=Path, help="Path to standalone melvor-mcp executable")
    parser.add_argument("--platform", required=True, choices=SUPPORTED_PLATFORMS, help="Target MCPB platform")
    parser.add_argument("--output", required=True, type=Path, help="Destination .mcpb path")
    parser.add_argument(
        "--validate-with-mcpb",
        action="store_true",
        help="Validate and pack via `npx @anthropic-ai/mcpb pack`",
    )
    args = parser.parse_args(argv)
    out = build_mcpb(args.binary, args.platform, args.output, validate_with_mcpb=args.validate_with_mcpb)
    print(f"Built {out}")


if __name__ == "__main__":
    main()
