"""
Search URL Discovery Script
============================
For each job board this script:
  1. Tests the URL format currently coded in the scraper
  2. Tries the homepage search form with common CSS selectors
  3. Falls back to an interactive Gemini loop using COORDINATE-BASED actions:
       screenshot → Gemini picks pixel (x, y) to click or text to type →
       real mouse/keyboard events → next screenshot → repeat
     Gemini never guesses CSS selectors — it just points at what it can see.
  4. Saves logs/url_discovery.json for Claude Code to patch the scrapers.
"""
import asyncio
import json
import logging
import os
import re
import sys
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

# ── Config ─────────────────────────────────────────────────────────────────────

KEYWORD   = "Python Developer"
LOCATION  = "Germany"
OUT       = Path("logs/url_discovery.json")
API_KEY   = os.getenv("DEEPSEEK_API_KEY", "")
AI_MODEL  = "deepseek-chat"
MAX_STEPS = 18

# Fixed viewport — coordinates from Gemini map 1-to-1 to Playwright mouse events
VP_W, VP_H = 1280, 800

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("logs/url_discovery.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("url_disc")

# ── Current URL patterns ────────────────────────────────────────────────────────

kw  = quote_plus(KEYWORD)
loc = quote_plus(LOCATION)

CURRENT = {
    "StepStone":           f"https://www.stepstone.de/jobs/{kw}/in-{loc}?radius=50&page=1",
    "Monster":             f"https://www.monster.de/jobs/suche/?q={kw}&where={loc}&page=1",
    "Jobware":             f"https://www.jobware.de/Stellenangebote/?term={kw}&location={loc}&p=1",
    "Jobvector":           f"https://www.jobvector.de/jobs.html?q={kw}&location={loc}&page=1",
    "JobMESH":             f"https://www.jobmesh.de/jobs?q={kw}&l={loc}&p=1",
    "Berlin Startup Jobs": f"https://berlinstartupjobs.com/jobs/?s={kw}",
    "Staufenbiel":         f"https://www.staufenbiel.de/jobboerse/?q={kw}&region={loc}&page=1",
    "Euraxess":            f"https://euraxess.ec.europa.eu/jobs/search?query={kw}&country%5B0%5D=DE&page=0",
    "Academic Positions":  f"https://academicpositions.com/find-jobs?q={kw}&country=Germany&page=1",
    "InterNations":        f"https://www.internations.org/jobs/germany?q={kw}",
    "Glassdoor":           f"https://www.glassdoor.de/Job/Germany-Python-Developer-jobs.htm?p=1",
    "Kununu":              f"https://www.kununu.com/de/jobs?query={kw}&location={loc}",
    "Xing":                f"https://www.xing.com/jobs/search?keywords={kw}&location={loc}&page=1",
    "Indeed":              f"https://de.indeed.com/jobs?q={kw}&l={loc}&fromage=7&start=0",
}

SITES = [
    ("StepStone",           "https://www.stepstone.de"),
    ("Monster",             "https://www.monster.de"),
    ("Jobware",             "https://www.jobware.de"),
    ("Jobvector",           "https://www.jobvector.de"),
    ("JobMESH",             "https://www.jobmesh.de"),
    ("Berlin Startup Jobs", "https://berlinstartupjobs.com"),
    ("Staufenbiel",         "https://www.staufenbiel.de"),
    ("Euraxess",            "https://euraxess.ec.europa.eu"),
    ("Academic Positions",  "https://academicpositions.com"),
    ("InterNations",        "https://www.internations.org"),
    ("Glassdoor",           "https://www.glassdoor.de"),
    ("Kununu",              "https://www.kununu.com"),
    ("Xing",                "https://www.xing.com"),
    ("Indeed",              "https://de.indeed.com"),
]

KW_SELECTORS = [
    'input[type="search"]',
    'input[name="q"]', 'input[name="query"]', 'input[name="keyword"]',
    'input[name="keywords"]', 'input[name="was"]', 'input[name="what"]',
    'input[id*="search" i]', 'input[placeholder*="job" i]',
    'input[placeholder*="suche" i]', 'input[placeholder*="search" i]',
    'input[placeholder*="position" i]', 'input[placeholder*="berufsfeld" i]',
    'input[aria-label*="job" i]', 'input[aria-label*="search" i]',
    'input[class*="search" i]',
]
LOC_SELECTORS = [
    'input[name="location"]', 'input[name="where"]', 'input[name="wo"]',
    'input[name="l"]', 'input[placeholder*="location" i]',
    'input[placeholder*="city" i]', 'input[placeholder*="ort" i]',
    'input[placeholder*="region" i]', 'input[aria-label*="location" i]',
    'input[id*="location" i]',
]

# ── Screenshot helper (no rescaling — coords are 1:1 with viewport) ────────────

async def _screenshot(page):
    raw = await page.screenshot(type="png", full_page=False)
    import PIL.Image
    img = PIL.Image.open(BytesIO(raw))
    # Crop/resize to exactly VP_W x VP_H so Gemini coordinates are reliable
    img = img.resize((VP_W, VP_H))
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return PIL.Image.open(buf)


# ── Gemini interactive loop ────────────────────────────────────────────────────

_STEP_PROMPT = """\
You are controlling a real browser to discover the job-search URL for "{site}".

Current page URL : {url}
Screenshot size  : {w} × {h} pixels  (x increases right, y increases down)
Goal             : reach a page showing job listings for
                     keyword  = "{keyword}"
                     location = "{location}"

Look at the screenshot and decide the SINGLE best next action.
Return ONLY a JSON object — no markdown fences, no explanation.

Available action types:

Click at pixel coordinates (use for buttons, links, input fields):
  {{"action": "click", "x": <int>, "y": <int>}}

Click a field then replace its content with text (for search / location boxes):
  {{"action": "fill", "x": <int>, "y": <int>, "value": "<text to type>"}}

Type text into whatever is currently focused (use after a bare click on an input):
  {{"action": "type", "value": "<text>"}}

Press a keyboard key (e.g. after filling the last field):
  {{"action": "press", "key": "Enter"}}

Navigate the browser directly to a URL:
  {{"action": "navigate", "url": "<full URL>"}}

Scroll the page vertically:
  {{"action": "scroll", "y": <pixels — positive = down>}}

You can see job search RESULTS on screen — record this as the working URL:
  {{"action": "done"}}

The site requires creating / logging into an account before any search:
  {{"action": "requires_account", "notes": "<brief reason>"}}

Rules:
- Dismiss any cookie / GDPR / consent banner before anything else — just click
  the reject/accept button at its visual coordinates.
- Fill the keyword field first, then the location field if one is visible.
- After both fields are filled, press Enter or click the search / submit button.
- If a dropdown autocomplete appears after typing, press Escape to close it first,
  then press Enter to submit — or click the search button instead.
- Say "done" as soon as job listing cards are visible on screen.
- Only say "requires_account" if searching is truly impossible without signing up.
- Coordinates must be within 0–{w} (x) and 0–{h} (y).
"""


async def _gemini_step(page, site):
    try:
        import base64
        import openai

        img = await _screenshot(page)
        buf = BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()

        prompt = _STEP_PROMPT.format(
            site=site, url=page.url,
            w=VP_W, h=VP_H,
            keyword=KEYWORD, location=LOCATION,
        )
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        ]
        client = openai.OpenAI(api_key=API_KEY, base_url="https://api.deepseek.com")
        loop   = asyncio.get_running_loop()
        try:
            resp = await loop.run_in_executor(
                None,
                lambda: client.chat.completions.create(
                    model=AI_MODEL,
                    messages=[{"role": "user", "content": content}],
                ),
            )
        except openai.BadRequestError:
            resp = await loop.run_in_executor(
                None,
                lambda: client.chat.completions.create(
                    model=AI_MODEL,
                    messages=[{"role": "user", "content": prompt}],
                ),
            )
        text = resp.choices[0].message.content.strip()
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$",           "", text)
        return json.loads(text)
    except Exception as exc:
        log.warning("[%s] AI step error: %s", site, exc)
        return None


