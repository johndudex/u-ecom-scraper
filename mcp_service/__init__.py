"""mcp_service — FastMCP 4.2.6 MCP server for the partner API (W4 skeleton).

Package name is ``mcp_service`` (underscore), NEVER bare ``mcp`` — the bare
name would shadow the MCP SDK package the server depends on (house naming
trap, arch plan §8). Talks to django exclusively over the internal HTTP seam
(``scratch/mcp/plan_contract.md``); no DB, no Django imports, no webapp deps.
"""
