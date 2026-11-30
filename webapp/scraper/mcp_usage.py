"""[mcp-dashboard W1] Ping-free usage aggregation over ``McpToolCall``.

Single owner of ``PING_TOOL_NAMES`` and every summary the MCP overview
page (W2), the admin changelist (W3), the usage API (W3), and the ping-row
retention fold consume. Pure queryset/dict functions — no models of its
own, no caching, imports only ``scraper.models`` and django.db.models.
``mcp_service`` is a separate container/package and is NEVER imported
here; its write-side sentinels stay at ``mcp_service/middleware.py:72-84``
(which carries the reciprocal cross-reference comment). Cross-container
agreement is pinned by tests on both sides, so the constant cannot drift
silently.

Plan §1 rules that bind every number this module produces:

- "Real calls" = rows whose ``tool`` is not in PING_TOOL_NAMES — failures
  included; ``skill:<name>`` reads fetch real content and ARE real usage.
- Ping-ness is by TOOL NAME regardless of ``ok`` — a failing ping row is
  still a ping (hidden by default, purged at 7 days).
- Presentation: label every filtered metric "real calls (enumeration
  pings excluded)" so a DB-side reconciliation (which counts ALL rows)
  never files a false drift bug — the write-side equality contract
  (``rows_created == calls_made``, sentinels first-class) does not move.

Query discipline (plan §3): ONE grouped query per summary with conditional
Count aggregation; the 30d split is a conditional ``Count`` over
``created_at__gte`` — never a second query, never a created_at WHERE on
the group; ``ok`` is NEVER a standalone global WHERE (only inside
conditional aggregates or after token narrowing); ping exclusion is an
anti-join on the indexed ``tool`` column.
"""

from datetime import timedelta

from django.db.models import Count, Max, OuterRef, Q, Subquery
from django.utils import timezone

from scraper.models import McpAdminAudit, McpToken, McpToolCall, OperatorKey

#: The enumeration sentinels (plan §1) — exactly three, no others:
#: ``__list__`` <- tools/list, ``__skills_list__`` <- skills/list,
#: ``__resources_list__`` <- resources/list. Written VERBATIM by the
#: service (the mirror-first write contract is untouched); hidden by
#: default on read surfaces and purged at 7 days by retention.
#: ``skill:<name>`` rows are deliberately NOT here — they are real reads.
PING_TOOL_NAMES: tuple[str, ...] = (
    "__list__",
    "__skills_list__",
    "__resources_list__",
)

_PING_TRUTHY = frozenset({"1", "true", "yes"})

_USER_ZERO = {
    "username": "",
    "total": 0,
    "total_30d": 0,
    "errors": 0,
    "errors_30d": 0,
    "last_call_at": None,
}

_TOKEN_ZERO = {"total": 0, "total_30d": 0, "errors": 0, "last_call_at": None}


def is_ping_tool(name: str) -> bool:
    """True iff ``name`` is one of the enumeration sentinels."""
    return name in PING_TOOL_NAMES


def wants_pings(value) -> bool:
    """Lenient ?pings / include_pings toggle: "1"/"true"/"yes"
    (case- and whitespace-insensitive) — anything else is False."""
    if value is None:
        return False
    return str(value).strip().lower() in _PING_TRUTHY


def error_family(error_class: str) -> str:
    """Collapse a compound error class to its family: split on the first
    ":" — "tool_error:-32000" -> "tool_error". The service keeps the
    JSON-RPC code suffix (middleware.py:70); families must not multiply
    the group count."""
    return error_class.split(":", 1)[0]


def calls_queryset(include_pings: bool = False):
    """All usage rows, or the real-call subset (enumeration pings
    excluded). The exclusion is an anti-join on the indexed ``tool``
    column / ("tool", "-created_at") composite — cheap at any volume the
    90-day retention window allows."""
    qs = McpToolCall.objects.all()
    if include_pings:
        return qs
    return qs.exclude(tool__in=PING_TOOL_NAMES)


