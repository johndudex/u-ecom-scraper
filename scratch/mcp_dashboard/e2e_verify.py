"""D11 e2e-ish verification — MCP dashboard + ping-free audit (2026-11-30).

Run INSIDE the django container against the local dev DB:
  docker compose exec -T django sh -c \
    'cd /app/webapp && python manage.py shell < /app/scratch/mcp_dashboard/e2e_verify.py'

Chain: seed realistic fixture (users, tokens incl. revoked/expired/ping-only,
calls incl. pings + real + skill: reads + errors) -> run the aggregation ->
render /mcp/overview/ as staff (sections + ping-free default + toggle) ->
run the retention ping-purge fold directly -> verify purge math -> cleanup.

Everything this script creates is namespaced mcp-dash-e2e-* and removed at
the end (the purged old-ping row is deleted by the fold itself).
"""

import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from scraper import mcp_usage, retention
from scraper.models import ApiKey, McpToken, McpToolCall

User = get_user_model()
TAG = "mcp-dash-e2e"
SENTINELS = ("__list__", "__skills_list__", "__resources_list__")

_results = []


def check(name, cond, detail=""):
    _results.append((bool(cond), name, detail))
    print(("PASS" if cond else "FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


def _mk_user(username, **kw):
    user, _ = User.objects.get_or_create(username=username, defaults=kw)
    return user


def _mk_token(user, name, **kw):
    raw_api = "pk_" + secrets.token_urlsafe(32)
    key = ApiKey.objects.create(
        user=user,
        prefix=raw_api[:8],
        key_hash=ApiKey.hash_key(raw_api),
        label=f"{TAG}: {name}",
    )
    raw = "mcp_" + secrets.token_urlsafe(32)
    return McpToken.objects.create(
        name=name,
        prefix=raw[:8],
        key_hash=McpToken.hash_key(raw),
        api_key=key,
        paired_key_secret="gAAAA-e2e-stand-in",
        created_by=user,
        **kw,
    )


def _call(token, tool, ok=True, error_class="", age_days=None, call_id=""):
    row = McpToolCall.objects.create(
        token=token,
        tool=tool,
        ok=ok,
        error_class=error_class,
        latency_ms=7,
        call_id=call_id or f"{TAG}-{secrets.token_hex(6)}",
    )
    if age_days is not None:
        McpToolCall.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(days=age_days)
        )
    return row


def _cleanup():
    """Remove everything this script (or a crashed earlier run of it) created:
    usage rows -> tokens (PROTECT-guarded children first) -> paired ApiKeys
    -> the TAG-namespaced users."""
    McpToolCall.objects.filter(call_id__startswith=TAG).delete()
    user_ids = list(
        User.objects.filter(username__startswith=f"{TAG}-").values_list("id", flat=True)
    )
    McpToken.objects.filter(api_key__user_id__in=user_ids).delete()
    ApiKey.objects.filter(user_id__in=user_ids).delete()
    User.objects.filter(id__in=user_ids).delete()


def main():
    _cleanup()  # residue sweep from any earlier crashed run
    now = timezone.now()

    # ── 1. Seed ────────────────────────────────────────────────────────────
    alice = _mk_user(f"{TAG}-alice")
    bob = _mk_user(f"{TAG}-bob")
    carol = _mk_user(f"{TAG}-carol")
    dan = _mk_user(f"{TAG}-dan")
    staff = _mk_user(f"{TAG}-staff", is_staff=True)

    t_alice = _mk_token(alice, "alice active")
    t_alice_revoked = _mk_token(alice, "alice revoked")
    McpToken.objects.filter(pk=t_alice_revoked.pk).update(revoked_at=now)
    t_bob = _mk_token(bob, "bob expired", expires_at=now - timedelta(days=2))
    t_carol = _mk_token(carol, "carol ping-only")
    t_dan = _mk_token(dan, "dan zero-call")

    _call(t_alice, "check_site")                                   # real ok
    _call(t_alice, "check_site")                                   # real ok
    _call(t_alice, "check_site", ok=False, error_class="tool_error")
    _call(t_alice, "check_site", ok=False, error_class="tool_error:-32000")
    _call(t_alice, "skill:playbook")                               # real skill read
    _call(t_alice, "__list__")                                     # ping
    _call(t_alice, "__skills_list__", ok=False, error_class="authz_denied")  # failing ping
    _call(t_alice, "__resources_list__")                           # ping
    for _ in range(3):
        _call(t_carol, "__list__")                                 # ping-only token
    old_ping = _call(t_alice, "__list__", age_days=8, call_id=f"{TAG}-oldping")
    old_real_8d = _call(t_alice, "check_site", age_days=8, call_id=f"{TAG}-real8")
    old_real_89d = _call(t_alice, "get_job_status", age_days=89, call_id=f"{TAG}-real89")

    # ── 2. Aggregation ─────────────────────────────────────────────────────
    users = mcp_usage.per_user_summary(now=now)
    a = users[alice.pk]
    check("per_user default excludes exactly the pings", a["total"] == 7,
          f"total={a['total']} want 7 (5 check_site incl. 8d-aged + skill read + 89d get_job_status)")
    check("per_user counts real failures", a["errors"] == 2, f"errors={a['errors']}")
    check("per_user include_pings adds pings",
          mcp_usage.per_user_summary(include_pings=True, now=now)[alice.pk]["total"] == 11)
    check("zero-call user listed with 0", users[dan.pk]["total"] == 0)
    check("all-revoked-token user still listed", alice.pk in users)

    tokens = mcp_usage.per_token_summary(now=now)
    check("ping-only token key PRESENT total==0",
          tokens.get(t_carol.pk, {}).get("total") == 0,
          f"got {tokens.get(t_carol.pk)!r}")
    check("expired token listed", t_bob.pk in tokens)

    rows = {r["tool"]: r for r in mcp_usage.per_token_by_tool(t_alice.pk)}
    check("drilldown error families collapse",
          rows["check_site"]["error_families"] == {"tool_error": 2},
          f"got {rows['check_site']['error_families']!r}")
    check("drilldown raw classes preserved",
          rows["check_site"]["error_classes"] == {"tool_error": 1, "tool_error:-32000": 1})
    check("drilldown default hides sentinels", not any(t in rows for t in SENTINELS))

    # ── 3. Render the page as staff ────────────────────────────────────────
    client = Client()
    client.force_login(staff)
    resp = client.get("/mcp/overview/")
    body = resp.content.decode()
    check("staff render 200", resp.status_code == 200, f"got {resp.status_code}")
    check("sections present",
          all(s in body for s in ("Service users", "Tokens", "Operator keys", "What counts as a call")))
    check("usernames + prefixes render",
          all(s in body for s in (alice.username, carol.username, t_alice.prefix)))
    def _drilldown_block(html):
        # Scope to the drilldown span — the page FOOTNOTE names the three
        # sentinels on every render by design (plan §2), so a page-wide
        # "__list__ not in body" assertion would be wrong (the W2 suite
        # uses the same bracket markers).
        start = html.find('<div id="token-drilldown">')
        end = html.find("<!-- /token-drilldown -->")
        return html[start:end]

    drill_default = _drilldown_block(
        client.get(f"/mcp/overview/?token={t_carol.pk}").content.decode()
    )
    check("ping-free default: ping-only drilldown reads 0, no sentinel row",
          "Real calls (enumeration pings excluded): 0" in drill_default
          and "__list__" not in drill_default)
    pings_page = client.get(f"/mcp/overview/?token={t_carol.pk}&pings=1").content.decode()
    drill_pings = _drilldown_block(pings_page)
    check("?pings=1 toggle shows the ping rows", "__list__" in drill_pings)
    check("toggle link preserves token param",
          f"token={t_carol.pk}&amp;pings=" in pings_page)

    anon = Client().get("/mcp/overview/")
    from django.conf import settings as dj_settings
    auto = bool(getattr(dj_settings, "DEBUG_AUTO_LOGIN", False)) and dj_settings.DEBUG
    if auto:
        # Local-dev container runs the documented DebugAutoLoginMiddleware
        # convenience (anonymous -> superuser). The PROD posture (302 to
        # login) is code-guarded (middleware inert unless DEBUG or pytest)
        # and pinned by tests/test_mcp_overview_page.py under
        # override_settings(DEBUG_AUTO_LOGIN=False).
        check("anonymous under dev auto-login renders as superuser (prod 302 pinned in W2 tests)",
              anon.status_code == 200)
    else:
        check("anonymous redirected", anon.status_code == 302)
    nonstaff = Client()
    nonstaff.force_login(_mk_user(f"{TAG}-plain"))
    check("non-staff 404", nonstaff.get("/mcp/overview/").status_code == 404)

    # ── 4. Retention purge math (fold called DIRECTLY) ────────────────────
    cutoff = now - timedelta(days=7)
    expected = McpToolCall.objects.filter(
        tool__in=SENTINELS, created_at__lt=cutoff
    ).count()
    purged = retention._purge_mcp_ping_rows(timezone.now())
    check("purge fold returns the selector count", purged == expected,
          f"purged={purged} expected={expected}")
    check("old ping gone", not McpToolCall.objects.filter(pk=old_ping.pk).exists())
    check("8d REAL row survives the ping fold",
          McpToolCall.objects.filter(pk=old_real_8d.pk).exists())
    check("89d REAL row survives the ping fold",
          McpToolCall.objects.filter(pk=old_real_89d.pk).exists())
    check("young pings untouched",
          McpToolCall.objects.filter(token=t_carol, tool="__list__").count() == 3)

    # ── 5. Cleanup ─────────────────────────────────────────────────────────
    # Dependency order (McpToken.api_key is PROTECT): calls -> tokens -> keys
    # -> users. Keyed off the TAG-username user set so it also sweeps residue
    # from any earlier crashed run of this script.
    _cleanup()

    failed = [r for r in _results if not r[0]]
    print(f"\nD11 VERDICT: {'PASS' if not failed else 'FAIL'} — {len(_results) - len(failed)}/{len(_results)} checks green")
    if failed:
        raise SystemExit(1)


main()
