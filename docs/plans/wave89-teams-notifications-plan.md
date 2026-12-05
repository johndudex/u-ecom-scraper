# wave-89 — MS Teams Notifications (plan, critique-hardened v2)

v2 changes (critique round 1, REVISE): url max_length 1000; admin change view EXCLUDES the URL
(McpTokenAdmin precedent, admin.py:515) + optional `new_url` rotation field (PasswordInput
render_value=False, blank = keep); M-corr window 45s→90s with under-count disclosure;
`run_health_checks()` builds the checks dict at CALL time (test patches module globals,
test_mcp_health_row.py:116 precedent); TeamsDeliveryLog retention purge; lazy views import in the
health task; view-path toggle notification gated on prior state (parity with admin path).

Branch: `wave-87-perm-simplification` (stacks, no push). Ledger: `scratch/wave89_guardian/guardian_ledger.md`.
Locked spec: 7 points from owner + coordinator calls. Coordinator LIVE validation (2026-12-05): the owner's real
webhook is a **Power Automate workflow URL** and the envelope below returned **HTTP 202** — lock it. The webhook
URL is a capability secret: never in code/tests/docs/ledger/logs; it lands in the DB via admin config post-merge.

## 0. Evidence base (file:line, verified 2026-12-05)

| Fact | Location |
|------|----------|
| Toggle path A | `webapp/scraper/views.py:3949` `intake_maintenance` — audit row → singleton save → drain → `logger.warning` (~3985). Teams dispatch goes after the warning, before `JsonResponse`. |
| Toggle path B | `webapp/scraper/admin.py:1067` `MaintenanceLockAdmin.save_model` (wave-88 hook) — audit row BEFORE save, drain on True→False. Teams dispatch after `super().save_model` on real flips only. |
| Health internals | `views.py:2886` `health_api` builds `checks` dict LOCALLY: `_check_db`, `_check_redis`, `_check_celery_worker`, `_check_celery_beat`, `_check_browser_service`, `_check_file_master`, `_check_mcp_service`, `_check_queue` (:2748, returns `gauges` incl. `celery_queue_depth`, `oldest_pending_age_s`), `_check_maintenance_lock` (:2854). |
| ScrapeJob | `models.py:303` `created_via` choices `intake`/`api` (default intake); `:323` `duration_seconds` property (`started_at`→`completed_at`, 0 if incomplete); status constants incl. `STATUS_COMPLETED`/`STATUS_FAILED`. |
| Partner-API stamp | `webapp/scraper/api/writers.py:357` `created_via="api"`. |
| MCP create path | `mcp_service/tools/writers.py:26` `create_job` → `POST /api/v1/jobs` → SAME `created_via="api"` stamp → **created_via alone cannot distinguish MCP** — correlation required. |
| McpToolCall | `models.py:982` — `token` FK, `tool` (name snapshot, `create_job` exact), `ok`, `error_class`, `latency_ms`, `call_id`, `created_at` = **Django receipt time of the flush batch** (NOT call time). Flush cadence: count 25 / interval 30s / shutdown (`mcp_service/middleware.py:130-131`) → receipt lags the call 0–~35s. |
| HTTP house pattern | `webapp/scraper/events/dispatcher.py:339-344` `httpx.post(url, timeout=httpx.Timeout(10.0, connect=10.0))` + `except httpx.HTTPError`. |
| Task routing | `settings.py:300` `CELERY_TASK_ROUTES` → `"events"` queue for watchdog/HTTP tasks ("delivery HTTP must never share the scrape workers' 3-slot pool"). |
| Beat | `settings.py:186` `CELERY_BEAT_SCHEDULE`, crontab entries in use (`purge-retention` hour=3 minute=17). |
| Admin actions | `admin.py:389-400` `@admin.action(description=...)` pattern. |
| Migrations | latest `0061_remove_apikey_admin_read` → this wave ships **0062** (additive only). |
| Test bootstrap | `webapp/tests/test_wave55_beat_staleness.py:1-25` — ROOT sys.path + `django.setup()` + `pytestmark = pytest.mark.django_db`. |

