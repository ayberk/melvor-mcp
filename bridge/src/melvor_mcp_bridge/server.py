# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from melvor_mcp_bridge.client import (
    clear_action_queue,
    get_action_queue,
    queue_action,
    remove_queued_action,
    start_action,
    stop_action,
)

READ_ONLY_TOOL = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
WRITE_TOOL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
DESTRUCTIVE_ACTION_TOOL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)


def create_server() -> MCPServer:
    instructions = (
        "Opt-in Melvor Idle 2 action-queue bridge tools (requires the local MelvorMcpBridge mod). "
        "Exposes get_action_queue, queue_action, remove_queued_action, clear_action_queue, "
        "start_action, and stop_action."
    )
    server = MCPServer("melvor-idle-2-bridge", instructions=instructions)
    server.tool(annotations=READ_ONLY_TOOL)(get_action_queue)
    for fn in (queue_action, remove_queued_action, start_action, stop_action):
        server.tool(annotations=WRITE_TOOL)(fn)
    server.tool(annotations=DESTRUCTIVE_ACTION_TOOL)(clear_action_queue)
    return server


def main() -> None:
    create_server().run()
