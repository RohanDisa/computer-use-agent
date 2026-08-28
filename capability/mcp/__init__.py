"""MCP package: typed front door over replay. No browser, no guardrails of its own."""

from .invoke import invoke, result_as_tool_content
from .tools import catalog, tool_name

__all__ = ["catalog", "invoke", "result_as_tool_content", "tool_name"]