async def _exec_action(page, act: dict, site: str) -> bool:
    kind = act.get("action", "")
    try:
        if kind == "click":
            x, y = int(act["x"]), int(act["y"])
            await page.mouse.move(x, y)
            await asyncio.sleep(0.15)
            await page.mouse.click(x, y)
            await asyncio.sleep(1.8)
            return True

        elif kind == "fill":
            x, y  = int(act["x"]), int(act["y"])
            value = act.get("value", "")
            # Click the field
            await page.mouse.move(x, y)
            await asyncio.sleep(0.15)
            await page.mouse.click(x, y)
            await asyncio.sleep(0.4)
            # Select all existing text then type the new value
            await page.keyboard.press("Control+a")
            await asyncio.sleep(0.1)
            await page.keyboard.type(value, delay=45)
            await asyncio.sleep(0.6)
            return True

        elif kind == "type":
            value = act.get("value", "")
            await page.keyboard.type(value, delay=45)
            await asyncio.sleep(0.6)
            return True

        elif kind == "press":
            key = act.get("key", "Enter")
            await page.keyboard.press(key)
            await asyncio.sleep(2.5)
            return True

        elif kind == "navigate":
            url = act.get("url", "").replace("KEYWORD",  quote_plus(KEYWORD)) \
                                    .replace("LOCATION", quote_plus(LOCATION))
            await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
            await asyncio.sleep(2)
            return True

        elif kind == "scroll":
            dy = int(act.get("y", 400))
            await page.evaluate(f"window.scrollBy(0, {dy})")
            await asyncio.sleep(1)
            return True

    except Exception as exc:
        log.warning("[%s] action '%s' raised: %s", site, kind, exc)
    return False


