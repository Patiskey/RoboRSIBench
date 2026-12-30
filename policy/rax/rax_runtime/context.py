"""In-process Context matching upstream RAX ``auto_research_agent/api/runtime.py::Context``."""

from __future__ import annotations

import json
import types
from collections.abc import Callable
from typing import Any

# Only A-class robot perception, actuation, and metered VLM tools are ever reachable
# from compiled controllers or skills. Workspace mutation and reset tools are excluded.
ROBOT_CONTEXT_TOOLS = frozenset(
    {
        "robot_status",
        "robot_observe",
        "robot_pixel_to_position",
        "robot_read_sensor",
        "robot_plan_ee",
        "robot_plan_motion",
        "robot_execute_plan",
        "robot_set_gripper",
        "robot_step_joints",
        "robot_hold",
        "robot_base_is_free",
        "robot_base_navigate",
        "vlm_generate",
    }
)


class InProcessContext:
    """In-process drop-in replacement for RAX's ``api.runtime.Context``.

    Upstream RAX controllers and skill entries declare ``def main(ctx, ...)`` and invoke
    ``ctx.call("<tool>", **arguments)`` expecting the raw MCP dict
    ``{"content": [...], "isError": False}`` and a ``RuntimeError("MCP tool failed: ...")``
    on failure. Because RoboRSIBench's seccomp filter forbids creating ``AF_UNIX`` sockets
    and nesting ``bwrap``, this class bridges directly into the same in-process tool
    dispatcher used by the loopback MCP server, gated by a disposable capability token.
    """

    def __init__(
        self,
        dispatcher: Callable[[str, str, dict[str, Any]], dict[str, Any]],
        *,
        token: str,
        allowed_tools: frozenset[str] = ROBOT_CONTEXT_TOOLS,
    ):
        self._dispatcher = dispatcher
        self._token = token
        self._allowed = frozenset(allowed_tools) & ROBOT_CONTEXT_TOOLS
        self._revoked = False

    def revoke(self) -> None:
        self._revoked = True

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Invoke one authorized robot or VLM tool and return its MCP result dict."""
        if self._revoked:
            raise RuntimeError("MCP tool failed: controller context has expired")
        if tool not in self._allowed:
            raise RuntimeError(
                f"MCP tool failed: tool {tool!r} is not permitted inside a controller or skill"
            )
        result = self._dispatcher(self._token, tool, arguments)
        if not isinstance(result, dict):
            raise RuntimeError(f"MCP tool failed: invalid response for {tool!r}")
        if result.get("isError"):
            text = self.text(result) or "unknown tool error"
            raise RuntimeError(f"MCP tool failed: {text}")
        return result

    @staticmethod
    def text(result: dict[str, Any]) -> str:
        """Extract the first text block from an MCP CallToolResult dict."""
        for block in result.get("content", ()):
            if isinstance(block, dict) and block.get("type") == "text":
                return str(block.get("text", ""))
        return ""

    @classmethod
    def json(cls, result: dict[str, Any]) -> Any:
        """Parse the first text block of an MCP CallToolResult dict as JSON."""
        return json.loads(cls.text(result))


def build_api_runtime_shim() -> tuple[types.ModuleType, types.ModuleType]:
    """Build synthetic ``api`` and ``api.runtime`` modules exposing ``Context``."""
    api_pkg = types.ModuleType("api")
    api_pkg.__path__ = []  # mark as namespace-like package
    runtime_mod = types.ModuleType("api.runtime")
    runtime_mod.Context = InProcessContext  # type: ignore[attr-defined]
    api_pkg.runtime = runtime_mod  # type: ignore[attr-defined]
    return api_pkg, runtime_mod
