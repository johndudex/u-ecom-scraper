"""[wave-67 S2] Deterministic sitemap discovery rung.

1309 (cotswoldco): 6 writer windows / 7 tester cycles re-derived render-based
discovery against a client-hydrated listing while the site's sitemap held
9677 locs → 43 PDP URLs — the lane tester E validated and the final
execution ran in 3.4s. This module makes that lane a first-class deterministic
rung the strategy layer can prescribe (``discovery_lane: "sitemap"``) instead
of hoping a writer reinvents it mid-storm.

HTTP-only (no Playwright import — src/ convention): sitemap documents come
from the caller's fetch callable (the generated scraper passes its existing
``fetch_page``; the default rides ``src.http_fetch``). PDP-leaf
classification reuses src.discovery's yield-quality scorer, and the return
is a real ``DiscoveryResult`` so the discovery-coverage gate reads it
unchanged.

Fetch cascade (deterministic order): robots.txt ``Sitemap:`` directives →
``/sitemap.xml`` → ``/sitemap_index.xml`` → child sitemaps (loc ending in
``.xml``, bounded). Honest stop reasons: ``navigate_error`` when NOTHING
could be fetched (an access wall), ``no_new_items`` when sitemaps were
reachable but yielded no usable locs, ``target_met`` when the cap truncated
the ranked yield.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from src.discovery import (
    DiscoveryResult,
    StopReason,
    _pdp_score,
    pdp_candidates,
    rank_pdp,
)

logger = logging.getLogger(__name__)

_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.IGNORECASE)
_ROBOTS_SITEMAP_RE = re.compile(r"^\s*Sitemap:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
DEFAULT_SITEMAP_PATHS = ("/sitemap.xml", "/sitemap_index.xml")
ROBOTS_PATH = "/robots.txt"
MAX_ROBOTS_DIRECTIVES = 5


def _max_children_default() -> int:
    try:
        return int(os.environ.get("SITEMAP_MAX_CHILDREN", "10"))
    except Exception:
        return 10


def _max_locs_default() -> int:
    try:
        return int(os.environ.get("SITEMAP_MAX_LOCS", "50000"))
    except Exception:
        return 50000


def _locs_from_body(body: Any) -> list[str]:
    """Extract ``<loc>`` entries from raw XML text OR a BeautifulSoup tree
    (drafts fetch through ``fetch_page`` → ``(soup, status)``)."""
    if body is None:
        return []
    if hasattr(body, "findall"):  # BeautifulSoup-like
        out = []
        for el in body.findall("loc"):
            try:
                text = (el.get_text() or "").strip()
            except Exception:
                text = ""
            if text:
                out.append(text)
        return out
    seen: set[str] = set()
    out = []
    for m in _LOC_RE.finditer(str(body)):
        u = m.group(1).strip()
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _shape(url: str) -> tuple:
    """The path shape a known PDP calibrates: (first segment, depth).
    Product catalogs are shape-consistent; category trees are not."""
    try:
        segs = [s for s in (urlsplit(url).path or "").split("/") if s]
        return (segs[0] if segs else "", len(segs))
    except Exception:
        return ("", 0)


def _default_http_get(url: str):
    """Lazily-built default fetcher riding src.http_fetch's ladder."""
    from src.http_fetch import create_fetch_page

    return create_fetch_page()(url)