async def gemini_interact(page, name, homepage) -> tuple:
    """
    Step-by-step Gemini loop.
    Returns (final_url | None, requires_account: bool, notes: str).
    """
    if not API_KEY:
        return None, False, "DEEPSEEK_API_KEY not set"

    url_at_start = page.url
    log.info("[%s] Gemini loop starting (max %d steps)", name, MAX_STEPS)

    for step in range(1, MAX_STEPS + 1):
        act = await _gemini_step(page, name)
        if act is None:
            log.warning("[%s] Step %d: no Gemini response", name, step)
            break

        log.info("[%s] Step %d → %s", name, step, json.dumps(act, ensure_ascii=False))

        if act["action"] == "done":
            return page.url, False, ""

        if act["action"] == "requires_account":
            return None, True, act.get("notes", "account required")

        await _exec_action(page, act, name)

    final = page.url
    if final not in (url_at_start, homepage, homepage + "/", "about:blank"):
        log.info("[%s] Loop ended — URL changed to: %s", name, final)
        return final, False, f"max steps ({MAX_STEPS}) reached"

    return None, False, f"could not complete search within {MAX_STEPS} steps"


# ── Fast-path helpers ──────────────────────────────────────────────────────────

async def _dismiss_cookies(page):
    for sel in [
        'button:has-text("Reject All")', 'button:has-text("Reject all")',
        'button:has-text("Alle ablehnen")', 'button:has-text("Accept All")',
        'button:has-text("Accept all")', 'button:has-text("Alle akzeptieren")',
        'button:has-text("Zustimmen")', 'button:has-text("Accept Cookies")',
        '#onetrust-accept-btn-handler', '[aria-label="Accept cookies"]',
        'button:has-text("Got it")', 'button:has-text("I agree")',
    ]:
        try:
            btn = await page.query_selector(sel)
            if btn and await btn.is_visible():
                await btn.click()
                await asyncio.sleep(1)
                return True
        except Exception:
            pass
    return False


async def _fill_visible(page, selectors, value):
    for sel in selectors:
        try:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                await el.click()
                await asyncio.sleep(0.2)
                await el.triple_click()
                await el.type(value, delay=40)
                return sel
        except Exception:
            continue
    return None


# ── Per-site orchestrator ──────────────────────────────────────────────────────

