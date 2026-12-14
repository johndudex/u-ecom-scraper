# Env Knobs Reference (post-wave-93.5)

Consolidated reference for every environment variable read in `src/`, `webapp/`,
and `browser_service/` after wave-93.5 removed the accumulated wave kill-switches.

**Policy (user directive 2026-12-13):** NO new env kill switches. Behavior ships as
THE behavior; rollback = git revert / Railway deployment roll-back. Tuning knobs
(numeric thresholds, timeouts, windows, counts, budgets, paths) are fine and are
documented here. Opt-in levers (default-off features an operator can enable per
deployment) survive where they carry ongoing operational meaning; they are listed
explicitly below so the distinction is auditable.

**Removed in wave-93.5 (for history — every name below verified zero live env reads at 2dab269;**
**residual hits are comments/docstrings only):** SCRAPER_COMPLAINT_ROUTING, SCRAPER_PROBE_ASYNC
(lane now always-on), SCRAPER_PROBE_GW_RETRY_N (+_BACKOFF_S/_MAX_PAYLOAD_S, loop deleted),
SCRAPER_PROBE_INFRA_ABORT_N disable path (abort at 4 stays), SCRAPER_ENSURE_SKIP_STEALTH,
BROWSER_SERVICE_HEALTH_URL (settings entry deleted), WORKER_LOST_RESCUE (master;
WORKER_LOST_RESCUE_MAX stays), BROWSER_PREFLIGHT_AT_CLAIM, SCRAPER_SITE_HISTORY_FLIP,
RERUN_TRIAGE (off/observe modes died; triage permanently on), WRITER_REPAIR_POLICY,
SCRAPER_UC_TRANSPORT, SCRAPER_TRANSPORT_REVERIFY, HEALTH_STRICT, SCRAPER_PROBE_SUSTAIN
master (N/DELAY/BUDGET knobs stay), BROWSER_PROACTIVE_RECYCLE (dormant feature deleted
incl. BROWSER_RECYCLE_RATIO/_SUSTAINED_S), BROWSER_SERVICE_FAST_HEALTH, BROWSER_SERVICE_SELFHEAL,
SELFHEAL_CANARY, SELFHEAL_CANARY_URL, SCRAPER_PROBE_ASYNC_ACCEPT, SCRAPER_PROBE_FINGERPRINT_STEP,
SCRAPER_CHROME_LAZY, ADMISSION_PROBE_ENABLED, ADMISSION_RESUME_ENABLED, CODE_WRITER_STREAMING,
FIELD_MAPPING_ENABLED, FINALIZE_REARM_ENABLED, FINALIZE_WORKSPACE_DELETE, LANE1_CODE_PATCH,
REAL_ITEMS_RESCUE_ENABLED, SCRAPER_MAPPING_VERIFY, SCRAPER_PROBE_LADDER_RESTART,
SCRAPER_TWO_DIM_LADDER, SCRAPER_DRAFT_CALL_GATE, SCRAPER_DRAFT_SYNTAX_GATE,
WRITER_WINDOW_GATE master (BURST/MAX_CYCLES/SLEEP/TTFB_MAX knobs stay).
Replacement safety: `git revert` + Railway deployment roll-back. Deploy-window note:
for one fresh celery worker process per redeploy (django+celery deploy before
browser_service), one async probe submit 404s and latches the process to the legacy
sync walk until browser_service catches up — expected log signature, not a regression.

**Prod-set (Railway, both environments — reads are load-bearing, do not remove; all verified**
**live at 2dab269):**
celery-worker: SCRAPER_CHECKPOINT_REUSE, SCRAPER_SOFT_BLOCK_MIN_BYTES, WRITER_PROGRESS_ESCALATION.
browser-service: SCRAPER_CDP_PORT, SCRAPER_SOFT_BLOCK_MIN_BYTES, SCRAPE_MAX_CONCURRENT,
NAVIGATE_MAX_CONCURRENT, MCP_CDP_PORT, MCP_IDLE_RECYCLE=1, MCP_TAB_KEEP, DISPLAY.
Found-dead prod var (owner-surfaced): none on this list is dead.

## 1. Behavior levers remaining (opt-in, default-off — audited, not kill switches)

