"""[wave-76 G1] Slug-first Site matching — URL drift must find the Site row.

The live falsifier (prod job 735, 2026-12): a re-run whose URL drifted from
the Site row's stored URL (site stored
``https://books.toscrape.com/catalogue/page-1.html``, job submitted
``https://books.toscrape.com/``) missed every URL-exact lookup —
``check_tracker._find_site`` returned None, the duplicate-slug
``Site.objects.create`` died on ``site_slug_unique`` (swallowed), and the
graph proceeded WITHOUT the Site row and WITHOUT skip flags: a silent FULL
REBUILD on a re-run that should have reused everything.

``find_site`` is the one ladder every rerun-critical lookup delegates to:

1. exact ``rstrip("/")`` — today's behavior, byte-identical for exact
   matches;
2. scheme-swapped / trailing-slash variants (there is NO scheme
   normalization anywhere in the write path, so ``http``↔``https`` drift is
   pure storage luck);
3. slug arm — a row with ``slug == _generate_slug(url)`` is adopted ONLY
   when the hosts are equal (www/port-stripped). The slug is non-injective
   (``books.toscrape.com`` and ``books-toscrape.com`` both slug to
   ``books-toscrape-com``) so a same-slug DIFFERENT-host row is never
   adopted.
"""

from urllib.parse import urlparse


def _url_host(url: str) -> str:
    """www/port-stripped lowercase hostname — the host-equality key.

    ``urlparse(...).hostname`` already lowercases and drops the port; the
    ``www.`` prefix is stripped here because ``_generate_slug`` mints slugs
    from the www-stripped host (a site stored with ``www.`` must compare
    equal to its bare-host variant, and vice versa).
    """
    try:
        host = (urlparse(url or "").hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def _url_variants(url: str) -> set[str]:
    """The URL candidate set for exact-match lookups: rstrip'd base, trailing
    slash, and the scheme-swapped pair (``http``↔``https``)."""
    base = (url or "").rstrip("/")
    variants = {base, base + "/"}
    if base.startswith("http:"):
        swapped = "https" + base[4:]
    elif base.startswith("https:"):
        swapped = "http" + base[5:]
    else:
        swapped = None
    if swapped:
        variants |= {swapped, swapped + "/"}
    return variants


def find_site(url: str):
    """Site row for a (possibly drifted) URL, or None. Ladder: exact
    rstrip("/") -> scheme-swapped variants -> slug arm with host equality.
    Degrades to None on any error."""
    try:
        from scraper.models import Site

        base = (url or "").rstrip("/")
        if not base:
            return None
        # Step 1 — today's behavior, byte-identical for exact matches.
        row = Site.objects.filter(url=base).first()
        if row is not None:
            return row
        # Step 2 — scheme/trailing-slash variants.
        row = Site.objects.filter(url__in=sorted(_url_variants(url))).first()
        if row is not None:
            return row
        # Step 3 — slug arm, gated on host equality (slug is non-injective).
        from scraper.tasks import _generate_slug  # lazy — NEVER duplicate

        slug = _generate_slug(url)
        if not slug:
            return None
        host = _url_host(url)
        for row in Site.objects.filter(slug=slug):
            if _url_host(row.url) == host:
                return row
        return None
    except Exception:
        return None
