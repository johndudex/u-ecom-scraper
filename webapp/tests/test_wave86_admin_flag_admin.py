"""Wave-86 workstream B (B.2/C1 companion) — ApiKey.admin_read admin surface.

[wave-87 RE-TARGET] The two-tier permission model made admin_read a legacy
transition column: cross-user reads now derive from owner.is_superuser (OR
this grant, which keeps pre-wave keys working). The column stays visible as
a changelist column/filter (transition display) but is NO LONGER a form
decision — get_exclude removes it from the add/change forms. This file pins:

  1. the flag is still visible as a changelist column/filter, but the
     change form no longer renders an editable checkbox and posting it
     cannot flip the row;
  2. keys minted by the create_api_key management command (the deploy
     runbook mint path) default to NOT admin-read (unchanged legacy pin).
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
    """Legacy display only — no longer grantable from the form."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            "w86-admin", "w86-admin@example.test", "pw"
        )

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_field_display_only_not_grantable(self):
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
        # [wave-87] get_exclude: no editable checkbox on the form at all.
        self.assertNotIn('name="admin_read"', form)

        # Posting the (now unknown) field cannot flip the row — the form
        # has no such widget, so the value is ignored.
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
        self.assertFalse(key.admin_read)


class TestMintedKeysDefaultNotAdminRead(TestCase):
    """The command mint path (runbook step 5) never grants admin-read."""

    def test_minted_key_defaults_not_admin_read(self):
        out = StringIO()
        call_command("create_api_key", "--user", "w86-minted", stdout=out)
        key = ApiKey.objects.get(user__username="w86-minted")
        self.assertFalse(key.admin_read)
        self.assertTrue(key.user.is_active)
        self.assertFalse(key.user.is_superuser)
