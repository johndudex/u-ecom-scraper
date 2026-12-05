"""Wave-86 workstream B (B.2/C1 companion) — ApiKey admin surface.

[wave-87b RE-TARGET] the legacy ``admin_read`` column is REMOVED outright
(migration 0061 RemoveField; cross-user reads derive from the key owner's
superuser role). This file pins the column's ABSENCE:

  1. the changelist renders NO "admin read" column and the change form has
     no such field; POSTing a stale ``admin_read`` value cannot flip
     anything (the form has no such widget — the row saves unchanged);
  2. keys minted by the create_api_key management command (the deploy
     runbook mint path) belong to an active, non-superuser user (the mint
     path grants no role).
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


class TestApiKeyAdminColumnRemoved(TestCase):
    """[wave-87b] the legacy column is gone from every admin surface."""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            "w86-admin", "w86-admin@example.test", "pw"
        )

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_changelist_has_no_admin_read_column(self):
        changelist = self.client.get(reverse("admin:scraper_apikey_changelist"))
        self.assertEqual(changelist.status_code, 200)
        # Case-insensitive so verbose-name capitalization can't false-pass.
        lowered = changelist.content.decode("utf-8").lower()
        self.assertNotIn("admin read", lowered)

    def test_change_form_has_no_field_and_stale_post_is_ignored(self):
        key = _make_key()

        change = self.client.get(
            reverse("admin:scraper_apikey_change", args=[key.pk])
        )
        self.assertEqual(change.status_code, 200)
        form = change.content.decode("utf-8")
        self.assertNotIn('name="admin_read"', form)

        # Posting the (no longer existing) field cannot flip anything —
        # the form has no such widget, so the value is ignored and the
        # row saves with its own fields untouched.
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
        self.assertEqual(key.user_id, key.user.pk)
        self.assertEqual(key.prefix, "pk_w86ab")
        self.assertEqual(key.label, "wave-86 CI key")


class TestMintedPlainKeyDefaults(TestCase):
    """The command mint path (runbook step 5) mints a plain key."""

    def test_minted_key_plain_defaults(self):
        out = StringIO()
        call_command("create_api_key", "--user", "w86-minted", stdout=out)
        key = ApiKey.objects.get(user__username="w86-minted")
        self.assertTrue(key.user.is_active)
        self.assertFalse(key.user.is_superuser)
