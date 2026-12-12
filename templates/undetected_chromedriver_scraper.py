#!/usr/bin/env python3
"""
SeleniumBase UC Mode Scraper Template

Uses SeleniumBase UC Mode (undetected-chromedriver wrapper) to bypass anti-bot
protection (Akamai, Cloudflare). Uses Xvfb virtual display for Docker/headless
Linux environments.

Anti-bot sites (Akamai Bot Manager, Cloudflare Bot Management) detect multi-page
scraping sessions and block them. This template uses a PER-PAGE SESSION architecture:
each product page gets its own fresh SB() session so blocked sessions don't cascade.
Discovery (Phase 1) uses a single session with automatic reset on block detection.

Supports two modes:
1. Single-phase: product URLs provided via --urls or --input
2. Two-phase: category seed URLs provided, product URLs discovered at runtime

Usage:
    python3 scraper.py                    # reads input_urls.json from same folder
    python3 scraper.py --input urls.json  # explicit input file
    python3 scraper.py --urls url1 url2     # URLs as CLI arguments
    python3 scraper.py --sample               # scrape only 5 products
    python3 scraper.py --category-url "https://shop.com/category" --limit 3  # two-phase discovery
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from seleniumbase import SB

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# src.* is imported from the REPO ROOT (PROJECT_ROOT), never from the draft's
# parent: a parent-of-file insert puts workspace/ on sys.path[0] and a stray
# workspace/src/ package shadows the pipeline's src/ (audit 2026-10-05 C1).
PROJECT_ROOT = os.environ.get(
    "PROJECT_ROOT", os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))
)
sys.path.insert(0, PROJECT_ROOT)

from src.ban_guard import (  # noqa: E402
    BanBreaker,
    attempt_recheck,
    classify_ban,
    decide_ban_verdict,
    title_is_challenge_vocabulary,
)
from src.proxy import ProxyConfig

SITE_NAME = "{SITE_NAME}"
SITE_URL = "{SITE_URL}"
PLATFORM = "{PLATFORM}"
SCRAPING_METHOD = "seleniumbase_uc"
SITE_SLUG = "{SITE_SLUG}"
CURRENCY = "{CURRENCY}"

PRODUCT_LISTING_URL = "{PRODUCT_LISTING_URL}"
SRC_URL = "{PRODUCT_LISTING_URL}"
DELAY_BETWEEN_REQUESTS = {DELAY_BETWEEN_REQUESTS}
WARMUP_WAIT = 15
UC_RECONNECT_TIME = 4
SESSIONS_BEFORE_FULL_RESET = 10

# Unique per process: a second-resolution timestamp collides when two runs
# of this draft start in the same second (job-71 popsockets — the discovery
# run's empty products array overwrote the passing extraction result).
TIMESTAMP = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S_%f")
OUTPUT_FILE = os.path.join(SCRIPT_DIR, f"output_{TIMESTAMP}_{os.getpid()}.json")
INPUT_FILE = os.path.join(SCRIPT_DIR, "input_urls.json")
LOG_FILE = os.path.join(os.path.dirname(SCRIPT_DIR.rstrip("/")), "logs", f"{SITE_SLUG}.log")

os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


@dataclass
class Product:
    id: int = 0
    title: str = ""
    price: str = ""
    availability: str = ""
    original_price: str = ""
    currency: str = ""
    url: str = ""
    src_url: str = ""
    location: str = ""
    status_code: int = 0
    scraped_at: str = ""
    remarks: str = ""
    description: str = ""
    images: list[str] = field(default_factory=list)
    brand: str = ""
    sku: str = ""

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "price": self.price,
            "availability": self.availability,
            "original_price": self.original_price,
            "currency": self.currency,
            "url": self.url,
            "src_url": self.src_url,
            "location": self.location,
            "status_code": self.status_code,
            "scraped_at": self.scraped_at,
            "remarks": self.remarks,
        }
        if self.description:
            result["description"] = self.description
        if self.images:
            result["images"] = self.images
        if self.brand:
            result["brand"] = self.brand
        if self.sku:
            result["sku"] = self.sku
        return result


def clean_html(html_str: str) -> str:
    if not html_str:
        return ""
    text = re.sub(r"<[^>]+>", " ", html_str)
    text = re.sub(r"&[a-zA-Z]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


DETECT_BLOCK_JS = """
var bodyText = document.body ? document.body.innerText.toUpperCase() : '';
if (bodyText.indexOf('UNFORTUNATELY WE ARE UNABLE TO GIVE YOU ACCESS') !== -1) return 'akamai';
if (bodyText.indexOf('JUST A MOMENT') !== -1) return 'cloudflare';
if (bodyText.indexOf('ACCESS DENIED') !== -1) return 'generic';
return null;
"""

ACCEPT_COOKIES_JS = """
var btns = document.querySelectorAll("button[data-auto-id='accept-cookie-btn']");
if (btns.length > 0) { btns[0].click(); return true; }
var all = document.querySelectorAll('button');
for (var i = 0; i < all.length; i++) {
    var t = all[i].textContent.trim().toLowerCase();
    if (t === 'accept' || t === 'accept all cookies' || t === 'accept all') {
        all[i].click(); return true;
    }
}
return false;
"""

EXTRACT_PRODUCT_JS = """
var product = {
    title: '',
    price: '',
    availability: '',
    original_price: '',
    currency: '',
    url: window.location.href,
    src_url: arguments[0] || '',
    location: '',
    remarks: '',
    brand: '',
    sku: ''
};