| NAME | DEFAULT | MEANING | SITE |
|---|---|---|---|
| AGENT_ASYNC_PHASES | empty | per-phase async agent-invoke allowlist (pairs with settings LLM_ASYNC_EXECUTION) | webapp/agents/graph.py:3659 (+ webapp/config/celery.py:111) |
| SCRAPER_FAST_FAIL | off | opt-in fast-fail router guard | webapp/agents/nodes/route_after_testing.py:3166 |
| SCRAPER_TERMINAL_PASS_RESCUE | off | opt-in terminal-PASS rescue allow-set | webapp/agents/nodes/route_after_testing.py:3178 |
| WRITER_PROGRESS_ESCALATION | off (PROD-SET) | opt-in writer budget escalation | webapp/agents/graph.py:3408 |
| MCP_IDLE_RECYCLE | off (PROD-SET =1) | opt-in MCP Chrome idle recycle | browser_service/recycle_policy.py:33 |

## 2. Worker/webapp numeric knobs (src/ + webapp/)

| NAME | DEFAULT | MEANING | SITE |
|---|---|---|---|
| AGENT_INVOKE_TIMEOUT | 900 | hard wall per agent.invoke() | webapp/agents/graph.py:3025 |
| WRITER_INVOKE_TIMEOUT | 0 (=module default) | writer invoke wall, floored by AGENT_INVOKE_TIMEOUT | webapp/agents/graph.py:3083 |
| WRITER_MAX_TIMEOUT | 2700 | writer max wall | webapp/agents/graph.py:3135 |
| WRITER_FINISH_TIMEOUT | 1800 | writer finish-phase wall | webapp/agents/graph.py:9225 |
| WRITER_ACTIVITY_FRESH_S | 600 | activity-freshness window for waiter extension | webapp/agents/graph.py:3506 |
| WRITER_WINDOW_GATE_BURST / _MAX_CYCLES / _SLEEP / _TTFB_MAX | 3 / 3 / 300 / 45 | canary gate tuning (master switch removed w93.5) | webapp/agents/graph.py:3356 / :3349 / :3350 / :3351 |
| ZOMBIE_JOIN_GRACE_S | 60 | abandon-arm grace for zombie latch kill | webapp/agents/graph.py:3065 |
| NAV_TRAVERSE_MAX_TIMEOUT | 3600 | walk-claim TTL derivation | webapp/agents/graph.py:5227 |
| WRITER_MARKER_TRAP_MAX | 6 | writer breaker window | webapp/agents/tools/filesystem_tools.py:230 |
| WRITER_NO_PROGRESS_NUDGE / _MAX | 40 / 80 | writer breaker intervals | webapp/agents/tools/filesystem_tools.py:234 / :238 |
| WRITER_EDIT_FIXATION_MAX | 10 | writer breaker window | webapp/agents/tools/filesystem_tools.py:246 |
| WRITER_PREWRITE_NUDGE / _MAX | =no-progress values | writer breaker intervals | webapp/agents/tools/filesystem_tools.py:252 / :258 |
| WRITER_TEMPLATE_READ_NUDGE / _CAP | 4 / 8 | template re-read breaker | webapp/agents/tools/filesystem_tools.py:264 / :270 |
| WRITER_LLM_NO_CHUNK_TIMEOUT | 300 | writer-lane no-chunk watchdog | webapp/agents/subagents.py:126 |
| PROBE_TIMEOUT | 180 | client timeout for /probe-single POSTs | webapp/agents/tools/probe_tools.py:30 |
| SCRAPER_PROBE_UC_STEP_TIMEOUT_S | 300 | uc rung payload timeout | webapp/agents/tools/probe_tools.py:368 |
| SCRAPER_PROBE_ASYNC_MIN_TIMEOUT_S | 55 | async-eligibility floor (lane always-on w93.5) | webapp/agents/tools/probe_tools.py:580 |
| SCRAPER_PROBE_ASYNC_POLL_INTERVAL_S | 3 (clamp [1,10]) | fallback poll interval | webapp/agents/tools/probe_tools.py:594 |
| SCRAPER_PROBE_ASYNC_POLL_TOLERANCE | 3 | consecutive poll errors tolerated | webapp/agents/tools/probe_tools.py:607 |
| BROWSER_SERVICE_PREFLIGHT_WAIT_S | 120 | max wait for /health in preflight | webapp/agents/tools/browser_http.py:461 |
| BROWSER_RESUME_BATCH | 3 | beat-resumer batch | webapp/agents/tools/browser_http.py:465 |
| BROWSER_RUN_TIMEOUT_FLOOR | 600 | floor wall for browser runs | webapp/agents/tools/shell_tools.py:78 |
| VERIFICATION_RUN_TIMEOUT_FLOOR | 180 | floor for verification runs | webapp/agents/tools/shell_tools.py:87 |
| SCRAPER_HTTP_TIMEOUT | 7200 | HTTP-mode run timeout | webapp/agents/tools/shell_tools.py:72 |
| SAME_SITE_HOLD_MAX_RETRIES | 180 | same-site hold retry budget | webapp/scraper/tasks.py:1793 |
| FINALIZE_REARM_BUDGET_SECONDS | 1800 | re-arm wall | webapp/scraper/tasks.py:6607 |
| LANE1_TEST_BUDGET_SECONDS | 600 | lane-1 test wall | webapp/scraper/tasks.py:5691 |
| PARKED_TIME_BUDGET_S | 7200 | cumulative parked budget | webapp/scraper/tasks.py:8143 |
| WORKER_LOST_RESCUE_MAX | 1 | poison-job rescue cap (master removed w93.5) | webapp/scraper/tasks.py:1495 |
| CELERY_KNOWN_WORKERS | empty | watchdog membership inventory | webapp/scraper/tasks.py:7056 |
| PARTNER_STREAM_BUDGET / _DEADLINE | 1 / 540 | SSE capacity / lifetime | webapp/scraper/api/sse.py:40 / :45 |
| OUTPUT_CACHE_FILES / _BYTES | 4 / 128MB | window cache caps | webapp/scraper/api/window_cache.py:58 / :59 |
| SCRAPER_BAN_ABORT_N | 5 (0=off) | ban circuit breaker threshold | src/ban_guard.py:212 |
| SCRAPER_BAN_ABORT_RECHECK_S | 45 (0=off) | tail-wall recheck cooldown | src/ban_guard.py:228 |
| SCRAPER_CHECKPOINT_MAX_AGE_S / _MIN_URLS / _MAX_URLS | 86400 / floor / uncapped | checkpoint reuse tuning (REUSE prod-set) | src/listing_discovery.py:728 / :749 / :765 |
| REUSE_IDENTITY_FETCH_TIMEOUT_S | 20 (code constant) | B0 page-identity direct-fetch timeout; failure = inconclusive, never dead | webapp/agents/graph.py:11108 (_REUSE_IDENTITY_FETCH_TIMEOUT_S) |
| REUSE_M7_YIELD_FLOOR | 0.5 (code constant) | baseline fails when B0 discovery < floor × source generation's discovery count; absent source count = skipped + logged | webapp/agents/nodes/route_after_testing.py:1046 (_REUSE_M7_YIELD_FLOOR) |
| SCRAPER_DISCOVERY_MAX_PAGES | unset=module default | phase-1 discovery page cap | src/listing_discovery.py:388 |
| SCRAPER_SITE_HISTORY_MAX_AGE_DAYS | 60 (0=unbounded) | evidence age bound | webapp/agents/site_history.py:102 |
| SCRAPER_CURL_IMPERSONATE | chrome | TLS fingerprint target | src/http_fetch.py:82 |
| SCRAPER_SOFT_BLOCK_MIN_BYTES | 0 (PROD-SET) | challenge-stub body floor | src/http_fetch.py:207 |
| SCRAPER_SOFT_BLOCK_JSON_MIN_BYTES | 1024 | bare-JSON trust floor | src/http_fetch.py:193 |
| SCRAPER_PROXY_TIER | unset=residential | PDP-tier override | src/http_fetch.py:125 |
| SCRAPER_FINGERPRINT_TIER_EXIT | unset | per-phase tier exit (pipeline-written) | src/http_fetch.py:124 |
| SITEMAP_MAX_CHILDREN / _LOCS | 10 / 50000 | sitemap caps | src/sitemap_discovery.py:52 / :59 |
| AKAMAI_COOKIE_DIR | /app/data/akamai-cookies | cookie store path | src/akamai_bypass/config.py:9 |
| WRITER_MEMORY_LOCK_DIR | /tmp | writer-memory lock dir | src/writer_memory.py:174 |
| SKILLS_LOCK_PATH | /tmp/skills_store.lock | skills store lock path | src/skills_store.py:587 |
| CELERY_CONCURRENCY | unset=conf | worker concurrency fallback | webapp/config/celery.py:144 |