def users_with_tokens() -> list[dict]:
    """Every MCP service user (the primary plane): owners of >= 1 McpToken
    via ``token.api_key.user`` (plan §1). Zero-call and all-revoked users
    are exactly the rows an operator still wants listed — nothing here
    filters on call volume or token status."""
    rows = (
        McpToken.objects.exclude(api_key__isnull=True)
        .values("api_key__user_id", "api_key__user__username")
        .distinct()
    )
    return [
        {"user_id": r["api_key__user_id"], "username": r["api_key__user__username"]}
        for r in rows
    ]


def token_counts_per_user(now=None) -> dict[int, dict]:
    """Per-user token status buckets — conditional Q annotations
    replicating ``McpToken.is_active`` (models.py:892-898): active = not
    revoked AND (no expiry OR expiry > now); revoked is terminal; expired
    = not revoked AND expires_at <= now. The property stays canonical for
    single rows; the W1 suite pins annotation == property (drift guard).
    """
    now = now or timezone.now()
    rows = McpToken.objects.values("api_key__user_id").annotate(
        total=Count("id"),
        active=Count(
            "id",
            filter=Q(revoked_at__isnull=True)
            & (Q(expires_at__isnull=True) | Q(expires_at__gt=now)),
        ),
        revoked=Count("id", filter=Q(revoked_at__isnull=False)),
        expired=Count("id", filter=Q(revoked_at__isnull=True) & Q(expires_at__lte=now)),
    )
    return {
        r["api_key__user_id"]: {
            "total": r["total"],
            "active": r["active"],
            "revoked": r["revoked"],
            "expired": r["expired"],
        }
        for r in rows
        if r["api_key__user_id"] is not None
    }


def per_user_summary(include_pings: bool = False, *, now=None) -> dict[int, dict]:
    """user_id -> {username, total, total_30d, errors, errors_30d,
    last_call_at} — real calls (enumeration pings excluded) by default.

    ONE grouped query over calls_queryset with conditional aggregation;
    dict-keyed and seeded from users_with_tokens() so zero-call users
    survive (a grouped-annotation join over the FK would drop them —
    INNER-join semantics; the W2 view renders this dict directly).
    30d boundary: ``created_at__gte`` — a row at exactly now-30d is IN
    (REV 2 cons-F4, pinned by an exactly-30d seeded row)."""
    now = now or timezone.now()
    cutoff30 = now - timedelta(days=30)
    summary = {
        u["user_id"]: {**_USER_ZERO, "username": u["username"]}
        for u in users_with_tokens()
    }
    rows = (
        calls_queryset(include_pings)
        .values("token__api_key__user_id")
        .annotate(
            total=Count("id"),
            total_30d=Count("id", filter=Q(created_at__gte=cutoff30)),
            errors=Count("id", filter=Q(ok=False)),
            errors_30d=Count("id", filter=Q(ok=False) & Q(created_at__gte=cutoff30)),
            last_call_at=Max("created_at"),
        )
    )
    for row in rows:
        uid = row["token__api_key__user_id"]
        if uid is None:
            # Tokens with a null api_key (migration elasticity) have no
            # user plane — never fabricate a None-keyed group.
            continue
        summary.setdefault(uid, dict(_USER_ZERO)).update(
            total=row["total"],
            total_30d=row["total_30d"],
            errors=row["errors"],
            errors_30d=row["errors_30d"],
            last_call_at=row["last_call_at"],
        )
    return summary


def per_token_summary(include_pings: bool = False, *, now=None) -> dict[int, dict]:
    """token_id -> {total, total_30d, errors, last_call_at} — the same
    math at token grain.

    A ping-only (or zero-call) token yields its key PRESENT with
    total == 0 — 0, never null/absent (REV 2 cons-F4): the dict is seeded
    from the McpToken list before the grouped query overlays, so the W2
    view never sees a missing row."""
    now = now or timezone.now()
    cutoff30 = now - timedelta(days=30)
    summary = {
        tid: dict(_TOKEN_ZERO) for tid in McpToken.objects.values_list("id", flat=True)
    }
    rows = (
        calls_queryset(include_pings)
        .values("token_id")
        .annotate(
            total=Count("id"),
            total_30d=Count("id", filter=Q(created_at__gte=cutoff30)),
            errors=Count("id", filter=Q(ok=False)),
            last_call_at=Max("created_at"),
        )
    )
    for row in rows:
        summary[row["token_id"]] = {
            "total": row["total"],
            "total_30d": row["total_30d"],
            "errors": row["errors"],
            "last_call_at": row["last_call_at"],
        }
    return summary