var jsonld = null;
var scripts = document.querySelectorAll('script[type="application/ld+json"]');
for (var i = 0; i < scripts.length; i++) {
    try {
        var data = JSON.parse(scripts[i].textContent);
        var items = Array.isArray(data) ? data : [data];
        for (var j = 0; j < items.length; j++) {
            if (items[j]['@type'] === 'Product' || items[j]['@type'] === 'ProductGroup') {
                jsonld = items[j];
                break;
            }
        }
        if (jsonld) break;
    } catch(e) {}
}

product.title = (jsonld && jsonld.name) || '';
if (!product.title) {
    var titleEl = document.querySelector('h1');
    product.title = titleEl ? titleEl.textContent.trim() : '';
}

if (jsonld && jsonld.offers) {
    var offers = Array.isArray(jsonld.offers) ? jsonld.offers[0] : jsonld.offers;
    product.price = offers.price || '';
    var highPrice = offers.highPrice || '';
    if (highPrice && parseFloat(highPrice) > parseFloat(product.price || 0)) {
        product.original_price = highPrice;
    }
    product.currency = offers.priceCurrency || '';
    var avail = offers.availability || '';
    product.availability = avail.indexOf('InStock') !== -1 ? 'In Stock' : 'Out of Stock';
} else {
    var priceEl = document.querySelector('[data-testid*="price"], .product-price, .price, [class*="price-current"]');
    product.price = priceEl ? priceEl.textContent.trim() : '';
}

product.brand = (jsonld && jsonld.brand && jsonld.brand.name) || '';
product.sku = (jsonld && jsonld.sku) || '';

