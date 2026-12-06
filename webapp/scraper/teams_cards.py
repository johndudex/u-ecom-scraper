"""[wave-89] Pure MS Teams Adaptive Card builders — dict in, dict out, zero I/O.

LOCKED envelope (coordinator LIVE validation 2026-12-05: the owner's webhook
is a Power Automate workflow URL and exactly this shape returned HTTP 202;
the legacy O365 connector accepts the same envelope):

    {"type": "message",
     "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                      "content": {AdaptiveCard 1.4, msteams width Full}}]}

Rules (see docs/plans/wave89-teams-notifications-plan.md §1.3):
  - builders are PURE: no Django imports, no HTTP, no clocks — every input is
    an argument so unit tests are deterministic;
  - cards stay COMPACT for Teams mobile: one title TextBlock + one FactSet
    (+ at most one subtle note line);
  - accent color "Attention" only where the spec says red (maintenance ON,
    fail-heavy digest, any service down), "Good" for maintenance lifted,
    default (no color) otherwise;
  - never carry a webhook URL — the card has no notion of one.
"""

from __future__ import annotations

ATTACHMENT_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"


def _envelope(card: dict) -> dict:
    """The locked webhook payload — both connector generations render this."""
    return {
        "type": "message",
        "attachments": [{"contentType": ATTACHMENT_CONTENT_TYPE, "content": card}],
    }


def _title(text: str, color: str | None = None) -> dict:
    block: dict = {
        "type": "TextBlock",
        "text": text,
        "size": "Large",
        "weight": "Bolder",
        "wrap": True,
    }
    if color:
        block["color"] = color
    return block


def _facts(pairs: list[tuple[str, str]]) -> dict:
    return {
        "type": "FactSet",
        "facts": [{"title": title, "value": value} for title, value in pairs],
    }


def _note(text: str) -> dict:
    return {
        "type": "TextBlock",
        "text": text,
        "isSubtle": True,
        "size": "Small",
        "wrap": True,
    }


def _card(body: list[dict]) -> dict:
    return _envelope(
        {
            "type": "AdaptiveCard",
            "version": "1.4",
            "msteams": {"width": "Full"},
            "body": body,
        }
    )


def _human_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "n/a"
    minutes, secs = divmod(int(round(seconds)), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes}m"
    return f"{minutes}m {secs}s"


def maintenance_card(*, enabled: bool, actor: str, reason: str, when: str) -> dict:
    """The maintenance-lock flip card — both toggle paths send it."""
    if enabled:
        title = _title("Maintenance lock ENABLED", "Attention")
        reason_value = reason or "(none)"
    else:
        title = _title("Maintenance lock lifted", "Good")
        reason_value = "(none)"
    body = [
        title,
        _facts(
            [
                ("Actor", actor or "unknown"),
                ("Reason", reason_value),
                ("At", when),
            ]
        ),
    ]
    return _card(body)


def fail_heavy(stats: dict) -> bool:
    """Half of the day's jobs failed — the digest goes red. Comparison-free
    on empty data (no divide, no crash)."""
    failed = stats.get("failed", 0)
    created = stats.get("created", 0)
    return failed > 0 and failed * 2 >= created


def digest_card(*, stats: dict, window_label: str) -> dict:
    """The daily digest card. Source split: UI intake vs partner API vs MCP
    (DERIVED via McpToolCall correlation — disclosed in the card itself)."""
    accent = "Attention" if fail_heavy(stats) else None
    body = [
        _title(f"Daily digest — {window_label}", accent),
        _facts(
            [
                ("Created", str(stats.get("created", 0))),
                ("Completed", str(stats.get("completed", 0))),
                ("Failed", str(stats.get("failed", 0))),
                ("Avg duration", _human_duration(stats.get("avg_duration_s"))),
                ("UI", str(stats.get("ui", 0))),
                ("Partner API", str(stats.get("api", 0))),
                (
                    "MCP (derived)",
                    f"{stats.get('mcp', 0)} (derived; may under-count)",
                ),
            ]
        ),
    ]
    return _card(body)


def health_card(*, services: dict, generated_at: str, recovered: bool = False) -> dict:
    """The hourly health card — alert-only since wave-90 (sent when a service
    is off-green, plus ONE card on the bad→good transition). One fact per
    /api/health/ service check, the queue gauges, and the maintenance state."""
    facts: list[tuple[str, str]] = []
    any_down = False
    queue_gauges = {}
    maintenance_detail = "unknown"
    for name, check in services.items():
        label = (check or {}).get("label") or name
        status = (check or {}).get("status", "unknown")
        if status == "down":
            any_down = True
        if name == "queue":
            queue_gauges = (check or {}).get("gauges", {})
            facts.append((label, status))
        elif name == "maintenance_lock":
            maintenance_detail = (check or {}).get("detail", status)
            facts.append(("Maintenance", maintenance_detail))
        else:
            facts.append((label, status))
    depth = queue_gauges.get("celery_queue_depth")
    oldest = queue_gauges.get("oldest_pending_age_s")
    if depth is not None:
        facts.append(("Queue depth", str(depth)))
    if oldest is not None:
        facts.append(("Oldest pending", f"{oldest}s"))
    if recovered:
        accent = "Good"
        title = f"Health recovered — {generated_at}"
    else:
        accent = "Attention" if any_down else None
        title = f"Hourly health — {generated_at}"
    return _card(
        [
            _title(title, accent),
            _facts(facts),
        ]
    )
