from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

if sys.version_info < (3, 11):
    sys.exit("Python 3.11+ is required (browser-use 1.0).")

from dotenv import load_dotenv

os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("magento_agent")

# --- Settings shared with the custom tool ---

CDP_URL = ""
CURRENT_URL = ""
PLAYWRIGHT = None

DEFAULT_MODELS = {"deepseek": "deepseek-flash"}
LLM_KEYS = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}

# --- Input ---

def normalize_url(url: str) -> str:
    url = url.strip()
    return url if "://" in url else "https://" + url

def read_urls(path: str | Path) -> list[str]:
    urls = []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(normalize_url(line))
    return urls

def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host

def same_site(page_url: str, site_url: str) -> bool:
    """shop.de matches shop.de, www.shop.de and any subdomain of shop.de (both ways)."""
    a, b = host_of(page_url), host_of(site_url)
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))

def domain_slug(url: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "_", host_of(url)) or "site"

# --- Browser launch ---

STEALTH_JS = """
(() => {
  Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => undefined });
  Object.defineProperty(Navigator.prototype, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] });
  Object.defineProperty(Navigator.prototype, 'plugins', {
    get: () => [{ name: 'PDF Viewer' }, { name: 'Chrome PDF Viewer' }, { name: 'Chromium PDF Viewer' }],
  });
  if (!window.chrome) { window.chrome = { runtime: {} }; }
  const query = window.navigator.permissions && window.navigator.permissions.query;
  if (query) {
    window.navigator.permissions.query = (p) =>
      p && p.name === 'notifications' ? Promise.resolve({ state: Notification.permission }) : query(p);
  }
})();
"""

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def parse_proxy(proxy: str) -> dict:
    """scheme://[user:pass@]host[:port] -> Playwright proxy settings."""
    parts = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    server = "{}://{}".format(parts.scheme, parts.hostname) + (":{}".format(parts.port) if parts.port else "")
    settings = {"server": server}
    if parts.username:
        settings["username"] = urllib.parse.unquote(parts.username)
        settings["password"] = urllib.parse.unquote(parts.password or "")
    return settings

