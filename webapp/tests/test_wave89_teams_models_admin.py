"""[wave-89] TeamsWebhook + TeamsDeliveryLog models, admin surface, retention.

The webhook URL is a capability secret (owner pastes it into admin post-merge;
Power Automate workflow URLs gate a Teams channel). The suite pins:

  1. masking — ``masked_url`` is the ONLY representation any admin GET ever
     renders (changelist AND change view; the McpTokenAdmin secret-exclusion
     precedent); the change form carries an optional ``new_url`` rotation
     field (blank = keep) instead of re-rendering the stored secret;
  2. a CLOSED field set on TeamsDeliveryLog (no payload creep, McpToolCall
     precedent) plus the retention sweep that keeps the log bounded;
  3. the migration exists (0062, additive) and ``__str__`` never leaks the URL;
  4. "Send digest now" / "Send test maintenance card" admin actions exist.

Run: docker compose exec -T django bash -lc "cd /app/webapp && pytest tests/test_wave89_teams_models_admin.py -q"
"""

from datetime import timedelta

from django.contrib.admin import AdminSite
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from scraper.models import TeamsDeliveryLog, TeamsWebhook

SECRET = (
    "https://prod-34.australiaSoutheast.logic.azure.com:443/workflows/"
    "abcdef0123456789/triggers/manual/paths/invoke?api-version=1&sp=/triggers/"
    "manual/run&sv=1.0&sig=ZZZsecretZZZ"
)


def _webhook(**kw):
    kw.setdefault("name", "owner-teams")
    kw.setdefault("url", SECRET)
    return TeamsWebhook.objects.create(**kw)


def _log(webhook, **kw):
    kw.setdefault("kind", "daily_digest")
    kw.setdefault("ok", True)
    return TeamsDeliveryLog.objects.create(webhook=webhook, **kw)


class TestTeamsWebhookModel(TestCase):
    def test_masked_url_shows_prefix_and_suffix_only(self):
        w = _webhook()
        self.assertEqual(w.masked_url, SECRET[:16] + "…" + SECRET[-6:])

    def test_masked_url_of_short_value_is_ellipsis(self):
        w = _webhook(url="https://x/aa")
        self.assertEqual(w.masked_url, "…")

    def test_str_is_name_only_never_url(self):
        w = _webhook()
        self.assertEqual(str(w), "owner-teams")
        self.assertNotIn("sig=", str(w))

    def test_field_set_pins_the_spec(self):
        fields = {f.name for f in TeamsWebhook._meta.fields}
        for expected in (
            "name",
            "url",
            "enabled",
            "notify_maintenance",
            "notify_daily_digest",
            "notify_health",
            "created_at",
        ):
            self.assertIn(expected, fields)

    def test_event_toggles_default_true(self):
        w = _webhook()
        self.assertTrue(w.enabled)
        self.assertTrue(w.notify_maintenance)
        self.assertTrue(w.notify_daily_digest)
        self.assertTrue(w.notify_health)


class TestTeamsDeliveryLogModel(TestCase):
    def test_closed_field_set_no_payload_columns(self):
        """[PIN] The delivery log stays lean: webhook FK + kind + ok +
        error_class + created_at. No URL, no card payload, ever."""
        fields = {f.name for f in TeamsDeliveryLog._meta.fields}
        self.assertEqual(
            fields,
            {"id", "webhook", "kind", "ok", "error_class", "created_at"},
        )

    def test_kind_choices_cover_the_three_card_types(self):
        choices = {c for c, _ in TeamsDeliveryLog._meta.get_field("kind").choices}
        self.assertEqual(choices, {"maintenance", "daily_digest", "health"})


class TestMigration0062(TestCase):
    def test_additive_migration_creates_both_models(self):
        from django.db import connection
        from django.db.migrations.loader import MigrationLoader

        loader = MigrationLoader(connection)
        names = [
            name
            for app, name in loader.graph.nodes
            if app == "scraper" and name.startswith("0062")
        ]
        self.assertTrue(names, "wave-89 migration 0062 missing")
        mig = loader.get_migration("scraper", sorted(names)[0])
        ops = str(mig.operations)
        self.assertIn("TeamsWebhook", ops)
        self.assertIn("TeamsDeliveryLog", ops)


