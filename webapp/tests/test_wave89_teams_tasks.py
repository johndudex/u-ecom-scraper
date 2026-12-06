"""[wave-89] Teams delivery tasks, toggle hooks, digest math, health reuse.

Pins:
  1. BOTH maintenance toggle paths (intake view + admin save_model) fire the
     notification task, gated on a REAL flip (no double-card on repeat POSTs),
     and tolerate a dead broker (fire-and-forget guarantee);
  2. digest math (created/completed/failed/avg duration + UI vs partner-API vs
     MCP-derived via the M-corr McpToolCall correlation, window 90s);
  3. send_card delivery logging (ok / error_class) with the webhook URL never
     logged;
  4. hourly health calls the /api/health/ CHECK FUNCTIONS (not HTTP), via the
     call-time checks-dict so module-global patches bite;
  5. beat entries (13:30 UTC digest, 3600s health) routed to the events queue.

Run: docker compose exec -T django bash -lc "cd /app/webapp && pytest tests/test_wave89_teams_tasks.py -q"
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import httpx
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from scraper.models import (
    MaintenanceLock,
    McpToken,
    McpToolCall,
    ScrapeJob,
    TeamsDeliveryLog,
    TeamsWebhook,
)

AJAX = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


def _webhook(**kw):
    kw.setdefault("name", "hook")
    kw.setdefault("url", "https://example.invalid/webhook?sig=SECRETVALUE")
    return TeamsWebhook.objects.create(**kw)


def _job(**kw):
    kw.setdefault("url", "https://example.com/item")
    job = ScrapeJob.objects.create(**kw)
    stamps = {}
    for f in ("created_at", "started_at", "completed_at"):
        if f in kw:
            stamps[f] = kw[f]
    if stamps:
        ScrapeJob.objects.filter(pk=job.pk).update(**stamps)
        job.refresh_from_db()  # created_at is auto_now_add — re-read stamps
    return job


class TestMaintenanceHooks(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser(
            "w89tasks", "w89tasks@example.test", "pw"
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_intake_enable_fires_the_task(self):
        with patch("scraper.tasks.teams_notify_maintenance") as task:
            resp = self.client.post(
                reverse("intake_maintenance"),
                {"enabled": "1", "reason": "w89 window"},
                **AJAX,
            )
        self.assertEqual(resp.status_code, 200)
        task.delay.assert_called_once()
        args = task.delay.call_args
        self.assertTrue(args.args[0] if args.args else args.kwargs.get("enabled"))
        self.assertEqual(
            args.args[1] if args.args else args.kwargs.get("actor"), "w89tasks"
        )
        self.assertEqual(
            args.args[2] if args.args else args.kwargs.get("reason"), "w89 window"
        )

    def test_intake_repeat_enable_does_not_double_card(self):
        with patch("scraper.tasks.teams_notify_maintenance") as task:
            self.client.post(
                reverse("intake_maintenance"), {"enabled": "1", "reason": "x"}, **AJAX
            )
            self.client.post(
                reverse("intake_maintenance"), {"enabled": "1", "reason": "x"}, **AJAX
            )
        self.assertEqual(task.delay.call_count, 1)

    def test_intake_lift_fires_with_cleared_reason(self):
        lock = MaintenanceLock.load()
        lock.enabled = True
        lock.reason = "held"
        lock.save()
        with patch("scraper.tasks.teams_notify_maintenance") as task:
            resp = self.client.post(
                reverse("intake_maintenance"), {"enabled": "0"}, **AJAX
            )
        self.assertEqual(resp.status_code, 200)
        task.delay.assert_called_once()
        args = task.delay.call_args
        self.assertFalse(args.args[0] if args.args else args.kwargs.get("enabled"))

    def test_admin_flip_fires_the_task(self):
        lock = MaintenanceLock.load()
        url = reverse("admin:scraper_maintenancelock_change", args=[lock.pk])
        data = {
            "enabled": "on",
            "reason": "w89 admin flip",
            "events-TOTAL_FORMS": "0",
            "events-INITIAL_FORMS": "0",
            "events-MIN_NUM_FORMS": "0",
            "events-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        }
        with patch("scraper.tasks.teams_notify_maintenance") as task:
            resp = self.client.post(url, data)
        self.assertEqual(resp.status_code, 302)
        task.delay.assert_called_once()
        args = task.delay.call_args
        actor = args.args[1] if args.args else args.kwargs.get("actor")
        self.assertEqual(actor, self.user.username)

    def test_admin_non_flip_save_does_not_fire(self):
        lock = MaintenanceLock.load()
        url = reverse("admin:scraper_maintenancelock_change", args=[lock.pk])
        data = {
            "reason": "just a note",
            "events-TOTAL_FORMS": "0",
            "events-INITIAL_FORMS": "0",
            "events-MIN_NUM_FORMS": "0",
            "events-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        }
        with patch("scraper.tasks.teams_notify_maintenance") as task:
            resp = self.client.post(url, data)
        self.assertEqual(resp.status_code, 302)
        task.delay.assert_not_called()

    def test_dead_broker_never_breaks_the_toggle(self):
        from scraper.tasks import queue_teams_maintenance

        with patch(
            "scraper.tasks.teams_notify_maintenance",
            **{"delay.side_effect": ConnectionError("broker down")},
        ):
            queue_teams_maintenance(True, "jj", "r")  # must not raise
        lock = MaintenanceLock.load()
        lock.enabled = False
        lock.save()
        with patch(
            "scraper.tasks.teams_notify_maintenance",
            **{"delay.side_effect": ConnectionError("broker down")},
        ):
            resp = self.client.post(
                reverse("intake_maintenance"), {"enabled": "1", "reason": "y"}, **AJAX
            )
        self.assertEqual(resp.status_code, 200)


class TestDigestMath(TestCase):
    def test_digest_stats_window_sources_and_derived_mcp(self):
        from scraper.teams import compute_digest_stats

        now = timezone.now()
        _job(
            created_via="intake",
            status=ScrapeJob.STATUS_COMPLETED,
            created_at=now - timedelta(hours=2),
            started_at=now - timedelta(hours=1, minutes=54),
            completed_at=now - timedelta(hours=1),
        )  # 3240s
        _job(
            created_via="intake",
            status=ScrapeJob.STATUS_COMPLETED,
            created_at=now - timedelta(hours=3),
            started_at=now - timedelta(hours=2, minutes=30),
            completed_at=now - timedelta(hours=2),
        )  # 1800s
        j3 = _job(
            created_via="api",
            status=ScrapeJob.STATUS_COMPLETED,
            created_at=now - timedelta(hours=1),
            started_at=now - timedelta(minutes=55),
            completed_at=now - timedelta(minutes=50),
        )  # 300s; MCP-derived below
        j4 = _job(
            created_via="api",
            status=ScrapeJob.STATUS_FAILED,
            created_at=now - timedelta(minutes=30),
        )
        _job(
            created_via="intake",
            status=ScrapeJob.STATUS_COMPLETED,
            created_at=now - timedelta(hours=25),
            started_at=now - timedelta(hours=24, minutes=50),
            completed_at=now - timedelta(hours=24, minutes=40),
        )  # outside the window
        token = McpToken.objects.create(prefix="w89", key_hash="w89-hash-1")
        McpToolCall.objects.create(token=token, tool="create_job", ok=True)
        McpToolCall.objects.filter(token=token, tool="create_job").update(
            created_at=j3.created_at + timedelta(seconds=20)
        )
        McpToolCall.objects.create(token=token, tool="restart_job", ok=True)
        McpToolCall.objects.filter(token=token, tool="restart_job").update(
            created_at=j4.created_at + timedelta(seconds=20)
        )  # wrong tool: must NOT make j4 mcp-derived

        stats = compute_digest_stats(now=now)

        self.assertEqual(stats["created"], 4)
        self.assertEqual(stats["completed"], 3)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["avg_duration_s"], 1780.0)
        self.assertEqual(stats["ui"], 2)
        self.assertEqual(stats["api"], 1)
        self.assertEqual(stats["mcp"], 1)

    def test_digest_task_targets_only_opted_in_enabled_webhooks(self):
        send = _webhook(name="send", notify_daily_digest=True)
        _webhook(name="no-digest", notify_daily_digest=False)
        _webhook(name="disabled", enabled=False, notify_daily_digest=True)
        with patch("scraper.tasks.teams_send_card") as send_task:
            from scraper.tasks import teams_daily_digest

            teams_daily_digest()
        ids = [
            call.kwargs.get("webhook_id") or call.args[0]
            for call in send_task.delay.call_args_list
        ]
        self.assertEqual(ids, [send.id])

    def test_explicit_webhook_ids_override_the_toggle(self):
        target = _webhook(name="explicit", notify_daily_digest=False)
        _webhook(name="untargeted")
        with patch("scraper.tasks.teams_send_card") as send_task:
            from scraper.tasks import teams_daily_digest

            teams_daily_digest(webhook_ids=[target.id])
        ids = [
            call.kwargs.get("webhook_id") or call.args[0]
            for call in send_task.delay.call_args_list
        ]
        self.assertEqual(ids, [target.id])

    def test_digest_envelope_is_a_valid_adaptive_card(self):
        """House test reality: the container env pins DJANGO_SETTINGS_MODULE
        to config.settings, so celery eager is OFF here — assert at the task
        boundary (patched teams_send_card), never via an eager side effect."""
        _webhook(name="hook")
        with patch("scraper.tasks.teams_send_card") as send_task:
            from scraper.tasks import teams_daily_digest

            teams_daily_digest()
        envelope = send_task.delay.call_args.kwargs["envelope"]
        self.assertEqual(envelope["type"], "message")
        content = envelope["attachments"][0]["content"]
        self.assertEqual(content["version"], "1.4")
        self.assertIn("Daily digest", content["body"][0]["text"])


class TestSendCard(TestCase):
    def setUp(self):
        self.webhook = _webhook()
        self.envelope = {"type": "message", "attachments": []}

    def test_2xx_writes_ok_row(self):
        from scraper.teams import send_card

        with patch("scraper.teams.httpx.post") as post:
            post.return_value = MagicMock(status_code=202)
            send_card(self.webhook.id, "daily_digest", self.envelope)
        row = TeamsDeliveryLog.objects.get()
        self.assertTrue(row.ok)
        self.assertEqual(row.error_class, "")
        self.assertEqual(row.kind, "daily_digest")
        self.assertEqual(row.webhook_id, self.webhook.id)

    def test_transport_error_writes_error_row_without_leaking_url(self):
        from scraper.teams import send_card

        with (
            patch(
                "scraper.teams.httpx.post",
                side_effect=httpx.ConnectError("refused"),
            ),
            self.assertLogs("scraper.teams", level="WARNING") as logs,
        ):
            send_card(self.webhook.id, "health", self.envelope)
        row = TeamsDeliveryLog.objects.get()
        self.assertFalse(row.ok)
        self.assertEqual(row.error_class, "ConnectError")
        for line in logs.output:
            self.assertNotIn("SECRETVALUE", line)
            self.assertNotIn(self.webhook.url, line)

    def test_non_2xx_writes_bad_status_row(self):
        from scraper.teams import send_card

        with patch("scraper.teams.httpx.post") as post:
            post.return_value = MagicMock(status_code=400)
            send_card(self.webhook.id, "maintenance", self.envelope)
        row = TeamsDeliveryLog.objects.get()
        self.assertFalse(row.ok)
        self.assertEqual(row.error_class, "bad_status")


class TestHourlyHealth(TestCase):
    def test_health_task_reuses_check_functions_not_http(self):
        _webhook(name="hook", notify_health=True)
        down = {"status": "down", "latency_ms": 1, "detail": "boom"}
        up = {"status": "up", "latency_ms": 1, "detail": "OK"}
        with (
            patch("scraper.views._check_db", return_value=up),
            patch("scraper.views._check_redis", return_value=down),
            patch("scraper.views._check_celery_worker", return_value=up),
            patch("scraper.views._check_celery_beat", return_value=up),
            patch("scraper.views._check_browser_service", return_value=up),
            patch("scraper.views._check_file_master", return_value=up),
            patch("scraper.views._check_mcp_service", return_value=up),
            patch(
                "scraper.views._check_queue",
                return_value={
                    "status": "up",
                    "latency_ms": 1,
                    "gauges": {"celery_queue_depth": 0},
                },
            ),
            patch(
                "scraper.views._check_maintenance_lock",
                return_value={"status": "up", "latency_ms": 0, "detail": "off"},
            ),
            patch("scraper.tasks.teams_send_card") as send_task,
        ):
            from scraper.tasks import teams_hourly_health

            teams_hourly_health()
        envelope = send_task.delay.call_args.kwargs["envelope"]
        content = envelope["attachments"][0]["content"]
        self.assertEqual(content["version"], "1.4")
        assert any(el.get("color") == "Attention" for el in content["body"]), (
            "a down service must turn the card red"
        )

    def _patch_all(self, status="up", detail="OK"):
        up = {"status": status, "latency_ms": 1, "detail": detail}
        return [
            patch("scraper.views._check_db", return_value=up),
            patch("scraper.views._check_redis", return_value=up),
            patch("scraper.views._check_celery_worker", return_value=up),
            patch("scraper.views._check_celery_beat", return_value=up),
            patch("scraper.views._check_browser_service", return_value=up),
            patch("scraper.views._check_file_master", return_value=up),
            patch("scraper.views._check_mcp_service", return_value=up),
            patch(
                "scraper.views._check_queue",
                return_value={
                    "status": "up",
                    "latency_ms": 1,
                    "gauges": {"celery_queue_depth": 0},
                },
            ),
            patch(
                "scraper.views._check_maintenance_lock",
                return_value={"status": "up", "latency_ms": 0, "detail": "off"},
            ),
        ]

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_steady_state_green_sends_nothing(self):
        """[wave-90] quiet-unless-bad: an all-green tick sends NO card."""
        _webhook(name="hook", notify_health=True)
        from django.core.cache import cache

        cache.clear()
        from contextlib import ExitStack

        from scraper.tasks import teams_hourly_health

        with ExitStack() as st:
            for p_ in self._patch_all():
                st.enter_context(p_)
            with patch("scraper.tasks.teams_send_card") as send_task:
                teams_hourly_health()
        send_task.delay.assert_not_called()

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_bad_then_recovery_then_silence(self):
        """[wave-90] one alert while bad, ONE recovery card on the bad→good
        transition, silence after — the standard ops cadence."""
        _webhook(name="hook2", notify_health=True)
        from django.core.cache import cache

        cache.clear()
        from contextlib import ExitStack

        from scraper.tasks import teams_hourly_health

        with ExitStack() as st:
            for p_ in self._patch_all(status="down", detail="boom"):
                st.enter_context(p_)
            with patch("scraper.tasks.teams_send_card") as send_task:
                teams_hourly_health()
        self.assertEqual(send_task.delay.call_count, 1)  # the alert

        with ExitStack() as st:
            for p_ in self._patch_all():
                st.enter_context(p_)
            with patch("scraper.tasks.teams_send_card") as send_task:
                teams_hourly_health()
        self.assertEqual(send_task.delay.call_count, 1)  # the recovery card
        envelope = send_task.delay.call_args.kwargs["envelope"]
        title = envelope["attachments"][0]["content"]["body"][0]["text"]
        self.assertIn("recovered", title)

        with ExitStack() as st:
            for p_ in self._patch_all():
                st.enter_context(p_)
            with patch("scraper.tasks.teams_send_card") as send_task:
                teams_hourly_health()
        send_task.delay.assert_not_called()  # steady green: silence


class TestBeatAndRouting(TestCase):
    def test_digest_entry_at_1330_utc(self):
        entry = settings.CELERY_BEAT_SCHEDULE["teams-daily-digest"]
        cron = entry["schedule"]
        self.assertEqual(entry["task"], "scraper.tasks.teams_daily_digest")
        self.assertEqual(cron.hour, {13})  # celery crontab fields are sets
        self.assertEqual(cron.minute, {30})

    def test_health_entry_hourly(self):
        entry = settings.CELERY_BEAT_SCHEDULE["teams-hourly-health"]
        self.assertEqual(entry["schedule"], 3600.0)
        self.assertEqual(entry["task"], "scraper.tasks.teams_hourly_health")

    def test_all_teams_tasks_route_to_events_queue(self):
        for task in (
            "scraper.tasks.teams_send_card",
            "scraper.tasks.teams_notify_maintenance",
            "scraper.tasks.teams_daily_digest",
            "scraper.tasks.teams_hourly_health",
        ):
            self.assertEqual(settings.CELERY_TASK_ROUTES[task], "events")
