"""Wave-86 workstream B (B.2/C1 companion) — ApiKey.admin_read is admin-only.

Workstream A lands the field (webapp/scraper/models.py + migration 0060)
and its admin surface (list_display + list_filter rows on ApiKeyAdmin).
These two tests pin the ADMIN side of that contract from the B lane:

  1. the flag is editable on the change form and visible as a changelist
     column/filter — grantable via Django admin only;
  2. keys minted by the create_api_key management command (the deploy
     runbook mint path) default to NOT admin-read — a partner key never
     starts with cross-user read power (mirrors
     tests/test_create_api_key_cmd.py).

RED until workstream A lands the field — the guardian sequences
verification, so that is expected mid-wave.
"""

from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from scraper.models import ApiKey


def _make_key(**kw):
    user = User.objects.create_user("w86-partner")
    kw.setdefault("user", user)
    kw.setdefault("prefix", "pk_w86ab")
    kw.setdefault("key_hash", ApiKey.hash_key("pk_" + "x" * 40))
    kw.setdefault("label", "wave-86 CI key")
    return ApiKey.objects.create(**kw)


class TestApiKeyAdminReadInAdmin(TestCase):
    """The flag is grantable via the Django admin, and only there."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            "w86-admin", "w86-admin@example.test", "pw"
        )

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_field_editable_in_change_form_and_visible_in_changelist(self):
        key = _make_key()

        changelist = self.client.get(reverse("admin:scraper_apikey_changelist"))
        self.assertEqual(changelist.status_code, 200)
        # Column header renders (list_display row) — case-insensitive so
        # the admin's verbose-name capitalization can't false-fail.
        lowered = changelist.content.decode("utf-8").lower()
        self.assertIn("admin read", lowered)

        change = self.client.get(
            reverse("admin:scraper_apikey_change", args=[key.pk])
        )
        self.assertEqual(change.status_code, 200)
        form = change.content.decode("utf-8")
        # Editable checkbox: rendered with its field name and NOT disabled
        # (readonly_fields render as plain text/disabled controls).
        self.assertIn('name="admin_read"', form)
        self.assertNotIn('name="admin_read" disabled', form)

        # The grant path actually works end to end: posting the flag
        # flips the row. (key_hash/created_at/last_used_at are
        # readonly_fields — excluded from the form, never posted.)
        resp = self.client.post(
            reverse("admin:scraper_apikey_change", args=[key.pk]),
            {
                "user": key.user.pk,
                "prefix": key.prefix,
                "label": key.label,
                "admin_read": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        key.refresh_from_db()
        self.assertTrue(key.admin_read)


class TestMintedKeysDefaultNotAdminRead(TestCase):
    """The command mint path (runbook step 5) never grants admin-read."""

    def test_minted_key_defaults_not_admin_read(self):
        out = StringIO()
        call_command("create_api_key", "--user", "w86-minted", stdout=out)
        key = ApiKey.objects.get(user__username="w86-minted")
        self.assertFalse(key.admin_read)
        self.assertTrue(key.user.is_active)
        self.assertFalse(key.user.is_superuser)