class TestTeamsDeliveryLogRetention(TestCase):
    def test_old_rows_purged_new_rows_kept(self):
        from scraper.retention import _purge_teams_delivery_log

        w = _webhook()
        old = _log(w, ok=True)
        TeamsDeliveryLog.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        fresh = _log(w)
        self.assertEqual(_purge_teams_delivery_log(timezone.now()), 1)
        self.assertFalse(TeamsDeliveryLog.objects.filter(pk=old.pk).exists())
        self.assertTrue(TeamsDeliveryLog.objects.filter(pk=fresh.pk).exists())

    def test_nonpositive_window_disables_sweep(self):
        from django.test import override_settings
        from scraper.retention import _purge_teams_delivery_log

        w = _webhook()
        _log(w)
        with override_settings(RETENTION_DAYS_TEAMS_DELIVERY_LOG=0):
            self.assertEqual(_purge_teams_delivery_log(timezone.now()), 0)
        self.assertEqual(TeamsDeliveryLog.objects.count(), 1)

    def test_settings_wiring_default_is_30(self):
        # [wave-93.5 R5] the knob is now WIRED in settings.py (previously the
        # sweep only saw the getattr fallback); the default must stay 30.
        from django.conf import settings

        self.assertEqual(
            int(getattr(settings, "RETENTION_DAYS_TEAMS_DELIVERY_LOG", 30)), 30
        )


class TestTeamsAdminSurface(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            "w89-admin", "w89-admin@example.test", "pw"
        )

    def setUp(self):
        self.client.force_login(self.superuser)
        self.webhook = _webhook()

    def test_changelist_shows_masked_never_the_secret(self):
        resp = self.client.get(reverse("admin:scraper_teamswebhook_changelist"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn(SECRET[:16], body)
        self.assertIn(SECRET[-6:], body)
        self.assertNotIn(SECRET, body)

    def test_actions_listed_on_changelist(self):
        resp = self.client.get(reverse("admin:scraper_teamswebhook_changelist"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("Send digest now", body)
        self.assertIn("Send test maintenance card", body)

    def test_change_view_never_renders_the_secret(self):
        url = reverse("admin:scraper_teamswebhook_change", args=[self.webhook.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn(SECRET, body)
        self.assertIn(self.webhook.masked_url, body)
        self.assertIn('name="new_url"', body)

    def test_change_without_new_url_keeps_secret(self):
        url = reverse("admin:scraper_teamswebhook_change", args=[self.webhook.pk])
        resp = self.client.post(url, {"name": "owner-teams", "new_url": ""})
        self.assertEqual(resp.status_code, 302)
        self.webhook.refresh_from_db()
        self.assertEqual(self.webhook.url, SECRET)

    def test_change_with_new_url_rotates_secret(self):
        new = "https://outlook.office.com/webhook/rotated?sig=NEW"
        url = reverse("admin:scraper_teamswebhook_change", args=[self.webhook.pk])
        resp = self.client.post(url, {"name": "owner-teams", "new_url": new})
        self.assertEqual(resp.status_code, 302)
        self.webhook.refresh_from_db()
        self.assertEqual(self.webhook.url, new)

    def test_add_view_offers_url_entry(self):
        resp = self.client.get(reverse("admin:scraper_teamswebhook_add"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name="url"', resp.content.decode())

    def test_delivery_log_admin_is_read_only(self):
        from scraper.admin import TeamsDeliveryLogAdmin

        admin = TeamsDeliveryLogAdmin(TeamsDeliveryLog, AdminSite())
        req = RequestFactory().get("/")
        req.user = self.superuser
        self.assertFalse(admin.has_add_permission(req))
        self.assertFalse(admin.has_change_permission(req))

    def test_delivery_log_changelist_has_no_secret(self):
        _log(self.webhook, ok=False, error_class="ConnectError")
        resp = self.client.get(reverse("admin:scraper_teamsdeliverylog_changelist"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(SECRET, resp.content.decode())