def load_cookies(path: str) -> list[dict]:
    """A list of Playwright cookies, or a storage-state file {"cookies": [...]}."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data["cookies"] if isinstance(data, dict) else data

def wait_for_cdp(port: int, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen("http://127.0.0.1:{}/json/version".format(port), timeout=2) as r:
                return json.loads(r.read().decode("utf-8"))
        except OSError:
            if time.monotonic() > deadline:
                raise RuntimeError("Chromium did not open its CDP port {} within {} s".format(port, timeout))
            time.sleep(0.3)

async def launch_browser(pw, args) -> tuple:
    """Our own Chromium with one persistent context (cookies and localStorage shared with Browser-Use's tabs)."""
    port = args.cdp_port or free_port()
    options = {
        "headless": args.headless,
        "viewport": {"width": 1366, "height": 900},
        "locale": "de-DE",
        "args": [
            "--remote-debugging-port={}".format(port),
            "--remote-allow-origins=*",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ],
        "ignore_default_args": ["--enable-automation"],
    }
    if args.channel:
        options["channel"] = args.channel
    if args.executable_path:
        options["executable_path"] = args.executable_path
    if args.proxy:
        options["proxy"] = parse_proxy(args.proxy)
    if args.user_agent:
        options["user_agent"] = args.user_agent

    profile_dir = args.profile_dir or tempfile.mkdtemp(prefix="magento-agent-")
    context = await pw.chromium.launch_persistent_context(profile_dir, **options)
    if not args.no_stealth:
        await context.add_init_script(Path(args.stealth_js).read_text(encoding="utf-8") if args.stealth_js else STEALTH_JS)
    if args.cookies:
        await context.add_cookies(load_cookies(args.cookies))
    version = await asyncio.to_thread(wait_for_cdp, port)
    log.info("Browser %s, CDP on port %s, profile %s", version.get("Browser"), port, profile_dir)
    return context, port, profile_dir, args.profile_dir is None

# --- Reading the shared browser over CDP ---

@asynccontextmanager
async def site_pages(url: str | None = None):
    """Pages of the shared browser that belong to the current site, via our own CDP connection.
    close() on a connect_over_cdp browser only disconnects; it never closes the shared browser."""
    browser = await PLAYWRIGHT.chromium.connect_over_cdp(CDP_URL)
    try:
        pages = [p for c in browser.contexts for p in c.pages]
        yield [p for p in pages if same_site(p.url, url or CURRENT_URL)]
    finally:
        await browser.close()

CART_JS = """
() => {
  const raw = localStorage.getItem('mage-cache-storage');
  if (raw == null) return { found: false };
  let data = null;
  try { data = JSON.parse(raw); } catch (e) { return { found: true, cart: null, parse_error: String(e) }; }
  return { found: true, cart: (data && data.cart) ? data.cart : null };
}
"""

def normalize_cart(raw: dict, page_url: str) -> dict:
    cart = raw.get("cart") or {}
    items = cart.get("items") or []
    summary = cart.get("summary_count") or 0
    try:
        summary = int(float(summary))
    except (TypeError, ValueError):
        summary = 0
    return {
        "in_cart": summary > 0 or len(items) > 0,
        "summary_count": summary,
        "items_count": len(items),
        "items": [str(i.get("product_name") or i.get("product_sku") or "?")[:80] for i in items][:5],
        "subtotal": cart.get("subtotalAmount") or cart.get("subtotal_excl_tax") or None,
        "mage_cache_storage": raw.get("found", False),
        "page_url": page_url,
    }

async def read_cart(url: str | None = None) -> dict:
    """The Magento cart of the current site: the best result over all its pages."""
    best = None
    checked = 0
    try:
        async with site_pages(url) as pages:
            for page in pages:
                try:
                    raw = await page.evaluate(CART_JS)
                except Exception:  # a page that is navigating or closed
                    continue
                checked += 1
                cart = normalize_cart(raw, page.url)
                key = (cart["in_cart"], cart["mage_cache_storage"], cart["summary_count"])
                if best is None or key > (best["in_cart"], best["mage_cache_storage"], best["summary_count"]):
                    best = cart
    except Exception as e:
        return {"in_cart": False, "error": "cannot read the browser over CDP: {}".format(e)}
    if best is None:
        return {"in_cart": False, "mage_cache_storage": False, "pages_checked": checked,
                "note": "no open page of {}".format(host_of(url or CURRENT_URL))}
    best["pages_checked"] = checked
    if not best["mage_cache_storage"]:
        best["note"] = ("no 'mage-cache-storage' in localStorage: not a Magento shop (or no Magento page loaded yet); "
                        "the Magento cart check does not apply")
    return best

# --- Custom tool ---

def build_tools():
    from browser_use import Tools

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the current shop's localStorage "
        "and reports whether an item is in the cart. Call it as a tool after clicking 'Add to Cart' to confirm the item "
        "landed in the cart. Returns JSON with 'in_cart', 'summary_count', 'items_count', 'subtotal' and "
        "'mage_cache_storage' (false on shops that are not Magento)."
    )
    async def verify_magento_cart() -> str:
        cart = await read_cart()
        log.info("  verify_magento_cart -> in_cart=%s summary_count=%s", cart.get("in_cart"), cart.get("summary_count"))
        return json.dumps(cart, ensure_ascii=False)

    return tools

# --- Preflight: Cloudflare and platform markers ---