async def discover(context, name, homepage):
    result = {
        "site":             name,
        "homepage":         homepage,
        "current_url":      CURRENT.get(name, ""),
        "current_ok":       False,
        "current_status":   0,
        "discovered_url":   None,
        "requires_account": False,
        "gemini_used":      False,
        "status":           "unknown",
        "notes":            "",
        "ts":               datetime.now().isoformat(),
    }

    page = await context.new_page()
    try:
        # ── 1. Test current scraper URL ───────────────────────────────────────
        current = CURRENT.get(name, "")
        if current:
            log.info("[%s] Testing current URL …", name)
            try:
                resp   = await page.goto(current, wait_until="domcontentloaded", timeout=20_000)
                await asyncio.sleep(2)
                status = resp.status if resp else 0
                body   = (await page.inner_text("body"))[:500].replace("\n", " ")
            except Exception as exc:
                status, body = 0, str(exc)

            result["current_status"] = status
            broken = (
                status in (404, 410)
                or "not found" in body.lower()
                or "404" in body[:80]
                or page.url in (homepage, homepage + "/")
            )
            if status == 200 and not broken:
                result["current_ok"]     = True
                result["discovered_url"] = page.url
                result["status"]         = "current_ok"
                log.info("[%s] Current URL works ✓", name)
                return result
            log.warning("[%s] Current URL broken (status=%d)", name, status)

        # ── 2. CSS selector fast path ─────────────────────────────────────────
        log.info("[%s] Trying selector fast path …", name)
        await page.goto(homepage, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(2)
        await _dismiss_cookies(page)
        await asyncio.sleep(1)

        url_before = page.url
        kw_sel = await _fill_visible(page, KW_SELECTORS, KEYWORD)
        if kw_sel:
            await _fill_visible(page, LOC_SELECTORS, LOCATION)
            el = await page.query_selector(kw_sel)
            if el:
                await el.press("Enter")
                await asyncio.sleep(3)
            if page.url == url_before:
                for sub in ['button[type="submit"]', 'button:has-text("Suchen")',
                            'button:has-text("Search")', '[class*="searchButton" i]']:
                    try:
                        btn = await page.query_selector(sub)
                        if btn and await btn.is_visible():
                            await btn.click()
                            await asyncio.sleep(3)
                            break
                    except Exception:
                        continue

        if page.url not in (url_before, homepage, homepage + "/"):
            result["discovered_url"] = page.url
            result["status"]         = "discovered"
            log.info("[%s] Selector fast path worked: %s", name, page.url)
            return result

        # ── 3. Gemini interactive loop with real mouse/keyboard ───────────────
        log.info("[%s] Falling back to Gemini coordinate loop …", name)
        await page.goto(homepage, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(2)

        found_url, req_acct, notes = await gemini_interact(page, name, homepage)
        result["gemini_used"]      = True
        result["requires_account"] = req_acct
        result["notes"]            = notes

        if req_acct:
            result["status"] = "requires_account"
        elif found_url:
            result["discovered_url"] = found_url
            result["status"]         = "gemini_ok"
        else:
            result["status"] = "gemini_failed"

    except Exception as exc:
        result["status"] = "error"
        result["notes"]  = str(exc)
        log.exception("[%s] Unexpected error: %s", name, exc)
    finally:
        try:
            await page.close()
        except Exception:
            pass

    return result


# ── Main ───────────────────────────────────────────────────────────────────────

async def main():
    Path("logs").mkdir(exist_ok=True)
    results = []

    if not API_KEY:
        log.warning("DEEPSEEK_API_KEY not set — AI fallback will be skipped")

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,
            slow_mo=60,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": VP_W, "height": VP_H},
        )
        await context.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
        )

        for name, homepage in SITES:
            log.info("\n" + "─" * 60)
            log.info("▶  %s", name)
            result = await discover(context, name, homepage)
            results.append(result)
            await asyncio.sleep(2)

        await context.close()
        await browser.close()

    OUT.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("\nReport saved → %s", OUT)

    ICONS = {
        "current_ok":       "✓",
        "discovered":       "✓",
        "gemini_ok":        "✓",
        "requires_account": "🔒",
        "gemini_failed":    "✗",
        "error":            "✗",
    }
    print("\n" + "═" * 70)
    print("SUMMARY")
    print("═" * 70)
    for r in results:
        icon = ICONS.get(r["status"], "?")
        tag  = "  (Gemini)" if r.get("gemini_used") else ""
        print(f"\n{icon}  {r['site']}  [{r['status']}]{tag}")
        if not r["current_ok"]:
            print(f"   OLD: {r['current_url']}")
            print(f"   NEW: {r['discovered_url']}")
        if r["notes"]:
            print(f"   NOTE: {r['notes']}")

    print("\nDone — tell Claude Code to read logs/url_discovery.json and patch the scrapers.")


if __name__ == "__main__":
    asyncio.run(main())
