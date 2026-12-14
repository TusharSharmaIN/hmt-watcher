#!/usr/bin/env python3
"""
HMT discovery helper.

Opens https://www.hmtwatches.in/watches in a headless Chromium, records the
background (XHR/fetch) requests the page makes, finds where prices and product
links live, and writes everything to hmt_discovery_report.txt (plus a
screenshot, hmt_page.png) inside the debug/ folder. Paste the report back to Claude, who will use it to
write the final stock checker.

Run it from the project folder with:  make discover

Only needed again if the checker stops finding products (the site changed).
"""

import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

URL = "https://www.hmtwatches.in/watches"
SITE = "hmtwatches.in"
# Output goes to debug/ and is overwritten on every run, so old files never pile up.
DEBUG_DIR = Path(__file__).resolve().parent / "debug"
REPORT = DEBUG_DIR / "hmt_discovery_report.txt"
SCREENSHOT = DEBUG_DIR / "hmt_page.png"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
BODY_PREVIEW = 2000      # characters of each response body to keep
SCROLL_ROUNDS = 10       # scrolls to trigger lazy loading
KEEP_HEADERS = {"content-type", "accept", "x-requested-with", "x-csrf-token", "x-xsrf-token"}

# Finds price text inside the rendered page and describes its parent elements,
# skipping the price-range filter labels such as "₹0 - ₹1000".
PRICE_JS = r"""
() => {
  const out = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode() && out.length < 5) {
    const t = walker.currentNode.textContent.trim();
    if (!/₹\s?[\d,]+/.test(t) || /₹.*-.*₹/.test(t)) continue;
    const chain = [];
    let el = walker.currentNode.parentElement;
    for (let i = 0; el && i < 7; i++, el = el.parentElement) {
      const cls = typeof el.className === "string" && el.className.trim()
        ? "." + el.className.trim().split(/\s+/).join(".") : "";
      chain.push(el.tagName.toLowerCase() + (el.id ? "#" + el.id : "") + cls);
    }
    out.push({ text: t.slice(0, 80), chain });
  }
  return out;
}
"""

LINKS_JS = """
els => els.map(e => ({
  href: e.href,
  text: (e.innerText || "").trim().slice(0, 60),
  img: !!e.querySelector("img")
}))
"""


def group_key(href):
    """Group links by first path segment plus query keys, e.g. /product?id."""
    u = urlparse(href)
    first = "/" + u.path.strip("/").split("/")[0]
    keys = sorted(k.split("=")[0] for k in u.query.split("&") if k)
    return first + ("?" + "&".join(keys) if keys else "")


def main():
    DEBUG_DIR.mkdir(exist_ok=True)
    responses = []
    lines = []
    w = lines.append

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900})

        # 1. Raw HTML, as a plain HTTP client would see it.
        raw = context.request.get(URL).text()

        # 2. Rendered page, recording background requests.
        page = context.new_page()
        page.on("response", lambda r: responses.append(r)
                if r.request.resource_type in ("xhr", "fetch") else None)
        page.goto(URL, wait_until="domcontentloaded", timeout=90000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        for _ in range(SCROLL_ROUNDS):
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(1500)

        rendered = page.content()
        links = page.eval_on_selector_all("a[href]", LINKS_JS)
        prices = page.evaluate(PRICE_JS)
        page.screenshot(path=str(SCREENSHOT), full_page=True)

        w("=== HMT DISCOVERY REPORT ===")
        w(f"URL: {URL}")
        w(f"Raw HTML length: {len(raw)}  | '₹' count in raw HTML: {raw.count('₹')}")
        w(f"Rendered length: {len(rendered)} | '₹' count after JS: {rendered.count('₹')}")
        w("")

        w("=== BACKGROUND REQUESTS (XHR/fetch) ===")
        for r in responses:
            req = r.request
            own = SITE in urlparse(req.url).netloc
            w(f"\n--- {req.method} {req.url}")
            w(f"status: {r.status} | own site: {own}")
            headers = {k: v for k, v in req.headers.items() if k.lower() in KEEP_HEADERS}
            if headers:
                w(f"request headers: {headers}")
            if req.post_data:
                w(f"post data: {req.post_data[:1000]}")
            if own:
                try:
                    body = r.text()
                    w(f"response ({len(body)} chars), first {BODY_PREVIEW}:")
                    w(body[:BODY_PREVIEW])
                except Exception as e:
                    w(f"(could not read body: {e})")
        if not responses:
            w("(none recorded)")
        w("")

        w("=== WHERE PRICES APPEAR (parent element chain) ===")
        for item in prices:
            w(f"{item['text']!r}")
            for c in item["chain"]:
                w(f"    {c}")
        if not prices:
            w("(no prices found on the rendered page)")
        w("")

        w("=== SAME-SITE LINK PATTERNS (most common first) ===")
        groups = defaultdict(list)
        for link in links:
            if SITE in urlparse(link["href"]).netloc:
                groups[group_key(link["href"])].append(link)
        for key, items in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:15]:
            with_img = sum(1 for i in items if i["img"])
            w(f"\n{key}  -> {len(items)} links ({with_img} contain an image)")
            for i in items[:3]:
                w(f"    {i['href']}  | {i['text']!r}")

        browser.close()

    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"Done. Report: {REPORT}  Screenshot: {SCREENSHOT}")


if __name__ == "__main__":
    main()