MARKERS_JS = """
() => {
  const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 3000000) : '';
  let keys = [];
  try { keys = Object.keys(localStorage); } catch (e) {}
  const has = (s) => html.includes(s);
  const sel = (s) => !!document.querySelector(s);
  const platforms = {
    magento: [
      keys.includes('mage-cache-storage') && 'localStorage mage-cache-storage',
      has('Magento_') && 'Magento_ modules',
      has('mage/cookies') && 'mage/cookies',
      sel('[data-mage-init], script[type="text/x-magento-init"]') && 'x-magento-init',
    ],
    shopify: [
      !!window.Shopify && 'window.Shopify',
      has('cdn.shopify.com') && 'cdn.shopify.com',
      keys.some((k) => k.startsWith('shopify')) && 'shopify localStorage',
    ],
    shopware: [
      !!window.shopware && 'window.shopware',
      has('/bundles/storefront/') && '/bundles/storefront/',
      has('data-shopware') && 'data-shopware',
    ],
    woocommerce: [
      has('/wp-content/plugins/woocommerce') && 'woocommerce plugin',
      !!(document.body && document.body.className.includes('woocommerce')) && 'woocommerce body class',
    ],
    jtl: [has('jtl-') && 'jtl- artifacts', has('JTL-Shop') && 'JTL-Shop'],
    wordpress: [has('/wp-content/') && '/wp-content/'],
  };
  for (const k in platforms) platforms[k] = platforms[k].filter(Boolean);
  const challenge = ['#challenge-form', '#challenge-running', '#challenge-stage', '#cf-challenge-running',
                     'iframe[src*="challenges.cloudflare.com"]'].filter(sel);
  return { title: document.title, platforms, challenge };
}
"""
CF_TITLE = re.compile(r"just a moment|attention required|nur einen moment|einen moment bitte", re.I)
PLATFORM_ORDER = ("magento", "shopify", "shopware", "woocommerce", "jtl", "wordpress")

def cloudflare_markers(status, server, info, cookies) -> tuple[bool, list[str]]:
    """(blocked, markers). Blocked = the page still shows an interstitial / challenge (or, when the page could not
    be read, the first response was a Cloudflare 403/503). A 403 that a JS challenge cleared, and the __cf_bm /
    cf_clearance cookies (set on many normal Cloudflare sites), are only recorded."""
    markers = []
    if CF_TITLE.search(info.get("title") or ""):
        markers.append("title '{}'".format(info["title"]))
    markers += ["element {}".format(s) for s in info.get("challenge") or []]
    blocked = bool(markers)
    if status in (403, 503) and "cloudflare" in (server or "").lower():
        markers.insert(0, "HTTP {} from Cloudflare".format(status))
        blocked = blocked or not info
    markers += ["cookie {}".format(c) for c in cookies if c in ("__cf_bm", "cf_clearance")]
    return blocked, markers

def decide_platform(platforms: dict) -> str:
    for name in PLATFORM_ORDER:
        if platforms.get(name):
            return "woocommerce" if name == "wordpress" and platforms.get("woocommerce") else name
    return "unknown"

async def preflight(context, url: str) -> dict:
    """Open the URL in a tab of the shared context and record what is observed. A JS challenge that clears
    on its own within ~15 s is waited out; one that does not is reported, never fought."""
    page = await context.new_page()
    result = {"final_url": url, "status": None, "error": None}
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as e:
        result["error"] = "{}: {}".format(type(e).__name__, str(e).splitlines()[0])
        return result
    status = response.status if response else None
    server = (response.headers.get("server") if response else "") or ""
    info, blocked, markers = {}, False, []
    for attempt in range(6):
        await page.wait_for_timeout(2500)
        try:
            info = await page.evaluate(MARKERS_JS)
        except Exception:  # navigating (e.g. a challenge redirect)
            continue
        cookies = [c["name"] for c in await context.cookies(page.url)]
        blocked, markers = cloudflare_markers(status, server, info, cookies)
        if not blocked or attempt >= 5:
            break
    result.update(
        final_url=page.url,
        status=status,
        title=info.get("title"),
        cloudflare=blocked,
        cloudflare_markers=markers,
        platform=decide_platform(info.get("platforms") or {}),
        platform_markers={k: v for k, v in (info.get("platforms") or {}).items() if v},
    )
    return result

# --- Agent ---