## 1. Design

### 1.1 Models (`webapp/scraper/models.py`, migration 0062, additive)

```python
class TeamsWebhook(models.Model):
    name = models.CharField(max_length=100)
    url = models.CharField(max_length=1000)  # capability secret — see security rules
    enabled = models.BooleanField(default=True)
    notify_maintenance = models.BooleanField(default=True)
    notify_daily_digest = models.BooleanField(default=True)
    notify_health = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    MASK_PREFIX = 16; MASK_SUFFIX = 6        # "https://outlook.…a1b2c3" style
    @property
    def masked_url(self) -> str              # prefix + "…" + suffix; len(url) <= prefix+suffix+1 → "…"
    def __str__(self): return self.name      # NEVER the URL

class TeamsDeliveryLog(models.Model):
    webhook = models.ForeignKey(TeamsWebhook, on_delete=CASCADE, related_name="deliveries")
    kind = models.CharField(max_length=20, choices=maintenance/daily_digest/health)
    ok = models.BooleanField()
    error_class = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
```

No index beyond created_at (lean). Deleting a webhook cascades its logs.

### 1.2 Security rules (locked, v2)

1. The FULL URL is never rendered in any GET response: `masked_url` is the only representation on
   the changelist AND the change view (critique fix — v1's "edit form keeps the URL widget"
   self-contradicted rule 1). Precedent: `McpTokenAdmin` excludes `paired_key_secret` entirely
   (admin.py:515).
2. Rotation: the change form carries an optional `new_url` field (PasswordInput, render_value=False,
   blank = keep existing); the ADD form has a plain (empty) `url` entry widget — admin IS the config UI.
3. Never `logger` the URL; the send helper logs webhook **pk + kind** only.
4. `TeamsDeliveryLog` never stores URL or card payload.

### 1.3 Pure card builders (`webapp/scraper/teams_cards.py`, no I/O, no Django imports)

Locked envelope (Power Automate + legacy O365 connector; coordinator-validated 202):

```python
def _envelope(card): return {
    "type": "message",
    "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                     "content": card}],
}
BASE = {"type": "AdaptiveCard", "version": "1.4", "msteams": {"width": "Full"}}
```

- `maintenance_card(*, enabled: bool, actor: str, reason: str, when: str) -> dict`
  Title "Maintenance lock ENABLED"/"Maintenance lock lifted" (color "Attention" when enabled, "Good" when lifted),
  FactSet: actor / reason / at. No URL anywhere.
- `digest_card(*, stats: dict, window_label: str) -> dict`
  Title "Daily digest — {window_label}", FactSet: created / completed / failed / avg duration /
  UI / partner API / MCP (derived). Accent "Attention" when `fail_heavy(stats)`, else default.
- `health_card(*, services: dict, generated_at: str) -> dict`
  Title "Hourly health", FactSet: one fact per service `label: up/warn/down` (icon-free text) +
  queue gauges (`celery_queue_depth`, `oldest_pending_age_s`) + maintenance lock state. Accent
  "Attention" when any service is down, else default. Consumes exactly the `run_health_checks()` shape.
