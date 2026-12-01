#!/bin/sh
set -eu

OS=$(uname -s)
ARCH=$(uname -m)

case "$OS:$ARCH" in
  Darwin:arm64|Darwin:aarch64)
    ASSET="melvor-mcp-macos-arm64"
    ;;
  Linux:x86_64|Linux:amd64)
    ASSET="melvor-mcp-linux-x64"
    ;;
  *)
    echo "No standalone prebuilt binary for $OS ($ARCH)." >&2
    echo "Install with Python instead: pip install melvor-mcp && melvor-mcp --install" >&2
    echo "Or with uv: uvx --from git+https://github.com/ayberk/melvor-mcp melvor-mcp --install" >&2
    exit 1
    ;;
esac

if [ -n "${MELVOR_MCP_VERSION:-}" ]; then
  URL="https://github.com/ayberk/melvor-mcp/releases/download/${MELVOR_MCP_VERSION}/${ASSET}"
else
  URL="https://github.com/ayberk/melvor-mcp/releases/latest/download/${ASSET}"
fi

INSTALL_DIR="${MELVOR_MCP_INSTALL_DIR:-$HOME/.local/bin}"
DEST="$INSTALL_DIR/melvor-mcp"
TMP="${DEST}.tmp.$$"

mkdir -p "$INSTALL_DIR"
trap 'rm -f "$TMP"' EXIT INT TERM

echo "Downloading $ASSET from $URL..."
curl -fsSL "$URL" -o "$TMP"
chmod 0755 "$TMP"
mv "$TMP" "$DEST"
trap - EXIT INT TERM

echo "Installed melvor-mcp to $DEST"
"$DEST" --install "$@"
