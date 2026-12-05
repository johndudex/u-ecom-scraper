"""Wave 87 Phase C: seam + WSS gateway admin read parity (S8 / S10).

Normative: docs/plans/2026-12-04-permission-simplification-design.md
(surfaces S8 ``mcp_seam.py:_introspect_token``, S10
``event_gateway/gateway.py``).

S8  an ADMIN-owned paired MCP token introspects ACTIVE at the seam (the
    superuser-owner refusal is deleted; active-owner still required).
S10 the WSS gateway authenticates admin principals: ``verify_api_key`` /
    ``check_ws_token`` return the admin bit alongside the user id and
    ``_job_row``/``build_snapshot``/``handle_control`` accept it as a
    cross-user READ wildcard (the gateway is read-only by construction —
    mutating routes unaffected; non-admin tenancy byte-identical).

SPLIT-HOME NOTE: the S10 tests live in
``event_gateway/test_protocol.py`` (the gateway's own suite) because the
gateway dials REAL Postgres+Redis with raw psycopg — the Django-side
batch runs on the sqlite in-memory test DB, where psycopg cannot dial.
That file also carries the ``test_superuser_key_allowed`` retarget.

RED-FIRST NOTE: written BEFORE the implementation — the admin-allow
tests fail with the refusal body while the non-admin / inactive-owner
byte-identity pins already pass (they pin SURVIVING behavior).

Run (NEVER concurrently with the full gate):
  docker compose exec -T django bash -c \
    'cd /app/webapp && python -m pytest /app/tests/test_wave87_perm_gateway_seam.py -q'
"""
from __future__ import annotations

import os
import secrets
import sys
from urllib.parse import urlencode

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from cryptography.fernet import Fernet  # noqa: E402

pytestmark = [pytest.mark.django_db]

SEAM_SECRET = "ci-w87-seam-secret"
# Fresh per import; only tests see it (settings fixture below).
TEST_PAIRING_KEY = Fernet.generate_key().decode()

INTROSPECT_URL = "/api/mcp/introspect/"
INACTIVE_BODY = b'{"active": false}'


def _make_paired_token(owner, name="CI w87 token", **kw):
    """Mint a token with a REAL paired ApiKey + real Fernet cipher.

    Mirrors webapp/tests/test_mcp_seam.py:_make_paired_token. Returns
    (token, raw_mcp_token, raw_paired_api_key).
    """
    from scraper.mcp_pairing import encrypt_paired_key
    from scraper.models import ApiKey, McpToken

    raw_api = "pk_" + secrets.token_urlsafe(32)
    key = ApiKey.objects.create(
        user=owner, prefix=raw_api[:8], key_hash=ApiKey.hash_key(raw_api)
    )
    raw = "mcp_" + secrets.token_urlsafe(32)
    token = McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret=encrypt_paired_key(raw_api),
        **kw,
    )
    return token, raw, raw_api


def _svc_user(username, superuser=False, active=True):
    from django.contrib.auth.models import User

    u = User.objects.create_user(username=username, password="x", is_superuser=superuser)
    if not active:
        u.is_active = False
        u.save()
    return u


def _introspect(client, raw, secret=SEAM_SECRET, remote="127.0.0.1"):
    return client.post(
        INTROSPECT_URL,
        data=urlencode({"token": raw}),
        content_type="application/x-www-form-urlencoded",
        headers={"X-MCP-Service-Secret": secret},
        REMOTE_ADDR=remote,
    )


# ───────────────────────── S8: seam introspect ─────────────────────────────


class TestS8AdminOwnedPairedToken:
    def test_admin_owned_paired_token_active_in_body(self, settings, client):
        """S8: the superuser-owner refusal is gone — an admin-owned paired
        token introspects ACTIVE with its decrypted upstream key in the
        body (admin-read by design, wave-87)."""
        settings.MCP_SERVICE_SECRET = SEAM_SECRET
        settings.MCP_SEAM_ALLOWED_CIDRS = "127.0.0.1/32,::1/128,10.0.0.0/8"
        settings.MCP_PAIRING_ENCRYPTION_KEY = TEST_PAIRING_KEY

        su = _svc_user("_t_w87_seam_su", superuser=True)
        token, raw, raw_api = _make_paired_token(su, name="admin pairing")

        resp = _introspect(client, raw)

        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["active"] is True
        assert body["token_id"] == token.pk
        assert body["client_id"] == "admin pairing"
        assert body["upstream_api_key"] == raw_api

    def test_admin_owner_inactive_still_inactive_in_body(self, settings, client):
        """The is_active leg is RETAINED byte-identically: an admin-owned
        pairing whose owner is deactivated collapses to the one inactive
        body (no oracle)."""
        settings.MCP_SERVICE_SECRET = SEAM_SECRET
        settings.MCP_SEAM_ALLOWED_CIDRS = "127.0.0.1/32,::1/128,10.0.0.0/8"
        settings.MCP_PAIRING_ENCRYPTION_KEY = TEST_PAIRING_KEY

        su = _svc_user("_t_w87_seam_su_off", superuser=True, active=False)
        _token, raw, _raw_api = _make_paired_token(su, name="admin pairing off")

        resp = _introspect(client, raw)

        assert resp.status_code == 200
        assert resp.content == INACTIVE_BODY

    def test_non_admin_paired_token_active_still(self, client, settings, db):
        """Byte-identity for the pre-existing active shape: a non-admin
        owner introspects active exactly as before."""
        settings.MCP_SERVICE_SECRET = SEAM_SECRET
        settings.MCP_SEAM_ALLOWED_CIDRS = "127.0.0.1/32,::1/128,10.0.0.0/8"
        settings.MCP_PAIRING_ENCRYPTION_KEY = TEST_PAIRING_KEY

        me = _svc_user("_t_w87_seam_plain")
        _token, raw, raw_api = _make_paired_token(me, name="plain pairing")

        resp = _introspect(client, raw)

        assert resp.status_code == 200
        body = resp.json()
        assert body["active"] is True
        assert body["upstream_api_key"] == raw_api

    def test_unknown_token_inactive_byte_identical(self, client, settings):
        """Surviving pin: unknown token → the one inactive body."""
        settings.MCP_SERVICE_SECRET = SEAM_SECRET
        settings.MCP_SEAM_ALLOWED_CIDRS = "127.0.0.1/32,::1/128,10.0.0.0/8"
        settings.MCP_PAIRING_ENCRYPTION_KEY = TEST_PAIRING_KEY

        resp = _introspect(client, "mcp_" + secrets.token_urlsafe(32))

        assert resp.status_code == 200
        assert resp.content == INACTIVE_BODY


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
