export MELVOR_BACKUP_DIR := justfile_directory() + "/backups"

# Run the read-only MCP server over stdio
mcp:
    uv run melvor-mcp

# Run the opt-in bridge MCP server over stdio
mcp-bridge:
    uv run --project bridge melvor-mcp-bridge

# Print live character summary JSON
summary:
    uv run melvor-mcp --summary

# Create an immediate manual save backup in ./backups/manual/
backup label="manual":
    uv run melvor-mcp --backup {{label}}

# Run end-to-end verification & Nix linters
check:
    statix check .
    deadnix --fail .
    alejandra --check .
    uv run python tests/test_melvor_mcp.py
    uv run python tests/test_packaging.py
    uv run --project bridge python bridge/tests/test_bridge.py
