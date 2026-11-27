"""mcp_service test suite — runs INSIDE the mcp_service container only
(fastmcp/mcp-2.x cannot exist in the django image by design, arch §8):

    docker compose exec -T mcp_service python -m pytest /app/mcp_service/tests/ -q
"""
