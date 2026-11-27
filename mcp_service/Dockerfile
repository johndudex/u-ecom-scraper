# mcp_service — FastMCP 4.2.6 server, HTTP seam to django (arch plan §8).
# Deliberately the leanest service image in the repo: no webapp/, no src/,
# no config/, no DB/redis clients — the service talks to django over HTTP
# ONLY (introspect + usage + /api/v1/*), so nothing from the Django stack
# can leak in or drift against it.
FROM python:3.12-slim

# curl = compose healthcheck; tini = PID 1 signal-forwarding + orphan reaping
# (house pattern: browser_service).
RUN apt-get update && apt-get install -y --no-install-recommends curl tini && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first for layer caching. `pip check` FAILS THE BUILD on any
# resolver conflict — the arch §7 drift defense (fastmcp's mcp 2.x pin must
# never silently drift).
COPY mcp_service/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && pip check

# Service code only — NEVER webapp/, src/, or config/ (HTTP seam, not DB).
# mcp_service/ruff.toml rides along inside the package so in-image lint
# enforces the same rule set as the repo gate (ruff defaults would fire
# EXE002/C408 on the 0777-moded DrvFs copies — a different lint than the
# project certifies with).
COPY mcp_service/ /app/mcp_service/

ENV PYTHONPATH=/app
EXPOSE 8003

CMD ["tini", "--", "uvicorn", "mcp_service.app:app", "--host", "0.0.0.0", "--port", "8003"]
