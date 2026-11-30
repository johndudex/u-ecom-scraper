"""W1 [mcp-dashboard] — 7-day ping-row retention fold (plan §4c, §5).

RED-first: written BEFORE ``RETENTION_DAYS_MCP_PING_ROWS`` and
``_purge_mcp_ping_rows`` exist (plan §6 W1).

"Record but hide, clear after 7 days": the WRITE path is untouched — ping
rows land verbatim (the last test pins it through the real seam view
/api/mcp/usage/); hiding happens at read (W3), purging at age (here).
Real calls keep the 90-day window.
"""

import json
import secrets as _secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from scraper import mcp_usage, retention
from scraper.models import ApiKey, McpToken, McpToolCall

PURGE_SECRET = "ci-ping-purge-secret-4f2b1c"
USAGE_URL = "/api/mcp/usage/"


def _token(name="CI purge token"):
    User = get_user_model()
    user, _ = User.objects.get_or_create(username="agg-purge")
    raw_api = "pk_" + _secrets.token_urlsafe(32)
    key = ApiKey.objects.create(
        user=user,
        prefix=raw_api[:8],
        key_hash=ApiKey.hash_key(raw_api),
        label=f"mcp-pairing: {name}",
    )
    raw = "mcp_" + _secrets.token_urlsafe(32)
    return McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret="gAAAA-ci-cipher-stand-in",
        created_by=user,
    )


def _aged_call(token, tool, days_old, ok=True, error_class=""):
    """Backdated-created_at idiom (test_mcp_seam.py:630-638, file
    untouched): create, then update created_at — auto_now_add never fires
    on UPDATE."""
    call = McpToolCall.objects.create(
        token=token,
        tool=tool,
        ok=ok,
        error_class=error_class,
        latency_ms=5,
        call_id=f"purge-{_secrets.token_hex(6)}",
    )
    McpToolCall.objects.filter(pk=call.pk).update(
        created_at=timezone.now() - timedelta(days=days_old)
    )
    return call


@override_settings(RETENTION_DAYS_MCP_PING_ROWS=7, RETENTION_DAYS_MCP_TOOL_CALLS=90)
class TestPingPurgeFold(TestCase):
    def test_seven_day_window_attribution_and_no_overpurge(self):
        token = _token()
        ping8 = _aged_call(token, "__list__", days_old=8)
        ping6 = _aged_call(token, "__list__", days_old=6)
        real8 = _aged_call(token, "check_site", days_old=8)
        real89 = _aged_call(token, "get_job_status", days_old=89)
        ping91 = _aged_call(token, "__resources_list__", days_old=91)

        # Dry-run preview: counts, deletes nothing.
        dry = retention.purge_retention(dry_run=True)
        self.assertEqual(dry["mcp_ping_rows_expired"], 2)
        self.assertEqual(McpToolCall.objects.count(), 5)

        report = retention.purge_retention()

        self.assertEqual(report["mcp_ping_rows_purged"], 2)
        # sec-F3 attribution pin: the 91d ping ALSO matched the 90d
        # selector, but the ping fold runs FIRST — the tool-call sweep
        # reports 0 for that row.
        self.assertEqual(report["mcp_tool_calls_purged"], 0)

        self.assertFalse(McpToolCall.objects.filter(pk=ping8.pk).exists())
        self.assertFalse(McpToolCall.objects.filter(pk=ping91.pk).exists())
        self.assertTrue(
            McpToolCall.objects.filter(pk=ping6.pk).exists(), "6d ping kept"
        )
        self.assertTrue(
            McpToolCall.objects.filter(pk=real8.pk).exists(),
            "8d REAL row kept — no over-purge into the 90d window",
        )
        self.assertTrue(
            McpToolCall.objects.filter(pk=real89.pk).exists(),
            "89d real row is the 90d sweep's business, not this fold's",
        )
        self.assertEqual(McpToolCall.objects.count(), 3)

    @override_settings(RETENTION_DAYS_MCP_PING_ROWS=0)
    def test_kill_switch_disables_both_legs(self):
        token = _token()
        old_ping = _aged_call(token, "__list__", days_old=8)

        # BOTH legs off (sec-F6): the preview reports 0 AND the purge
        # returns 0 — a disabled knob never previews a count either.
        dry = retention.purge_retention(dry_run=True)
        self.assertEqual(dry["mcp_ping_rows_expired"], 0)

        report = retention.purge_retention()
        self.assertEqual(report["mcp_ping_rows_purged"], 0)
        self.assertTrue(McpToolCall.objects.filter(pk=old_ping.pk).exists())


@override_settings(
    MCP_SERVICE_SECRET=PURGE_SECRET,
    MCP_SEAM_ALLOWED_CIDRS="127.0.0.1/32,::1/128",
    RETENTION_DAYS_MCP_TOOL_CALLS=90,
)
class TestWritePathStillRecordsPings(TestCase):
    """Record-but-hide, both legs: the seam write path is untouched by
    this wave — a ping row POSTed through the real view still lands
    verbatim; the default read surface hides it at the aggregation
    layer."""

    def test_ping_row_posted_through_seam_still_stored(self):
        token = _token()
        rows = [
            {
                "token_id": token.pk,
                "tool": "__list__",
                "ok": True,
                "error_class": "",
                "latency_ms": 3,
                "call_id": "purge-write-1",
            }
        ]
        resp = self.client.post(
            USAGE_URL,
            data=json.dumps({"calls": rows}),
            content_type="application/json",
            headers={"X-MCP-Service-Secret": PURGE_SECRET},
            REMOTE_ADDR="127.0.0.1",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"accepted": 1, "dropped": 0})
        self.assertTrue(
            McpToolCall.objects.filter(
                call_id="purge-write-1", tool="__list__"
            ).exists(),
            "ping row stored verbatim — the write side does not change",
        )
        # Hide leg (read-side default, aggregation layer).
        self.assertFalse(
            mcp_usage.calls_queryset().filter(call_id="purge-write-1").exists()
        )
        self.assertTrue(
            mcp_usage.calls_queryset(include_pings=True)
            .filter(call_id="purge-write-1")
            .exists()
        )
