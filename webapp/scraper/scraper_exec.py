"""[wave-80] The shared scraper execution primitive (plan §1.5).

Lifted VERBATIM from ``views.site_rerun``'s two arms so the synchronous
site re-run view and the lane-2 (RE-EXTRACT) celery executor share ONE
implementation — double-maintenance is the attack the plan's OPEN
QUESTION 3 names. ``_gate_rerun_output`` relocates with it (views.py
re-imports it; the AUTHORITY lives here).

``run_existing_scraper(site)`` → ``(output_payload | None, product_count,
error)``. Never raises — errors come back in the tuple. The shipped count
is RECOMPUTED from the gated payload, never trusted from the service (the
service's ``product_count`` describes the UNGATED rows — wave-55 GAP-6).

Module-level imports stay light (json/os/subprocess/logging only) so both
django and celery can import it safely; Django settings, the File Master
and the browser-service client are imported lazily at call time.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess  # module-level so tests can monkeypatch it

logger = logging.getLogger(__name__)

BROWSER_METHODS = {
    "undetected_chromedriver",
    "seleniumbase_uc",
    "playwright",
    "undetected_chromedriver_scraper",
    "stealth_browser",
    "uc_chrome",
}


def _gate_rerun_output(data) -> tuple[list | dict, list[str]]:
    """[wave-55 GAP-6] The rows of a re-run payload, through the finalize
    gates. Relocated verbatim from ``views.py`` — ``site_rerun`` is a second
    output publisher with no ``run_execution`` behind it, so the COMPLETED
    stamp's row gates never see the payload and a re-run could re-ship the
    exact string prices the main path repairs. Same gate, reused, never
    re-implemented; the container walk mirrors
    ``scraper.tasks._read_output_payload`` because this payload is already
    in memory. Returns ``(payload, gate_notes)`` — the caller owns the
    dropped-reason record.
    """
    if not isinstance(data, (list, dict)):
        return data, []
    try:
        from scraper.tasks import _RESCUE_ROW_KEYS, _gate_output_rows
    except Exception:
        return data, []
    if isinstance(data, list):
        kept, notes, _changed = _gate_output_rows(data)
        return kept, notes
    for key in _RESCUE_ROW_KEYS:
        value = data.get(key)
        if isinstance(value, list) and value and isinstance(value[0], dict):
            kept, notes, _changed = _gate_output_rows(value)
            data[key] = kept
            return data, notes
    for key, value in data.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            kept, notes, _changed = _gate_output_rows(value)
            data[key] = kept
            return data, notes
    return data, []


def _fm_read_text_best(key: str) -> str:
    """FM read through src.artifacts; unreadable → "" (never raises)."""
    try:
        import src.artifacts as artifacts

        return artifacts.read_text(key)
    except Exception:
        return ""


def _publish_output(slug: str, name: str, content: str) -> None:
    try:
        import src.artifacts as artifacts

        artifacts.write(artifacts.scrapers_key(slug, name), content.encode("utf-8"))
    except Exception as exc:
        logger.warning("scraper_exec: publish %s failed: %s", name, exc)


def run_existing_scraper(site, scraper_key=None, *, gate_notes_sink=None,
                         timeout_seconds=None, cli_args=None):
    """Run the site's EXISTING scraper unchanged — browser arm (browser-
    service ``/scrape`` POST, 1200s synchronous-hold cap, retry=1) or local
    arm (staged tmp-dir subprocess, 3600s cap). Returns
    ``(output_payload | None, product_count, error)``; never raises.

    ``gate_notes_sink`` (optional list) collects the output-gate's dropped-
    reason rows so the synchronous view can keep its operator surface
    (``messages.warning`` on the site page — [wave-55 GAP-B]); the lane
    executor just logs them.

    [wave-85] ``timeout_seconds`` bounds the run (additive; both params
    default to ``None`` = exactly today's caps): the browser arm computes
    ``min(timeout_seconds or 3600, 1200)`` as the synchronous hold (the
    default path is byte-identical — min(3600, 1200) = 1200) and the client
    timeout stays hold + 60; the local arm uses ``timeout_seconds or 3600``
    as the subprocess timeout. ``cli_args`` (e.g. ``["--sample"]``) is
    passed through as the ``/scrape`` ``args`` payload / appended to the
    local subprocess command (default ``None`` = today's ``[]``)."""
    def _record_gate_notes(notes):
        if notes and gate_notes_sink is not None:
            try:
                gate_notes_sink.extend(notes)
            except Exception:
                pass
        return notes
    key = scraper_key or getattr(site, "default_scraper_path", "") or ""
    slug = getattr(site, "slug", "") or ""
    _source = _fm_read_text_best(key)
    if not _source:
        return (None, 0, f"scraper source unreadable at {key}")

    if getattr(site, "input_urls", None) and slug:
        # [wave-14 job-133] Same full-host seed filter as intake — the FM
        # file is a seed contract, and a re-run must not resurrect a poison
        # link that a later job's filter would drop.
        try:
            import src.artifacts as artifacts
            from src.seed_urls import filter_seed_urls

            _seed_urls = filter_seed_urls(site.input_urls, site.url or "")
        except Exception:
            _seed_urls = site.input_urls
        try:
            import src.artifacts as artifacts

            artifacts.write_json(
                artifacts.scrapers_key(slug, "input_urls.json"),
                {"urls": _seed_urls},
            )
        except Exception as exc:
            logger.warning("scraper_exec: seed write failed: %s", exc)

    if site.scraping_method in BROWSER_METHODS:
        from django.conf import settings

        service_url = getattr(
            settings, "BROWSER_SERVICE_URL", "http://browser_service:8001"
        )
        # Stateless /scrape: POST the scraper SOURCE (read from FM) + persist
        # the returned output back to FM. Sibling files staged from FM.
        _extra: dict[str, str] = {}
        for _sf in ("input_urls.json", "discovery_config.json"):
            try:
                import src.artifacts as artifacts

                _txt = artifacts.read_text(f"scrapers/{slug}/{_sf}")
            except Exception:
                _txt = None
            if _txt is not None:
                # [wave-14 job-133] the staged seed gets the same full-host
                # filter as every other surface.
                if _sf == "input_urls.json":
                    try:
                        from src.seed_urls import filter_seed_payload

                        _payload, _drops = filter_seed_payload(
                            json.loads(_txt), site.url or ""
                        )
                        if _drops:
                            _txt = json.dumps(_payload)
                            logger.warning(
                                "scraper_exec staging for %s: filtered seed "
                                "file — %s", slug, _drops,
                            )
                    except Exception:
                        pass
                _extra[_sf] = _txt
        scrape_json = {
            "scraper_source": _source,
            "scraper_name": os.path.basename(key),
            "extra_files": _extra,
            "args": list(cli_args) if cli_args else [],
            "timeout": 3600,
            # [wave-33 C3] synchronous user-facing hold — no crash-retry ladder.
            "max_retries": 1,
        }
        if getattr(site, "needs_akamai_bypass", False):
            scrape_json["env_overrides"] = {"STEALTH_BROWSER": "cloak"}
        try:
            # W8: cap the synchronous hold — this request occupies a gunicorn
            # worker (and, post-W4, a SCRAPE slot) for the whole duration.
            # [wave-85] the caller may bound the hold tighter (lane-1 test
            # budget); the default path is byte-identical (min(3600, 1200)).
            _hold = int(timeout_seconds) if timeout_seconds else 3600
            _rerun_timeout = min(_hold, 1200)
            scrape_json["timeout"] = _rerun_timeout
            from agents.tools.browser_http import post_scrape_with_retry

            _res = post_scrape_with_retry(
                f"{service_url}/scrape",
                scrape_json,
                timeout=_rerun_timeout + 60,
            )
            if not _res.ok:
                return (None, 0, _res.error or "browser_service scrape failed")
            result = _res.data
            _content = result.get("output_content") or ""
            _name = result.get("output_name") or ""
            if _content and _name and slug:
                # [wave-55 GAP-6] Gate before publishing — the service's own
                # product_count describes the UNGATED rows, so recompute the
                # count from what actually ships.
                payload = None
                count: int
                try:
                    gated, _gate_notes = _gate_rerun_output(json.loads(_content))
                    from src.content_types import count_items_in_output

                    count = count_items_in_output(gated)
                    _content = json.dumps(gated)
                    payload = gated
                    if _record_gate_notes(_gate_notes):
                        logger.warning(
                            "scraper_exec %s: %s", slug, " | ".join(_gate_notes)
                        )
                except Exception:
                    # [wave-55 GAP-A] Not JSON / gate unavailable: the
                    # service's count is all there is — never zero a real
                    # re-run on a read failure.
                    count = result.get("product_count", 0)
                _publish_output(slug, _name, _content)
                return (payload, count, None)
            # [wave-55 GAP-A r12] A 200 with no output bytes is not a credit
            # and not a 500: nothing published → the service's count stands,
            # but there is no payload to project from.
            return (None, result.get("product_count", 0), None)
        except Exception as e:
            logger.error("scraper_exec: browser_service failed: %s", e)
            return (None, 0, str(e) or "browser_service scrape failed")

    # ── Local exec: stage the FM source to a tmp dir, run it, publish. ──
    try:
        import tempfile

        with tempfile.TemporaryDirectory() as _td:
            _local = os.path.join(_td, os.path.basename(key) or "scraper.py")
            with open(_local, "w", encoding="utf-8") as _f:
                _f.write(_source)
            # [wave-85] cli_args ride the command; timeout_seconds bounds the
            # subprocess (default 3600 — byte-identical when omitted).
            _cmd = ["python3", _local]
            if cli_args:
                _cmd.extend(list(cli_args))
            result = subprocess.run(
                _cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds or 3600,
                cwd=_td,
            )
            if result.returncode != 0:
                return (
                    None, 0,
                    f"local scraper run failed rc={result.returncode}: "
                    f"{(result.stderr or '')[:300]}",
                )
            outs = sorted(
                f for f in os.listdir(_td)
                if f.startswith("output_") and f.endswith(".json")
            )
            if not outs:
                return (None, 0, "local scraper produced no output_*.json")
            with open(os.path.join(_td, outs[-1]), encoding="utf-8") as f:
                data = json.load(f)
            data, _gate_notes = _gate_rerun_output(data)
            if _record_gate_notes(_gate_notes):
                logger.warning("scraper_exec %s: %s", slug, " | ".join(_gate_notes))
            if slug:
                try:
                    import src.artifacts as artifacts

                    artifacts.write_json(
                        artifacts.scrapers_key(slug, outs[-1]), data
                    )
                except Exception as exc:
                    logger.warning("scraper_exec: publish %s failed: %s", outs[-1], exc)
            from src.content_types import count_items_in_output

            return (data, count_items_in_output(data), None)
    except Exception as e:
        logger.error("scraper_exec: local execution failed: %s", e)
        return (None, 0, f"local execution failed: {e}")