TASK = """\
You are testing the online shop at {url}. It is already open in a browser tab (switch to it or open it with
goto_url if your current tab shows something else). Work through these steps in order. Look, don't assume.

1. Detect & inspect. First determine the shop platform (Magento vs Shopify / WooCommerce / Shopware / JTL / other)
   and whether Cloudflare is protecting the site (page title "Just a moment..." or "Attention Required", a
   CAPTCHA / challenge, an HTTP 403 page). Then determine what kind of page you landed on (homepage, category
   grid, product page, search, CMS, cart or error page). If Cloudflare blocks you, report "blocked by Cloudflare"
   and finish immediately - do not retry.
2. Overlays. Dismiss cookie banners and consent managers (Usercentrics, CookieFirst, eRecht24, ...), newsletter
   popups, age / region gates and chat widgets. Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren";
   any dismissal works. Overlays physically cover buttons: check again after every navigation. A hard CAPTCHA or
   a login wall is a blocker: report it and finish.
3. Add to cart. From a product page click "Add to Cart" / "In den Warenkorb". From a listing or the homepage open
   a product first (pick an ordinary, in-stock product). Select required options (size, color, ...) before adding.
4. Verify. Call verify_magento_cart AS A TOOL / FUNCTION CALL (it is one of your tools, like python and finish),
   NOT as Python code inside the python tool - it does not exist there. Continue only after it returns
   "in_cart": true; if it is false on a Magento shop, the add did not work: fix it and add again.
   If the platform is not Magento, verify_magento_cart legitimately returns in_cart false (there is no
   mage-cache-storage): report the platform and finish instead of claiming a Magento cart.
5. Checkout. Open the cart (or mini-cart) and click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse".
   Reach the step with the delivery / shipping address form (e-mail, name, street, ZIP, city, country, phone).
   If the shop asks to log in, choose guest checkout ("als Gast bestellen") when offered. DO NOT fill in the form,
   do not log in, do not register, do not order or pay. Scroll the form into view, leave the browser on that page
   and finish.

Be economical: combine observation and action in one python cell, and finish as soon as the goal is reached or
clearly impossible. In the final report, fill every field truthfully from what you observed.
"""

def report_model():
    from pydantic import BaseModel, Field

    class AgentReport(BaseModel):
        platform: str = Field(description="magento, shopify, woocommerce, shopware, jtl, other or unknown")
        cloudflare_blocked: bool
        landing_page_type: str = Field(description="homepage, category, product, search, cms, cart, error, ...")
        product: str | None = Field(None, description="name of the product added to the cart")
        added_to_cart: bool
        cart_verified: bool = Field(description="verify_magento_cart returned in_cart: true")
        checkout_form_reached: bool = Field(description="the delivery / shipping address form is shown")
        checkout_url: str | None = None
        blocker: str | None = Field(None, description="what stopped you, if anything")
        notes: str = ""

    return AgentReport

def resolve_llm(args) -> str:
    """A Pydantic AI model string such as 'deepseek:deepseek-flash' (DeepSeek's provider handles its thinking mode
    and forced tool choice, unlike a generic OpenAI client pointed at its base URL)."""
    provider = args.llm
    if provider == "auto":
        provider = next((p for p, key in LLM_KEYS.items() if os.environ.get(key)), None)
        if provider is None:
            sys.exit("No LLM key found: set DEEPSEEK_API_KEY (environment or .env) or pass --llm/--api-key.")
    if args.api_key:
        os.environ[LLM_KEYS[provider]] = args.api_key
    if not os.environ.get(LLM_KEYS[provider]):
        sys.exit("{} is not set (environment or .env).".format(LLM_KEYS[provider]))
    model = args.model or DEFAULT_MODELS.get(provider)
    if not model:
        sys.exit("--model is required for --llm {}".format(provider))
    return model if ":" in model else "{}:{}".format(provider, model)

# --- Screenshot ---

CHECKOUT_URL = re.compile(r"checkout|onepage|kasse|cassa", re.I)

async def screenshot_checkout(index: int, url: str, directory: Path) -> tuple[str | None, str | None]:
    """Screenshot the page of the current site whose URL looks like a checkout (taken by the script)."""
    async with site_pages(url) as pages:
        candidates = [p for p in pages if CHECKOUT_URL.search(urlsplit(p.url).path + "?" + urlsplit(p.url).query)]
        if not candidates:
            return None, None
        page = candidates[-1]
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "{:02d}_{}.png".format(index, domain_slug(url))
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        await page.screenshot(path=str(path), full_page=True, timeout=30000)
        return str(path.relative_to(BASE_DIR) if path.is_relative_to(BASE_DIR) else path), page.url