## 3. browser_service numeric knobs

| NAME | DEFAULT | MEANING | SITE |
|---|---|---|---|
| DISPLAY | :98 (PROD-SET; compose matches) | Xvfb display | browser_service/browser_pool.py:11 |
| XVFB_RESOLUTION | 1920x1080x24 | Xvfb geometry | browser_service/browser_pool.py:14 |
| CHROME_HEADLESS | 0 | Chrome headless toggle | browser_service/browser_pool.py:32 |
| STARTUP_TIMEOUT | 45 | Chrome boot wall | browser_service/browser_pool.py:15 |
| SCRAPER_CHROME_LAZY | always-on | scraper Chrome launches on first /scrape — ⚠ READ GONE (w93.5 verification): env read deleted, name kept as unconditional constant | browser_service/browser_pool.py:25 (constant) |
| SCRAPER_RECYCLE_IDLE_S | 1800 | idle Chrome demotion | browser_service/browser_pool.py:36 |
| MCP_CDP_PORT | 9222 (PROD-SET; server.py:1176 spawn-path fallback is 19222) | MCP Chrome CDP | browser_service/browser_pool.py:12, server.py:1176 |
| SCRAPER_CDP_PORT | 9223 (PROD-SET) | scraper Chrome CDP | browser_service/browser_pool.py:13, scraper_runner.py:732, server.py:2099 |
| CDP_FORWARD_MCP / _SCRAPER | 9222 / 9223 | CDP port-forward publishes | browser_service/server.py:2100 / :2101 |
| MCP_HTTP_PORT | 8111 | MCP HTTP endpoint | browser_service/server.py:416 |
| FAST_HEALTH_PORT | 8004 | fast /health lane port (lane always-on w93.5) | browser_service/fast_health.py:275 |
| FAST_HEALTH_STALE_S / _DEAD_S | 10 / 60 | fast-lane freshness windows | browser_service/fast_health.py:63 / :65 |
| NAVIGATE_MAX_CONCURRENT | 3 (PROD-SET) | navigation concurrency | browser_service/server.py:85 |
| NAVIGATE_MAX_QUEUE | 4 | navigation queue depth | browser_service/server.py:86 |
| NAVIGATE_MEMORY_GATE_RATIO | 0.85 | navigation memory gate | browser_service/server.py:359 |
| NAVIGATE_MAX_SETTLE_MS | 30000 | navigation settle wall | browser_service/server.py:3589 |
| SCRAPE_MAX_CONCURRENT | 2 (PROD-SET) | scrape concurrency | browser_service/server.py:115 |
| GLOBAL_MEMORY_GATE_RATIO | 0.90 | global memory gate | browser_service/capacity.py:24 |
| PROBE_MAX_CONCURRENT | 2 | probe concurrency | browser_service/capacity.py:70 |
| EXECUTOR_SWAP_COOLDOWN_S | 600 | executor swap cooldown | browser_service/server.py:263 |
| MCP_TAB_KEEP | 4 (PROD-SET) | MCP tabs kept | browser_service/server.py:435 |
| MCP_TAB_HARD_CAP | 8 | MCP tab hard cap | browser_service/server.py:442 |
| RUN_DIR_MAX_AGE_S | 21600 | run dir age-out | browser_service/server.py:443 |
| MCP_PLAYWRIGHT_SPEC | @playwright/mcp@0.0.78 | pinned MCP server spec | browser_service/server.py:430 |
| MCP_HTTP_PROBE_TIMEOUT_S | 5 | MCP HTTP probe wall | browser_service/server.py:417 |
| MCP_IDLE_RECYCLE_COOLDOWN_S | 21600 | MCP recycle cooldown | browser_service/recycle_policy.py:34 |
| UC_SETTLE_BUDGET_S | 10 | uc rung settle budget | browser_service/probe.py:2395 |
| PAGE_CLOSE_GRACE_S | 10 | page close grace | browser_service/probe.py:1087 |
| SCRAPER_PROBE_SUSTAIN_N | 5 cap 10 | sustained-probe verify count (wave-93 reversal mechanism) | browser_service/probe.py:185 |
| SCRAPER_PROBE_SUSTAIN_DELAY_S | 1.5 cap 30 | sustain inter-attempt delay | browser_service/probe.py:195 |
| SCRAPER_PROBE_SUSTAIN_BUDGET_S | 0=derive | sustain budget | browser_service/probe.py:223 |
| SCRAPER_PROBE_ASYNC_MAX_PENDING | 16 | async probe queue cap | browser_service/server.py:168 |
| SCRAPER_PROBE_ASYNC_TTL_EXTRA_S | 120 | async claim TTL extension | browser_service/probe_async.py:116 |
| SCRAPER_PROBE_ASYNC_CLAIM_GRACE_S | 300 | async claim grace | browser_service/probe_async.py:122 |
| SELFHEAL_INTERVAL_S / _FAILS | 30 / 3 | supervisor cadence / trip threshold | browser_service/selfheal.py:337 / :338 |
| SELFHEAL_HEALTH_FAILS / _HEALTH_WINDOW_S | 5 / 1800 | windowed health trip | browser_service/selfheal.py:339 / :341 |
| SELFHEAL_BOOT_TIMEOUT_S | 600 | boot grace | browser_service/selfheal.py:345 |
| SELFHEAL_REQUEST_TIMEOUT_S / _TERM_GRACE_S | 10 / 10 | probe wall / term grace | browser_service/selfheal.py:348 / :350 |
| SELFHEAL_URL | http://127.0.0.1:8001/health | supervisor probe URL | browser_service/selfheal.py:351 |
| SELFHEAL_MAX_THREADS / _THREAD_SUSTAIN | 150 / 3 | thread trip | browser_service/selfheal.py:352 / :353 |
| SELFHEAL_CANARY_FAILS / _TIMEOUT_S | 10 / 20 | canary trip / wall (canary always-on, URL pinned to DEFAULT_CANARY_URL) | browser_service/selfheal.py:354 / :356 (pre-boot read :320) |
| STEALTH_BROWSER | (per-request) | stealth flavor selector (env_overrides) | browser_service/cloak_stealth_patch.py:33, scraper_runner.py:710, server.py:1076 |