return product;
"""

EXTRACT_PRODUCT_URLS_JS = """
var links = document.querySelectorAll('a[href]');
var seen = {};
var unique = [];
for (var i = 0; i < links.length; i++) {
    var href = links[i].getAttribute('href');
    if (href && !seen[href]) {
        seen[href] = true;
        if (href.indexOf('http') !== 0) {
            href = window.location.origin + href;
        }
        unique.push(href);
    }
}
return unique;
"""

EXTRACT_IMAGES_JS = """
var images = [];
var imgEls = document.querySelectorAll('img[src]');
for (var i = 0; i < imgEls.length; i++) {
    var src = imgEls[i].getAttribute('src');
    if (src && src.indexOf('data:') !== 0 && src.indexOf('logo') === -1
        && src.indexOf('icon') === -1 && src.indexOf('sprite') === -1
        && src.indexOf('pixel') === -1) {
        images.push(src);
    }
}
return images;
"""

CHECK_REDIRECT_JS = """
var url = window.location.href;
if (url.indexOf('careers.pvh.com') !== -1 ||
    url.indexOf('oops') !== -1 ||
    url.indexOf('unavailable') !== -1 ||
    url.indexOf('not-found') !== -1) {
    return 'redirect';
}
return null;
"""

SESSION_KWARGS = {
    "uc": True,
    "xvfb": True,
}


def _relay_port_alive(port: int) -> bool:
    """[wave-91 F14] Liveness-probe a staged relay port.

    browser_service stages ``SCRAPER_UC_RELAY_PORT`` at draft launch; the
    service may restart between staging and this read. A dead port must fall
    through to the self-relay (or no proxy), never hang the first page open.
    """
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1.0)
    try:
        return sock.connect_ex(("127.0.0.1", int(port))) == 0
    except Exception:
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


# [wave-93.2 D1] Ports this process already preflighted OK (one CONNECT per
# process — _make_sb_kwargs runs per page session; never re-charge it).
_PREFLIGHTED_PORTS: set[int] = set()
_RELAY_PREFLIGHT_TARGET = ("www.example.com", 80)


def _relay_upstream_preflight(port: int) -> bool:
    """[wave-93.2 D1] CONNECT through the relay to a neutral target.

    A TCP-alive relay whose UPSTREAM is dead (expired residential session,
    unusable creds) serves Chrome the ERR_SSL_PROTOCOL_ERROR error page as
    "content" — the prod yeti run 'succeeded' with that junk row. One tiny
    CONNECT here converts it into a loud UcRelayUnavailable before the run
    burns its budget. Proxy values are never logged.
    """
    import socket

    host, target_port = _RELAY_PREFLIGHT_TARGET
    req = (
        f"CONNECT {host}:{target_port} HTTP/1.1\r\n"
        f"Host: {host}:{target_port}\r\n\r\n"
    ).encode("latin1")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.settimeout(5.0)
            sock.sendall(req)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                buf += chunk
    except OSError as exc:
        logger.error(
            "uc relay preflight FAILED (port %s): %s: %s — the relay's "
            "upstream is unreachable; refusing a junk SSL-error run",
            port, type(exc).__name__, str(exc)[:120],
        )
        return False
    first_line = buf.split(b"\r\n", 1)[0].decode("latin1", "replace").strip()
    toks = first_line.split()
    code = toks[1] if len(toks) >= 2 else ""
    if code != "200":
        logger.error(
            "uc relay preflight FAILED (port %s): upstream answered %r — "
            "refusing a junk SSL-error run (residential creds/upstream "
            "unusable)", port, first_line[:60],
        )
        return False
    logger.info("uc relay preflight OK (port %s)", port)
    return True


class UcRelayUnavailable(RuntimeError):
    """[wave-93.2 D1] The UC transport has no usable local auth relay.

    Raised instead of silently connecting proxyless: a UC draft scraping
    direct is a guaranteed junk run (the transport exists because the probe
    proved only the residential UC identity opens the site), and a silent
    proxyless run reads as a site failure while it is a configuration
    failure. ``--no-proxy`` is the explicit opt-out for deliberate direct
    runs — it bypasses this error.
    """


def _self_relay_port() -> int:
    """Draft-side fallback relay start (plan D2).

    Only reached when ``SCRAPER_UC_RELAY_PORT`` was NOT staged by the runner
    (a draft run outside browser_service, e.g. a local manual run). Uses the
    repo-root src.proxy residential config — the runner staging exists
    precisely so the normal path never needs this. Proxy values are never
    logged.
    """
    try:
        from src import uc_relay

        def _residential_loader():
            cfg = ProxyConfig().config.get("residential") or {}
            return (
                cfg.get("host"),
                cfg.get("port"),
                cfg.get("username"),
                cfg.get("password"),
            )

        uc_relay.set_credential_loader(_residential_loader)
        return uc_relay.get_relay_port() or 0
    except Exception as e:
        logger.warning(f"uc self-relay unavailable: {type(e).__name__}: {str(e)[:120]}")
        return 0


def _make_sb_kwargs(extra: dict | None = None, no_proxy: bool = False) -> dict[str, Any]:
    kwargs = dict(SESSION_KWARGS)

    if not no_proxy:
        # [wave-91] UC transport proxying: Chrome points at the LOCAL AUTH
        # RELAY on 127.0.0.1 with NO credentials — the relay injects
        # Proxy-Authorization toward the residential upstream. Inline
        # user:pass and proxy-auth extensions NEVER authenticate on Chrome
        # 158, and a 407 raises a native auth dialog that deadlocks UC's
        # reconnect — the relay is the only working auth path (the old MV2
        # extension path is deleted, not gated). Port source, in order: the
        # staged SCRAPER_UC_RELAY_PORT (liveness-probed), else the
        # draft-side self-relay; neither available → no proxy flags at all
        # (direct connection, exactly like the old no-creds path).
        port = 0
        staged = (os.environ.get("SCRAPER_UC_RELAY_PORT") or "").strip()
        if staged.isdigit():
            port = int(staged)
            if not _relay_port_alive(port):
                logger.warning(
                    f"Staged relay port {port} is dead — falling back to the self-relay"
                )
                port = 0
        if not port:
            port = _self_relay_port()
        if port:
            # [wave-93.2 D1] Pre flight the relay's UPSTREAM once per process:
            # a TCP-alive relay with a dead upstream is the prod junk-run
            # shape (Chrome renders the SSL-error page as "content"). A race
            # can kill the upstream AFTER the runner's staging preflight, and
            # the self-relay path never had one at all.
            if port not in _PREFLIGHTED_PORTS:
                if not _relay_upstream_preflight(port):
                    logger.error(
                        "UC RELAY UNAVAILABLE: relay port %s is alive but its "
                        "upstream is unusable — refusing a proxyless-quality "
                        "junk run; pass --no-proxy to connect deliberately "
                        "direct",
                        port,
                    )
                    raise UcRelayUnavailable(
                        f"uc relay unavailable: port {port} alive but upstream "
                        "preflight failed (expired/unusable residential "
                        "session) — refusing a junk run"
                    )
                _PREFLIGHTED_PORTS.add(port)
            kwargs["proxy"] = f"127.0.0.1:{port}"
            kwargs["chromium_arg"] = [
                f"--proxy-server=http://127.0.0.1:{port}",
                "--disable-blink-Features=AutomationControlled",
            ]
            logger.info(f"Proxy configured: local auth relay 127.0.0.1:{port}")
        else:
            # [wave-93.2 D1] LOUD, not silent: a proxyless UC run returns
            # junk rows with a clean exit (the prod yeti shape), so the
            # missing-transport case must die here, unambiguously.
            logger.error(
                "UC RELAY UNAVAILABLE: no staged SCRAPER_UC_RELAY_PORT and "
                "the self-relay did not start (residential creds "
                "unconfigured / kill switch / upstream dead) — refusing a "
                "proxyless UC run (it would scrape as the datacenter "
                "identity and return junk); pass --no-proxy to connect "
                "deliberately direct"
            )
            raise UcRelayUnavailable(
                "uc relay unavailable: no staged SCRAPER_UC_RELAY_PORT and "
                "self-relay start failed (residential creds unconfigured / "
                "kill switch / upstream dead) — refusing a proxyless UC run "
                "(use --no-proxy for a deliberate direct run)"
            )

    if extra:
        kwargs.update(extra)
    return kwargs


def open_page(driver, url, reconnect_time=UC_RECONNECT_TIME) -> bool:
    """Navigate to a URL. Returns False if page shows redirect/block."""
    try:
        driver.uc_open_with_reconnect(url, reconnect_time=reconnect_time)
        time.sleep(3)
        redirect = driver.execute_script(CHECK_REDIRECT_JS)
        if redirect:
            logger.warning(f"Redirect/block detected on {url}: {redirect}")
            return False
        return True
    except Exception as e:
        logger.error(f"Failed to open {url}: {e}")
        return False


def warmup_session(driver) -> bool:
    logger.info(f"Warming up session: visiting {SITE_URL}")
    if not open_page(driver, SITE_URL):
        logger.error("Warm-up page failed (redirect/block)")
        return False

    logger.info(f"Waiting {WARMUP_WAIT}s for anti-bot sensor data collection...")
    time.sleep(WARMUP_WAIT)

    block_type = driver.execute_script(DETECT_BLOCK_JS)
    if block_type:
        logger.error(f"{block_type.upper()} BLOCK DETECTED during warm-up")
        return False

    clicked = driver.execute_script(ACCEPT_COOKIES_JS)
    if clicked:
        logger.info("Accepted cookies")
        time.sleep(2)

    logger.info("Warm-up complete")
    return True


def scrape_product_per_session(url: str, src_url: str, index: int, no_proxy: bool = False) -> dict[str, Any]:
    """Create a fresh SB() session for each product page to avoid session-level anti-bot detection."""
    try:
        with SB(**_make_sb_kwargs(no_proxy=no_proxy)) as sb:
            driver = sb.driver
            if not open_page(driver, url):
                return {
                    "id": index,
                    "title": "",
                    "price": "",
                    "availability": "",
                    "original_price": "",
                    "currency": CURRENCY,
                    "url": url,
                    "src_url": src_url,
                    "location": "",
                    "status_code": 403,
                    "scraped_at": datetime.now(timezone.utc).isoformat(),
                    "remarks": "Redirect/block on initial page load",
                }

            # [wave-93 F2] EXTRACT-FIRST: extraction runs BEFORE any block
            # classification — a content-bearing page is a SUCCESS (breaker
            # reset) regardless of PROSE markers; the measured arms (strong
            # vendor/tech markers, challenge-title vocabulary) still run even
            # when a title extracted [reviews N2].
            data = driver.execute_script(EXTRACT_PRODUCT_JS, src_url)
            images = driver.execute_script(EXTRACT_IMAGES_JS) or []

            product = Product(
                id=index,
                title=data.get("title", ""),
                price=data.get("price", ""),
                availability=data.get("availability", ""),
                original_price=data.get("original_price", ""),
                currency=data.get("currency", CURRENCY),
                url=url,
                src_url=src_url,
                location=data.get("location", ""),
                status_code=200,
                scraped_at=datetime.now(timezone.utc).isoformat(),
                remarks=data.get("remarks", ""),
                brand=data.get("brand", ""),
                sku=data.get("sku", ""),
                images=images,
            )

            try:
                _page_html = driver.page_source or ""
            except Exception:
                _page_html = ""

            if product.title:
                # [wave-93 N2] the h1-fallback wall shape: the UC title is
                # JSON-LD OR the first <h1>, so an Akamai wall whose
                # <h1>Access Denied</h1> becomes the "extracted" title. The
                # EXTRACT-FIRST decision still runs (strong markers +
                # challenge-title vocabulary) — a wall bans DESPITE the
                # title; only the generic small-page arm is suppressed.
                if decide_ban_verdict(product.title, 200, _page_html) == "ban":
                    return {
                        "id": index,
                        "title": "",
                        "price": "",
                        "availability": "",
                        "original_price": "",
                        "currency": CURRENCY,
                        "url": url,
                        "src_url": src_url,
                        "location": "",
                        "status_code": 403,
                        "scraped_at": datetime.now(timezone.utc).isoformat(),
                        "remarks": "Block detected: challenge title/markers on a titled page",
                    }

            if not product.title:
                # [wave-93 F2] extraction empty -> the measured-block verdict:
                # the in-page DETECT_BLOCK_JS evidence (Akamai/Cloudflare/
                # generic) or a ban-marker hit anywhere in the served DOM
                # (classify_ban's strong markers; generic tokens only on small
                # pages). Both surface as status 403 + "Block detected:"
                # remarks so the main loop's BanBreaker sees a measured ban —
                # a clean 200 with an empty title stays neutral.
                try:
                    _block_verdict = driver.execute_script(DETECT_BLOCK_JS)
                except Exception:
                    _block_verdict = None
                if not _block_verdict:
                    # _page_html was captured above (hoisted for the N2
                    # titled-page decision) — reuse it, no second page_source.
                    if classify_ban(200, _page_html):
                        _block_verdict = "ban markers"
                if _block_verdict:
                    return {
                        "id": index,
                        "title": "",
                        "price": "",
                        "availability": "",
                        "original_price": "",
                        "currency": CURRENCY,
                        "url": url,
                        "src_url": src_url,
                        "location": "",
                        "status_code": 403,
                        "scraped_at": datetime.now(timezone.utc).isoformat(),
                        "remarks": f"Block detected: {_block_verdict}",
                    }
                product.status_code = 0
                product.remarks = "No title found — page may not have loaded"

            return product.to_dict()

    except UcRelayUnavailable:
        # [wave-93.2 D1] Transport misconfigured — loud, never dressed up as
        # a session-error row (that shape read as "0 rows, exit 0" in prod).
        raise
    except Exception as e:
        logger.error(f"  [{index}] Session failed for {url}: {e}")
        return {
            "id": index,
            "title": "",
            "price": "",
            "availability": "",
            "original_price": "",
            "currency": CURRENCY,
            "url": url,
            "src_url": src_url,
            "location": "",
            "status_code": 0,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "remarks": f"Session error: {str(e)[:200]}",
        }


def discover_product_urls(driver, category_url: str) -> list[str]:
    open_page(driver, category_url)
    if driver.current_url != category_url and "/oops" not in (driver.current_url or ""):
        logger.warning(f"Redirected during discovery, got {driver.current_url}")
        return []
    return driver.execute_script(EXTRACT_PRODUCT_URLS_JS) or []


def load_urls_from_file(filepath: str) -> list[str]:
    with open(filepath, encoding="utf-8") as f:
        data = json.load(f)
    return data.get("urls", [])


def save_urls_to_file(filepath: str, urls: list[str]) -> None:
    # [job-77] A 0-URL discovery must not DESTROY an existing seed file: the
    # adoreme execution discovered 0 under a PDP listing and left a 16-byte
    # {"urls": []} as the site's canonical input_urls.json. Skip the empty
    # overwrite when a seed already exists; a non-empty refresh still writes.
    if not urls and os.path.exists(filepath):
        logger.warning(f"Refusing to overwrite {filepath} with an empty URL list")
        return
    os.makedirs(os.path.dirname(filepath) if os.path.dirname(filepath) else ".", exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump({"urls": urls}, f, indent=2, ensure_ascii=False)
    logger.info(f"Saved {len(urls)} URLs to {filepath}")


# NOTE: run_execution passes --fresh-discovery/--listing-url on nav jobs; this
# template does not declare them (they are stripped). Its main() exits 1 with
# no URLs — an honest crash, never a silent seed-only run.
def write_output(results, failed, start_time, banned_abort=None) -> None:
    """Write the standard output artifact (rows gathered so far). When
    ``banned_abort`` is set, stamp ``metadata.banned_abort`` so the cascade's
    classifier sees a measured mid-crawl block, not a vague low-count run."""
    output = {
        "site": {
            "name": SITE_NAME,
            "url": SITE_URL,
            "platform": PLATFORM,
            "scraping_method": SCRAPING_METHOD,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        },
        "products": results,
        "metadata": {
            "scraping_duration_seconds": round(time.time() - start_time, 2),
            "failed_products": failed,
            "rate_limit_delay": DELAY_BETWEEN_REQUESTS,
        },
    }
    if banned_abort:
        output["metadata"]["banned_abort"] = banned_abort

    os.makedirs(os.path.dirname(OUTPUT_FILE) if os.path.dirname(OUTPUT_FILE) else ".", exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)


def main():
    parser = argparse.ArgumentParser(description=f"Scraper for {SITE_NAME} (SeleniumBase UC Mode)")
    parser.add_argument("--sample", action="store_true", help="Scrape only 5 products")
    parser.add_argument("--limit", type=int, default=None, help="Max products to scrape")
    parser.add_argument("--input", type=str, default=None, help="Path to input URLs JSON file")
    parser.add_argument("--urls", nargs="+", default=None, help="Product URLs as arguments")
    parser.add_argument("--category-url", type=str, default=None, help="Category URL for product discovery")
    parser.add_argument("--no-proxy", action="store_true", help="Skip proxy, connect directly")
    parser.add_argument("--xvfb", action="store_true", help="Use Xvfb virtual display (Docker)")
    args = parser.parse_args()

    if args.input:
        # [job-60 zquiet] The runner's CWD is not the scraper's directory
        # (the tester passes `--input input_urls.json` while CWD=/app), so a
        # relative seed-file value must resolve against the scraper's own
        # directory. os.path.join passes absolute paths through untouched.
        args.input = os.path.join(SCRIPT_DIR, args.input)

    start_time = time.time()

    logger.info("=" * 80)
    logger.info(f"Starting scraper for {SITE_NAME}")
    logger.info(f"Site: {SITE_URL}")
    logger.info(f"Xvfb: {args.xvfb}")
    logger.info("=" * 80)

    product_urls = []

    if args.urls:
        product_urls = [u.strip("\"'") for u in args.urls]
    elif args.input:
        product_urls = load_urls_from_file(args.input)
    elif args.category_url:
        product_urls = []

    if args.sample and product_urls:
        product_urls = product_urls[:5]
    if args.limit:
        product_urls = product_urls[: args.limit]

    results = []
    failed = 0

    extra = {}
    if args.xvfb:
        extra["xvfb"] = True
    no_proxy = getattr(args, "no_proxy", False)

    if not product_urls and args.category_url:
        logger.info(f"No input URLs provided, discovering from category: {args.category_url}")
        with SB(**_make_sb_kwargs(extra, no_proxy=no_proxy)) as sb:
            driver = sb.driver
            try:
                if not warmup_session(driver):
                    logger.error("Warm-up failed, cannot proceed")
                    sys.exit(1)
                product_urls = discover_product_urls(driver, args.category_url)
                save_urls_to_file(INPUT_FILE, product_urls)
            finally:
                pass

        if args.sample and product_urls:
            product_urls = product_urls[:5]
        if args.limit:
            product_urls = product_urls[: args.limit]

    if not product_urls:
        logger.error("No product URLs found — cannot proceed")
        sys.exit(1)

    logger.info(f"Total products to scrape: {len(product_urls)}")
    logger.info("Using PER-PAGE SESSION architecture (new SB() per product page)")

    # [wave-93] Fail-fast ban breaker: a measured wall (403-class status or
    # block markers) N times in a row means the transport is refused \u2014 stop
    # the crawl honestly with the partial artifact instead of bleeding a ~5s
    # ban per URL until the runner's wall clock. N from SCRAPER_BAN_ABORT_N
    # (default 5, 0 = off).
    ban_breaker = BanBreaker()

    # [wave-93 A / R-N4a] tail-wall recheck closure: ONE fresh fetch of the
    # last banned URL through this lane's own per-page session. Returns the
    # breaker VERDICT STRING — attempt_recheck lifts the trip only on the
    # content-bearing "success" (a neutral re-probe — transport died / bare
    # 403 / a 404 — fails the recheck and the crawl aborts), and a
    # challenge-vocabulary title (the h1-fallback wall) is a BAN, never a
    # success ([N2], mirroring the feed arm below).
    def _ban_recheck_content(recheck_url: str) -> str:
        try:
            _p = scrape_product_per_session(recheck_url, SRC_URL, 0, no_proxy=no_proxy)
        except Exception:
            return "neutral"
        if _p.get("title"):
            if title_is_challenge_vocabulary(_p.get("title")):
                return "ban"
            return "success"
        _rem = str(_p.get("remarks") or "")
        if _rem.startswith("Block detected") or classify_ban(
            _p.get("status_code"), _rem
        ):
            return "ban"
        return "neutral"

    for i, url in enumerate(product_urls):
        product = None
        try:
            product = scrape_product_per_session(url, SRC_URL, i + 1, no_proxy=no_proxy)
            if product.get("title"):
                results.append(product)
                # [wave-93 N2] belt-and-braces guard: a title that IS
                # challenge vocabulary (the h1-fallback wall, or an adapted
                # draft that skipped the in-session decision) is a measured
                # ban, never a success-reset.
                if title_is_challenge_vocabulary(product.get("title")):
                    ban_breaker.observe_ban(url=url, status=200)
                else:
                    ban_breaker.observe_success()
                logger.info(
                    f"  [{i + 1}/{len(product_urls)}] "
                    f"{product['title'][:60]} \u2014 {product['price']}"
                )
            else:
                logger.warning(f"  [{i + 1}/{len(product_urls)}] No title: {url}")
                failed += 1
                results.append(product)
                # [wave-93 B/F2] the measured wall arrives as the no-title
                # ban row (status 403 + "Block detected:" remarks); a BARE
                # 403 is the delisted-PDP class — neutral, never a ban.
                _remarks = str(product.get("remarks") or "")
                if _remarks.startswith("Block detected") or classify_ban(
                    product.get("status_code"), _remarks
                ):
                    ban_breaker.observe_ban(url=url, status=product.get("status_code"))
                else:
                    # [wave-93 N4] the page genuinely loaded (open_page
                    # succeeded; no block verdict) — the identity works even
                    # though nothing extracted: benign-neutral RESET.
                    ban_breaker.observe_neutral_reset()

        except UcRelayUnavailable:
            # [wave-93.2 D1] relay loss mid-crawl is a configuration death —
            # re-raise (non-zero exit) instead of a silent partial run.
            raise
        except Exception as e:
            logger.error(f"  [{i + 1}/{len(product_urls)}] Error: {url}: {e}")
            failed += 1
            # [wave-93 N4] session died before any verdict — transport
            # refused: unproven, must NOT reset the counter.
            ban_breaker.observe_neutral_no_reset()

        if ban_breaker.tripped:
            # [wave-93 A] not a blind abort: cooldown, then ONE fresh fetch of
            # the last banned URL. Wall lifted -> breaker reset, crawl
            # continues; still walled -> abort below.
            if attempt_recheck(ban_breaker, _ban_recheck_content, time.sleep):
                logger.info(
                    "ban breaker: recheck OK after cooldown \u2014 continuing"
                )
                continue
            logger.error(
                f"BLOCKED after {ban_breaker.bans} consecutive bans \u2014 "
                "aborting crawl honestly"
            )
            print(
                f"BLOCKED after {ban_breaker.bans} consecutive bans \u2014 "
                "aborting crawl honestly",
                file=sys.stderr,
            )
            write_output(
                results, failed, start_time,
                banned_abort={
                    "consecutive_bans": ban_breaker.bans,
                    "last_url": ban_breaker.last_url or url,
                    "last_status": ban_breaker.last_status,
                    "recheck_attempted": ban_breaker.recheck_attempted,
                    "recheck_ok": ban_breaker.recheck_ok,
                },
            )
            sys.exit(2)

        if (i + 1) % 25 == 0:
            percent = ((i + 1) / len(product_urls)) * 100
            logger.info(f"Progress: [{i + 1}/{len(product_urls)}] ({percent:.1f}%)")

        if i < len(product_urls) - 1:
            time.sleep(DELAY_BETWEEN_REQUESTS)

    write_output(results, failed, start_time)

    logger.info("=" * 80)
    logger.info("EXTRACTION COMPLETE")
    logger.info(f"Total: {len(results)}, Failed: {failed}")
    logger.info(f"Duration: {round(time.time() - start_time, 2)}s")
    logger.info(f"Output: {OUTPUT_FILE}")
    logger.info("=" * 80)


if __name__ == "__main__":
    main()