def discover_item_urls(
    start_url: str,
    http_get: Callable[[str], Any] | None = None,
    *,
    known_pdp_url: str = "",
    target_urls: int = 200,
    max_locs: int | None = None,
    max_children: int | None = None,
    on_progress: Callable[[int, int, list[str]], None] | None = None,
) -> DiscoveryResult:
    """Discover PDP URLs from the site's sitemaps — the deterministic lane.

    Parameters
    ----------
    start_url
        Any URL on the target site (the origin is derived from it).
    http_get
        ``url -> body`` where body is raw XML text, a BeautifulSoup tree, or
        a ``(body, status)`` tuple (the draft's ``fetch_page`` shape).
        ``None`` bodies / non-2xx status / raised exceptions all count as
        fetch failures. Default: ``src.http_fetch.create_fetch_page()``.
    known_pdp_url
        A measured PDP (the strategy layer's sample URL). Locs sharing its
        path shape rank first — the one measurement the classifier can trust.
    target_urls
        Stop once this many PDP candidates are kept.
    max_locs / max_children
        Caps: total locs parsed, child sitemaps fetched.

    Returns
    -------
    DiscoveryResult
        ``urls`` (ranked most-PDP-like first), ``stop_reason``, and
        ``pages_visited`` = sitemap documents fetched. Compatible with the
        discovery-coverage gate.
    """
    getter = http_get or _default_http_get
    max_children = int(max_children or _max_children_default())
    max_locs = int(max_locs or _max_locs_default())
    try:
        parts = urlsplit(start_url)
        origin = f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""
    except Exception:
        origin = ""
    if not origin:
        return DiscoveryResult(
            urls=[], stop_reason=StopReason.NAVIGATE_ERROR.value, pages_visited=0
        )

    visited = 0

    def _fetch(url: str) -> Any:
        nonlocal visited
        try:
            res = getter(url)
        except Exception as exc:
            logger.info("sitemap_discovery: fetch of %s failed: %s", url, exc)
            return None
        if res is None:
            return None
        status = 200
        body: Any = res
        if isinstance(res, tuple):
            body = res[0]
            try:
                status = int(res[1] or 0)
            except Exception:
                status = 0
        if body is None or (status and not (200 <= status < 300)):
            return None
        visited += 1
        return body

    # ── 1. Candidate sitemap documents, in the deterministic cascade order:
    # the canonical two paths, then robots.txt's Sitemap: directives.
    candidates: list[str] = [origin + p for p in DEFAULT_SITEMAP_PATHS]
    robots_body = _fetch(origin + ROBOTS_PATH)
    if robots_body is not None:
        try:
            robots_text = (
                robots_body.get_text()
                if hasattr(robots_body, "get_text")
                else str(robots_body)
            )
            candidates += [
                m.group(1).strip()
                for m in _ROBOTS_SITEMAP_RE.finditer(robots_text or "")
            ][-MAX_ROBOTS_DIRECTIVES:]
        except Exception:
            pass

    locs: list[str] = []
    children: list[str] = []
    fetched_any = False
    for doc in candidates:
        if len(locs) >= max_locs:
            break
        body = _fetch(doc)
        if body is None:
            continue
        fetched_any = True
        for u in _locs_from_body(body):
            if u.endswith(".xml"):
                children.append(u)
            else:
                locs.append(u)
        if locs:
            break  # the first document with real locs wins (deterministic)

    # ── 2. Child sitemaps (bounded) until the loc budget / target is met.
    for child in children[:max_children]:
        if len(locs) >= max_locs or len(locs) >= target_urls * 10:
            break
        body = _fetch(child)
        if body is None:
            continue
        fetched_any = True
        for u in _locs_from_body(body):
            if not u.endswith(".xml"):
                locs.append(u)
                if len(locs) >= max_locs:
                    break

    if not fetched_any:
        return DiscoveryResult(
            urls=[],
            stop_reason=StopReason.NAVIGATE_ERROR.value,
            pages_visited=visited,
        )
    if not locs:
        return DiscoveryResult(
            urls=[],
            stop_reason=StopReason.NO_NEW_ITEMS.value,
            pages_visited=visited,
        )

    # ── 3. PDP classification with the SAME scorer src.discovery uses.
    # Defensive floor identical to pdp_candidates: an all-zero yield is kept,
    # never emptied on a guess. Sample-shape calibration is a stable
    # re-order (sorted() is stable), never a drop.
    kept = pdp_candidates(locs, min_score=1)
    ranked = rank_pdp(kept)
    if known_pdp_url:
        sample_shape = _shape(known_pdp_url)
        ranked = sorted(
            ranked,
            key=lambda u: (0 if _shape(u) == sample_shape else 1, -_pdp_score(u)),
        )
    urls = ranked[:target_urls]
    stop = (
        StopReason.TARGET_MET.value
        if len(ranked) > target_urls
        else StopReason.NO_NEXT_LINK.value
    )
    if on_progress:
        try:
            on_progress(visited, len(urls), urls)
        except Exception:
            pass
    return DiscoveryResult(urls=urls, stop_reason=stop, pages_visited=visited)