## 4. Infra / secrets / contract names (never remove)

Service/secrets: BROWSER_SERVICE_URL (webapp/config/settings.py:635; direct env read
src/field_verification.py:236), PROJECT_ROOT (env fallback webapp/agents/subagents.py:4549;
webapp/config/settings.py:755 derives it from path, not env), PYTHONPATH (webapp/agents/tools/shell_tools.py:1123;
browser_service/scraper_runner.py:701), FILE_MASTER_URL (src/artifacts.py:27),
RAILWAY_GIT_COMMIT_SHA (webapp/config/settings.py:208; browser_service/server.py:2288),
ZAI_API_KEY / ZAI_BASE_URL (webapp/config/settings.py:447/448), MCP_PAIRING_ENCRYPTION_KEY
(webapp/config/settings.py:643; consumed webapp/scraper/mcp_pairing.py:33),
MODEL_CONFIG_ENCRYPTION_KEY (webapp/scraper/crypto.py:27), PROXY_DATACENTER_* (src/proxy.py:69-79),
PROXY_RESIDENTIAL_* (src/proxy.py:70-86), PROXY_CONFIG_PATH (browser_service/config.py:8),
CELERY_BROKER_URL/REDIS_URL (webapp/config/settings.py:118-119), DJANGO_SETTINGS_MODULE
(webapp/manage.py:9, webapp/config/wsgi.py:14, webapp/config/asgi.py:14 — setdefaults).
Contract names injected into generated scrapers (R6, never touch): SCRAPER_EXEC_TIME_BUDGET +
SCRAPER_TIME_BUDGET_S (w64 alias; webapp/agents/nodes/run_execution.py:816/821,
webapp/agents/draft_safety.py:866-867), SCRAPER_LISTING_URL (webapp/agents/constants.py:57;
writer gate webapp/agents/graph.py:907), SCRAPER_FORCE_DISCOVERY (webapp/agents/graph.py:929),
SCRAPER_CHECKPOINT_REUSE (prod-set; read src/listing_discovery.py:841, armed
webapp/agents/nodes/run_execution.py:783). Env-passthrough sites (subprocess **os.environ):
browser_pool, scraper_runner, graph, run_execution, shell_tools.

## 5. settings.py config() family (python-decouple)

Unchanged by w93.5 except: + RETENTION_DAYS_TEAMS_DELIVERY_LOG (wiring fix — the env
name previously never had a settings entry; default 30 equals the old inline fallback,
byte-identical until tuned) and − BROWSER_SERVICE_HEALTH_URL (removed with its override
reads). Families (all KEEP): LLM_* (timeouts/caps/truncation/retry/circuit-breaker),
RETENTION_DAYS_* / RETENTION_DIET_* / RETENTION_RECLAIM_* / RETENTION_ARCHIVE_* (user-decided
DB-shrink policy — DO NOT REMOVE), ZAI_* model selectors, LITELLM_*, MCP_SERVICE_*/MCP_SEAM_*,
DEBUG/ALLOWED_HOSTS/deploy infra. Malformed `cast=int` env raises at boot (house style).

---
Line numbers verified against the post-wave-93.5 tree (commit 2dab269); re-verify after
future edits — lines drift, the read sites are greppable by name
(`grep -rn "<NAME>" src/ webapp/ browser_service/`). Maintained by the guardian process.