- `fail_heavy(stats) -> bool`: `stats["failed"] > 0 and stats["failed"] * 2 >= stats["created"]`
  (half of the day's jobs failed). Deterministic, unit-tested.

All builders: dict in → dict out; JSON-safe; compact (single TextBlock title + one FactSet + optional note line).

### 1.4 Delivery + stats (`webapp/scraper/teams.py`)

- `send_card(webhook_id: int, kind: str, envelope: dict) -> None` — httpx POST (10s timeout), one
  `TeamsDeliveryLog` row (ok / error_class from `httpx.HTTPError` class name or "bad_status" with
  non-2xx; log line contains pk+kind only). 2xx = ok (202 included).
- `compute_digest_stats(now=None) -> dict` — window `now-24h..now` across ALL users:
  - `created` = window count; `completed` = STATUS_COMPLETED count; `failed` = STATUS_FAILED count (spec-literal).
  - `avg_duration_s` = SQL `Avg(ExpressionWrapper(F("completed_at") - F("started_at"), output_field=DurationField()))`
    over completed jobs with both stamps (equivalent to the `duration_seconds` property, no N+1).
  - Source breakdown, method **M-corr** (this is the landed derivation, for critique):
    - `ui` = `created_via="intake"`;
    - `api` = `created_via="api"` MINUS matched;
    - `mcp (derived)` = among window `created_via="api"` jobs, those with an
      `McpToolCall(tool="create_job", ok=True, created_at__gte=job.created_at, created_at__lte=job.created_at + 90s)`
      row. Direction justified: job row is created inside the upstream call, usage flush lands
      0–35s later (25-count/30s cadence) → receipt ≥ job.created_at; window widened 45s→90s
      (critique #2) to cover shutdown-flush lag + flush retries (0.5/4.0s backoff + 10s timeout).
      UNDER-COUNT modes (disclosed, not fixed — the digest card carries a "derived; may
      under-count" note): flush retry exhaustion drops rows (`rows_dropped`), the in-memory
      `_buffer` is lost on mcp_service restart, seam 413 rejects whole batches.
      False-positive bound: two create_job calls <90s apart could cross-match — acceptable for
      an informational gauge, disclosed as derived everywhere it appears.

### 1.5 Tasks (`webapp/scraper/tasks.py`, all routed to `"events"` queue)

- `teams_send_card(webhook_id, kind, envelope)` — `@shared_task`; the only HTTP POSTer.
- `teams_notify_maintenance(enabled, actor, reason)` — builds card, selects enabled webhooks with
  `notify_maintenance`, dispatches `teams_send_card` per webhook (inline loop `.delay`); per-webhook
  broker errors are caught and logged as TeamsDeliveryLog-free warnings (send task logs the HTTP side).
- `teams_daily_digest(webhook_ids=None)` — beat 13:30 UTC (`crontab(hour=13, minute=30)`); stats → card →
  webhooks with `notify_daily_digest` (or the explicit `webhook_ids` from the admin action).
- `teams_hourly_health()` — beat 3600.0s; calls `run_health_checks()` (NOT HTTP), builds card, sends to
  `notify_health` webhooks.
- Module-level helper `queue_teams_maintenance(enabled, actor, reason)` — wraps `.delay` in
  `try/except Exception: logger.warning(...)` — **the toggle paths call this**; Teams can never
  break or block a toggle.

### 1.6 Hooks (two, minimal diffs)

- `views.py` `intake_maintenance`: capture `was_enabled = row.enabled` before the mutation; after the
  existing `logger.warning`, call `queue_teams_maintenance(enable, request.user.username, row.reason)`
  ONLY when `was_enabled != enable` (critique nit #6 — double-toggle must not double-card; parity
  with the admin path which fires on real flips only, admin.py:1080).
- `admin.py` `MaintenanceLockAdmin.save_model`: after `super().save_model(...)` inside the real-flip
  branch (both enable and lift), call `queue_teams_maintenance(obj.enabled, request.user.username, posted_reason)`.

### 1.7 Health internals extraction (smallest blast radius)

`views.py`: extract the `checks`/`labels` dicts of `health_api` into a module-level
`run_health_checks() -> dict` with IDENTICAL output; `health_api` becomes
`return JsonResponse(run_health_checks())`. The dict is built AT CALL TIME from the module-level
`_check_*` functions (critique #3 — `webapp/tests/test_mcp_health_row.py:116` patches
`views._check_mcp_service`; a frozen dict would break that patch and ours). No route/shape/
permission change; existing health tests pin the shape. The health task imports
`run_health_checks` LAZILY inside `teams_hourly_health` (critique #5 — no module-level
tasks→views edge; keeps the ~4k-line views module out of beat/flower app-loading).

### 1.8 Admin (`webapp/scraper/admin.py`)

- `TeamsWebhookAdmin`: `list_display = (name, enabled, notify_maintenance, notify_daily_digest,
  notify_health, masked_url, created_at)`; `@admin.action` **"Send digest now"** —
  `teams_daily_digest.delay(webhook_ids=list of selected enabled ids)` (fallback: all enabled when
  selection empty); optional second action **"Send test maintenance card"** (spec-optional, cheap — include).
  Search on name. No URL column.
- `TeamsDeliveryLogAdmin`: read-only (has_add_permission False etc.), `list_display = (webhook, kind,
  ok, error_class, created_at)`, newest first; no actions.

### 1.9 Beat + routing (`settings.py`)

```python
"teams-daily-digest": {"task": "scraper.tasks.teams_daily_digest",
                       "schedule": crontab(hour=13, minute=30)},
"teams-hourly-health": {"task": "scraper.tasks.teams_hourly_health", "schedule": 3600.0},
```
Routes (events queue — same reasoning as delivery HTTP: never occupy the 3-slot scrape pool):
`scraper.tasks.teams_send_card`, `teams_notify_maintenance`, `teams_daily_digest`,
`teams_hourly_health` → `"events"`.

### 1.10 Retention (critique #4)

`webapp/scraper/retention.py`: `_purge_teams_delivery_log(now)` — plain created_at window, exactly
the `_purge_mcp_admin_audit` pattern (:812), constant `RETENTION_DAYS_TEAMS_DELIVERY_LOG` default 30
(days ≤ 0 disables, same guard); hooked in `purge_retention` next to the mcp audit line (:729),
report key `teams_delivery_log_purged`. Deliberately NOT in the dry-run/preview path (same as mcp
audits).

## 2. TDD order (RED→GREEN per group)

1. **Group A (models+admin)** — `webapp/tests/test_wave89_teams_models_admin.py`: masked_url shapes,
   `__str__` has no URL, migration file exists + `makemigrations --check` clean, delivery-log field set,
   admin list shows masked (client GET as superuser: response contains prefix…suffix, NOT full URL),
   actions registered.
2. **Group B (cards)** — `webapp/tests/test_wave89_teams_cards.py`: envelope locked shape,
   AdaptiveCard 1.4 + `msteams.width == "Full"`, FactSet present, accents (red maintenance-on,
   red fail-heavy digest, red any-down health, default otherwise), compactness (facts ≤ 12,
   body ≤ 6 elements), no URL in any card.
3. **Group C (tasks/hooks/beat)** — `webapp/tests/test_wave89_teams_tasks.py`: both toggle paths fire
   `teams_notify_maintenance` (mock `queue_teams_maintenance` / `teams_send_card`), toggle survives
   broker failure (`.delay` raising → request still 200 / save_model still saves),
   digest math with seeded jobs (created/completed/failed/avg + ui/api/mcp-derived incl. a
   create_job McpToolCall correlation case and a non-matching one), health card task consumes
   `run_health_checks()` (monkeypatched checks), send_card writes TeamsDeliveryLog ok + error rows,
   beat entries present at 13:30/3600 + routed to events.

## 3. Gates

- Targeted suites per group (serialized, `PYTEST_TIMEOUT=240`).
- Full gate (detached, single-quoted recipe, judge `PYTEST_EXIT` in `/app/w89_full_gate.txt`).
- `ruff check` + `ruff format --check` on touched files (relative from `/app/webapp`).
- `makemigrations --check` clean after the migration commit.

## 4. MUST-NOT list

- Do NOT push; do NOT create a branch; do NOT touch `scratch/` with git.
- Do NOT print/log/commit any real webhook URL (owner pastes it into admin post-merge).
- Do NOT change intake_maintenance semantics, admin save_model ordering (audit-before-save), or
  `health_api` response shape.
- Do NOT add env vars; no provider/LLM calls; HTTP only to the configured webhook at runtime (mocked in tests).

## 5. Commits (reviewable groups)

1. `feat(teams): wave-89 models + migration 0062 (webhook + delivery log)` (models, migration, admin registrations may ride group 3)
2. `feat(teams): wave-89 pure adaptive-card builders + tests`
3. `feat(teams): wave-89 delivery/digest/health tasks + toggle hooks + beat`
4. `test(perm): wave-89 suites` (if not folded per group)
All with `Co-Authored-By: Claude Code <noreply@anthropic.com>`.