def per_token_by_tool(token_id: int, include_pings: bool = False) -> list[dict]:
    """[{tool, calls, errors, error_families: {family: count},
    error_classes: {raw_class: count}}] for ONE token.

    ``token_id`` filters FIRST (rides the ("token", "-created_at")
    composite); the per-(tool, error_class) split is a sibling group on
    the same token-narrowed queryset with families/classes derived in
    Python via error_family — compound classes like "tool_error:-32000"
    must not multiply the tool group count, and the RAW class stays
    visible in ``error_classes`` (blank classes are ok rows; ``ok`` is
    never a WHERE here)."""
    base = calls_queryset(include_pings).filter(token_id=token_id)
    tool_rows = base.values("tool").annotate(
        calls=Count("id"), errors=Count("id", filter=Q(ok=False))
    )
    classes: dict[str, dict[str, int]] = {}
    for row in base.values("tool", "error_class").annotate(n=Count("id")):
        if row["error_class"]:
            classes.setdefault(row["tool"], {})[row["error_class"]] = row["n"]
    out = []
    for row in tool_rows:
        raw = classes.get(row["tool"], {})
        families: dict[str, int] = {}
        for raw_class, n in raw.items():
            family = error_family(raw_class)
            families[family] = families.get(family, 0) + n
        out.append(
            {
                "tool": row["tool"],
                "calls": row["calls"],
                "errors": row["errors"],
                "error_families": families,
                "error_classes": raw,
            }
        )
    return out


def last_error_class_by_token(include_pings: bool = False) -> dict[int, str]:
    """token_id -> RAW error_class of the newest failing row (e.g.
    "tool_error:-32000"). The ok=False filter applies only INSIDE the
    subquery, after the token-FK narrowing rides ("token", "-created_at")
    — never a standalone global WHERE. Tokens with no failing row are
    omitted."""
    inner = McpToolCall.objects.filter(token=OuterRef("pk"), ok=False)
    if not include_pings:
        inner = inner.exclude(tool__in=PING_TOOL_NAMES)
    latest = inner.order_by("-created_at").values("error_class")[:1]
    rows = McpToken.objects.annotate(latest_error=Subquery(latest)).values(
        "id", "latest_error"
    )
    return {r["id"]: r["latest_error"] for r in rows if r["latest_error"]}


def operator_overview() -> dict:
    """Operator-key card data (plan §2d/§3) — the MANAGEMENT plane,
    clearly labeled and never merged into the token-usage tables.

    Returns {"operator_keys": [...plain OperatorKey rows...],
    "audit_by_actor": {actor_id: {"n": <admin actions>, "last": <ts>}}}
    from one grouped McpAdminAudit query (rides the (actor, -created_at)
    meta index, models.py:1123-1124)."""
    keys = [
        {
            "id": r["id"],
            "name": r["name"],
            "scope": r["scope"],
            "prefix": r["prefix"],
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"],
            "revoked_at": r["revoked_at"],
            "owner_id": r["owner_id"],
            "owner_username": r["owner__username"],
        }
        for r in OperatorKey.objects.select_related("owner").values(
            "id",
            "name",
            "scope",
            "prefix",
            "created_at",
            "last_used_at",
            "revoked_at",
            "owner_id",
            "owner__username",
        )
    ]
    audit_by_actor = {
        r["actor_id"]: {"n": r["n"], "last": r["last"]}
        for r in McpAdminAudit.objects.values("actor_id").annotate(
            n=Count("id"), last=Max("created_at")
        )
        if r["actor_id"] is not None
    }
    return {"operator_keys": keys, "audit_by_actor": audit_by_actor}