# --- One URL ---

def decide_status(record: dict) -> str:
    if record.get("cloudflare"):
        return "blocked_cloudflare"
    if record.get("error") and not record.get("agent_status"):
        return "error"
    cart = record.get("cart") or {}
    if cart.get("in_cart"):
        return "checkout_captured" if record.get("screenshot") else "in_cart_no_checkout"
    if record.get("platform") not in ("magento", "unknown") and not cart.get("mage_cache_storage"):
        return "not_magento"
    return "not_added"

async def process_url(index: int, url: str, context, browser, tools, llm: str, args) -> dict:
    global CURRENT_URL
    from browser_use import Agent

    CURRENT_URL = url
    record = {"url": url, "platform": None, "cloudflare": False, "status": None, "agent_success": None,
              "error": None, "final_result": None, "cart": None, "screenshot": None}
    started = time.monotonic()

    pre = await preflight(context, url)
    CURRENT_URL = pre["final_url"] or url
    record.update(final_url=pre["final_url"], http_status=pre.get("status"), cloudflare=pre.get("cloudflare", False),
                  cloudflare_markers=pre.get("cloudflare_markers", []), platform=pre.get("platform"),
                  platform_markers=pre.get("platform_markers", {}))
    log.info("  preflight: HTTP %s, platform %s, cloudflare %s %s", pre.get("status"), pre.get("platform"),
             pre.get("cloudflare"), pre.get("cloudflare_markers") or "")
    if pre["error"]:
        record.update(error=pre["error"], status="unreachable")
        return record
    if record["cloudflare"]:
        record["final_result"] = "blocked by Cloudflare: " + ", ".join(record["cloudflare_markers"])
        record["status"] = decide_status(record)
        return record
    if args.preflight_only:
        record["status"] = "preflight_only"
        return record

    agent = Agent(
        TASK.format(url=CURRENT_URL),
        llm=llm,
        browser=browser,
        tools=tools,
        output_model_schema=report_model(),
        judge=False,
    )
    try:
        result = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
        output = result.output
        report = output.model_dump() if hasattr(output, "model_dump") else None
        record.update(
            agent_status=result.status,
            agent_success=bool(report and report.get("cart_verified") and report.get("checkout_form_reached"))
            if report else result.success,
            final_result=result.final_result() if report is None else (report.get("notes") or None),
            agent_report=report,
            error=result.error,
            steps=result.steps,
            usage=dict(result.usage),
            cost_usd=result.cost_usd,
        )
        if report and report.get("platform") and record["platform"] == "unknown":
            record["platform"] = report["platform"].lower()
        if report and report.get("cloudflare_blocked"):
            record["cloudflare"] = True
            record["cloudflare_markers"].append("reported by the agent")
    except Exception as e:
        log.exception("  agent failed")
        record["error"] = "{}: {}".format(type(e).__name__, e)

    # Ground truth: never trust the agent's own verdict.
    record["cart"] = await read_cart(CURRENT_URL)
    if record["cart"].get("mage_cache_storage") and record["platform"] != "magento":
        record["platform"] = "magento"
    try:
        record["screenshot"], record["checkout_url"] = await screenshot_checkout(index, CURRENT_URL, Path(args.screenshot_dir))
    except Exception as e:
        log.warning("  screenshot failed: %s", e)
    record["status"] = decide_status(record)
    record["duration_s"] = round(time.monotonic() - started, 1)
    return record

# --- CLI ---

def env(name, default=None):
    return os.environ.get("MAGENTO_" + name, default)

