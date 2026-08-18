"""Exception hierarchy for the Hagent MCP server."""


class HagentMCPError(Exception):
    """Base exception for all Hagent MCP errors."""


class ToolError(HagentMCPError):
    """Error within a tool's business logic."""


class APIError(HagentMCPError):
    """Error calling the main-process HTTP API."""