def parse_args(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=str(BASE_DIR / ".env"))
    pre_args, _ = pre.parse_known_args(argv)
    load_dotenv(pre_args.env_file)

    p = argparse.ArgumentParser(description="AI browser agent: add a product to a Magento cart and capture the checkout form.",
                                parents=[pre])
    p.add_argument("--urls", default=env("URLS", "urls.txt"), help="text file, one URL or bare domain per line")
    p.add_argument("--llm", choices=["auto", "deepseek", "openai", "anthropic", "google"], default=env("LLM", "auto"))
    p.add_argument("--model", default=env("MODEL"), help="default deepseek-flash for DeepSeek")
    p.add_argument("--api-key", default=None, help="LLM API key (default: <PROVIDER>_API_KEY from env / .env)")
    p.add_argument("--cdp-port", type=int, default=int(env("CDP_PORT", 0)), help="default: a free port")
    p.add_argument("--profile-dir", default=env("PROFILE_DIR"), help="persistent profile (default: a temp dir, removed)")
    p.add_argument("--channel", default=env("CHANNEL"), help="chrome | msedge: use the installed browser")
    p.add_argument("--executable-path", default=env("EXECUTABLE_PATH"))
    p.add_argument("--headless", action="store_true", default=env("HEADLESS", "") in ("1", "true"))
    p.add_argument("--proxy", default=env("PROXY"), help="scheme://[user:pass@]host[:port]")
    p.add_argument("--user-agent", default=env("USER_AGENT"))
    p.add_argument("--cookies", default=env("COOKIES"), help="JSON file with cookies to add")
    p.add_argument("--stealth-js", default=env("STEALTH_JS"), help="init script instead of the built-in stealth")
    p.add_argument("--no-stealth", action="store_true")
    p.add_argument("--max-steps", type=int, default=int(env("MAX_STEPS", 40)))
    p.add_argument("--timeout", type=float, default=float(env("TIMEOUT", 600)), help="seconds per URL for the agent")
    p.add_argument("--stop-on-success", action="store_true", default=env("STOP_ON_SUCCESS", "") in ("1", "true"))
    p.add_argument("--screenshot-dir", default=env("SCREENSHOT_DIR", str(BASE_DIR / "checkout_screenshots")))
    p.add_argument("--output", default=env("OUTPUT", str(BASE_DIR / "results.json")))
    p.add_argument("--preflight-only", action="store_true",
                   help="only record Cloudflare / platform markers; no agent, no LLM tokens")
    return p.parse_args(argv)

def write_results(path: str, results: list[dict]) -> None:
    Path(path).write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

async def main_async(args) -> int:
    global CDP_URL, PLAYWRIGHT
    from browser_use import Browser
    from playwright.async_api import async_playwright

    urls = read_urls(args.urls)
    if not urls:
        log.error("No URLs in %s", args.urls)
        return 2
    llm = resolve_llm(args)
    log.info("%s URL(s), model %s", len(urls), llm)

    results: list[dict] = []
    pw = await async_playwright().start()
    PLAYWRIGHT = pw
    context = profile_dir = browser = None
    remove_profile = False
    try:
        context, port, profile_dir, remove_profile = await launch_browser(pw, args)
        CDP_URL = "http://127.0.0.1:{}".format(port)
        browser = Browser(cdp_url=CDP_URL, keep_alive=True)
        tools = build_tools()
        for index, url in enumerate(urls, 1):
            log.info("[%s/%s] %s", index, len(urls), url)
            record = await process_url(index, url, context, browser, tools, llm, args)
            results.append(record)
            write_results(args.output, results)
            cart = record.get("cart") or {}
            log.info("  -> %s | platform %s | in_cart %s | screenshot %s%s", record["status"], record["platform"],
                     cart.get("in_cart"), record.get("screenshot"),
                     " | error: " + record["error"] if record.get("error") else "")
            if args.stop_on_success and cart.get("in_cart"):
                log.info("--stop-on-success: stopping after the first verified cart")
                break
    finally:
        if browser is not None:
            try:
                await browser.stop()
            except Exception as e:
                log.warning("browser.stop(): %s", e)
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        await pw.stop()
        if remove_profile and profile_dir:
            shutil.rmtree(profile_dir, ignore_errors=True)

    log.info("Results: %s", args.output)
    for r in results:
        log.info("  %-40s %-22s %s", r["url"], r["status"], r.get("screenshot") or "")
    return 0

def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return asyncio.run(main_async(args))

if __name__ == "__main__":
    sys.exit(main())