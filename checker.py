#!/usr/bin/env python3
"""
HMT stock watcher.

Checks https://www.hmtwatches.in for watches that become available to buy and
alerts you on Telegram, email and/or WhatsApp (CallMeBot). Settings live in .env.

Usage:
    python checker.py                 one check (this is what the server's timer runs)
    python checker.py --loop          keep checking every CHECK_INTERVAL_MINUTES (Ctrl+C stops)
    python checker.py --dump          watches in stock right now, with gender/movement and filter match
    python checker.py --dump --all    every watch, in stock or not
    python checker.py --test-alert    send a test message to every configured channel
    python checker.py --reset         forget saved state; the next run re-learns silently
"""

import argparse
import csv
import json
import logging
import os
import random
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
ENV_FILE = BASE_DIR / ".env"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "checker.log"
HISTORY_FILE = LOG_DIR / "stock_history.csv"

SITE = "https://www.hmtwatches.in"
LIST_PAGE = SITE + "/watches"
PRODUCTS_API = SITE + "/filter_products"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
PRODUCT_RE = re.compile(r"/product-(\d+)-([^/?#\"']+)")
UNAVAILABLE_WORDS = ("coming soon", "out of stock", "sold out")
MISSING_RUNS_BEFORE_GONE = 3   # tolerate a product briefly vanishing from the list
TIMEOUT = 30

# Labels on a product page and the keys they are stored under.
DETAIL_FIELDS = {
    "Model No.": "model",
    "Function": "function",
    "Collection": "collection",
    "Gender": "gender",
    "Movement": "movement",
    "Dial Color": "dial_color",
    "Strap Material": "strap",
}
GENDER_ALIASES = {"gents": "men", "mens": "men", "man": "men", "male": "men",
                  "ladies": "women", "womens": "women", "woman": "women", "female": "women"}

log = logging.getLogger("hmt")


# ---------------------------------------------------------------- settings

def load_env(path):
    """Read KEY=value lines from .env (comments on their own lines only)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def setting(name, default=""):
    return os.environ.get(name, default).strip()


def setting_int(name, default):
    raw = setting(name, str(default)) or str(default)
    try:
        return int(float(raw))
    except ValueError:
        log.warning(f"{name}={raw!r} is not a number; using {default}")
        return default


def setting_list(name):
    return [v.strip().lower() for v in setting(name).split(",") if v.strip()]


def flag(name, default):
    return setting(name, "true" if default else "false").lower() in ("1", "true", "yes", "on")


def setup_logging():
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logfile = TimedRotatingFileHandler(LOG_FILE, when="midnight",
                                       backupCount=setting_int("LOG_KEEP_DAYS", 7), encoding="utf-8")
    logfile.setFormatter(fmt)
    log.handlers = [console, logfile]
    log.setLevel(logging.INFO)


# ---------------------------------------------------------------- scraping

def make_session():
    """Open the listing page first so the site sets its cookies, as a browser would."""
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"})
    page = s.get(LIST_PAGE, timeout=TIMEOUT)
    page.raise_for_status()
    s.ajax_headers = {"X-Requested-With": "XMLHttpRequest", "Referer": LIST_PAGE, "Origin": SITE}
    token = re.search(r'name="csrf-token"\s+content="([^"]+)"', page.text)
    if token:
        s.ajax_headers["X-CSRF-TOKEN"] = token.group(1)
    return s


def pretty_name(slug):
    words = []
    for w in slug.replace("-", " ").split():
        if w.lower() == "hmt" or any(c.isdigit() for c in w) or not set(w.lower()) & set("aeiou"):
            words.append(w.upper())
        else:
            words.append(w.capitalize())
    return " ".join(words)


def parse_cards(fragment):
    """Turn the HTML fragment from /filter_products into {product_id: info}."""
    soup = BeautifulSoup(fragment, "html.parser")
    found = {}
    for item in soup.select("div.bc_p_item"):
        link = item.find("a", href=PRODUCT_RE)
        if not link:
            continue
        match = PRODUCT_RE.search(link["href"])
        pid, slug = match.group(1), match.group(2)

        # The status label may sit just outside bc_p_item, so read its wrapper
        # too, but only when the wrapper holds this one card.
        card = item
        parent = item.parent
        if parent is not None and parent.name == "div" and len(parent.select("div.bc_p_item")) == 1:
            card = parent
        text = " ".join(card.get_text(" ").split())
        lower = text.lower()

        status = "available"
        for word in UNAVAILABLE_WORDS:
            if word in lower:
                status = word.replace(" ", "_")
                break

        name_el = item.select_one("a.bc_p_name")
        shown = " ".join(name_el.get_text(" ").split()) if name_el else ""
        name = shown if shown and not shown.endswith("..") else pretty_name(slug)
        price = re.search(r"RS\.?\s*([\d,]+)", text, re.IGNORECASE)
        price_value = int(price.group(1).replace(",", "")) if price else 0
        url = link["href"] if link["href"].startswith("http") else SITE + link["href"]

        found[pid] = {
            "id": pid,
            "name": name,
            "slug": slug,
            "price": f"Rs. {price_value}" if price_value else "",
            "price_value": price_value,
            "status": status,
            "url": url,
        }
    return found


def fetch_products(session):
    max_pages = setting_int("MAX_PAGES", 40)
    delay = float(setting("PAGE_DELAY", "1") or 1)
    products = {}
    for page_no in range(1, max_pages + 1):
        resp = session.post(
            PRODUCTS_API,
            data={"load_more_count": page_no, "menu_val": "", "gender_type": ""},
            headers=session.ajax_headers,
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError:
            raise RuntimeError(f"/filter_products did not return JSON: {resp.text[:200]!r}")
        found = parse_cards(payload.get("html") or "")
        new_ids = set(found) - set(products)
        products.update(found)
        if not new_ids:          # past the last page (or the site returned the same items)
            break
        time.sleep(delay)
    return products


def fetch_details(session, url):
    """Read Gender, Movement, Collection etc. from a product page."""
    resp = session.get(url, timeout=TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    lines = [" ".join(line.split()) for line in soup.get_text("\n").splitlines()]
    lines = [line for line in lines if line]
    # The spec list starts at "Model No."; earlier "Dial Color" is the colour picker.
    start = lines.index("Model No.") if "Model No." in lines else 0
    details = {}
    for i in range(start, len(lines) - 1):
        key = DETAIL_FIELDS.get(lines[i])
        if key and key not in details and lines[i + 1] not in DETAIL_FIELDS:
            details[key] = lines[i + 1]
    return details


def with_details(session, items, cache):
    """Attach product-page details, fetching each product only once ever."""
    delay = float(setting("PAGE_DELAY", "1") or 1)
    out = []
    for p in items:
        d = cache.get(p["id"])
        if d is None:
            try:
                d = fetch_details(session, p["url"])
                if d:
                    cache[p["id"]] = d
                time.sleep(delay)
            except Exception as e:
                log.warning(f"Could not read details for {p['name']}: {e}")
                d = {}
        out.append((p, d))
    return out


# ---------------------------------------------------------------- filters

def norm_gender(value):
    value = value.strip().lower()
    return GENDER_ALIASES.get(value, value)


def matches_filters(p, d):
    """True if the watch passes every filter in .env. Unknown details never exclude a watch."""
    name = f"{p['name']} {p['slug']}".lower()

    genders = [norm_gender(g) for g in setting_list("GENDER")]
    if genders and d.get("gender") and norm_gender(d["gender"]) not in genders:
        return False

    movements = setting_list("MOVEMENT")
    if movements and d.get("movement") and not any(m in d["movement"].lower() for m in movements):
        return False

    collections = setting_list("COLLECTION")
    if collections and not any(c in f"{d.get('collection', '')} {name}".lower() for c in collections):
        return False

    keywords = setting_list("WATCH_KEYWORDS")
    if keywords and not any(k in name for k in keywords):
        return False
    if any(k in name for k in setting_list("EXCLUDE_KEYWORDS")):
        return False

    low, high = setting_int("MIN_PRICE", 0), setting_int("MAX_PRICE", 0)
    if p["price_value"] and ((low and p["price_value"] < low) or (high and p["price_value"] > high)):
        return False
    return True


def describe_filters():
    parts = []
    for key, label in (("GENDER", "gender"), ("MOVEMENT", "movement"), ("COLLECTION", "collection"),
                       ("WATCH_KEYWORDS", "name has"), ("EXCLUDE_KEYWORDS", "name doesn't have")):
        if setting_list(key):
            parts.append(f"{label}: {', '.join(setting_list(key))}")
    low, high = setting_int("MIN_PRICE", 0), setting_int("MAX_PRICE", 0)
    if low or high:
        parts.append(f"price: {low or 0}-{high or 'any'}")
    return "; ".join(parts) if parts else "none (all watches)"


# ---------------------------------------------------------------- state and history

def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning(f"State file unreadable ({e}); starting fresh")
        return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def record_history(rows):
    """Append in_stock / out_of_stock events to logs/stock_history.csv."""
    if not rows:
        return
    LOG_DIR.mkdir(exist_ok=True)
    new_file = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["time", "event", "id", "name", "price", "url"])
        writer.writerows(rows)


def prune_history(keep_days):
    if not HISTORY_FILE.exists():
        return
    cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat(timespec="seconds")
    with HISTORY_FILE.open(newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if len(rows) < 2:
        return
    kept = [r for r in rows[1:] if r and r[0] >= cutoff]
    if len(kept) != len(rows) - 1:
        with HISTORY_FILE.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([rows[0]] + kept)


# ---------------------------------------------------------------- notifications

def chunks(text, size):
    parts, current = [], ""
    for block in text.split("\n\n"):
        if current and len(current) + len(block) + 2 > size:
            parts.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
    if current:
        parts.append(current)
    return parts


def send_telegram(subject, text):
    token, chat = setting("TELEGRAM_BOT_TOKEN"), setting("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return None
    if not re.fullmatch(r"\d+:[\w-]{30,}", token):
        raise RuntimeError("TELEGRAM_BOT_TOKEN looks incomplete. It should be one line like "
                           "123456789:AAE... including everything after the colon")
    for part in chunks(f"{subject}\n\n{text}", 3800):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              data={"chat_id": chat, "text": part}, timeout=TIMEOUT)
        except requests.RequestException as e:   # keep the token out of logs
            raise RuntimeError(str(e).replace(token, "<token>")) from None
        if not r.ok:
            try:
                reason = r.json().get("description", "")
            except ValueError:
                reason = r.text[:200]
            hint = {401: "the token is wrong or was revoked",
                    404: "the token is wrong or was revoked",
                    400: "check TELEGRAM_CHAT_ID, and send your bot a message first",
                    403: "you blocked the bot or never pressed Start"}.get(r.status_code, "")
            raise RuntimeError(f"Telegram replied {r.status_code} {reason}" + (f" ({hint})" if hint else ""))
    return True


def send_email(subject, text):
    user = setting("SMTP_USER")
    password = setting("SMTP_PASSWORD").replace(" ", "")
    to = setting("EMAIL_TO")
    if not (user and password and to):
        return None
    host, port = setting("SMTP_HOST", "smtp.gmail.com"), setting_int("SMTP_PORT", 465)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(text)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=TIMEOUT) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=TIMEOUT) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
    return True


def send_whatsapp(subject, text):
    phone, key = setting("CALLMEBOT_PHONE"), setting("CALLMEBOT_APIKEY")
    if not (phone and key):
        return None
    for part in chunks(f"{subject}\n\n{text}", 1500):
        r = requests.get("https://api.callmebot.com/whatsapp.php",
                         params={"phone": phone, "text": part, "apikey": key}, timeout=TIMEOUT)
        r.raise_for_status()
        time.sleep(2)
    return True


def notify(subject, text):
    sent = 0
    for name, fn in (("Telegram", send_telegram), ("Email", send_email), ("WhatsApp", send_whatsapp)):
        try:
            if fn(subject, text):
                sent += 1
                log.info(f"Alert sent via {name}")
        except Exception as e:   # one broken channel must not stop the others
            log.error(f"{name} alert failed: {e}")
    if sent == 0:
        log.warning("No alert channel worked or none is configured in .env")
    return sent


def ping_healthcheck(suffix=""):
    url = setting("HEALTHCHECK_URL")
    if not url:
        return
    try:
        requests.get(url.rstrip("/") + suffix, timeout=10)
    except requests.RequestException as e:
        log.warning(f"Healthcheck ping failed: {e}")


def describe(pairs):
    blocks = []
    for p, d in pairs:
        extra = " · ".join(v for v in (d.get("gender"), d.get("movement"), d.get("collection")) if v)
        blocks.append(f"• {p['name']} - {p['price']}" + (f"\n{extra}" if extra else "") + f"\n{p['url']}")
    return "\n\n".join(blocks)


# ---------------------------------------------------------------- main logic

def run_check():
    state = load_state()
    fail_after = setting_int("FAIL_ALERT_AFTER", 3)

    try:
        session = make_session()
        products = fetch_products(session)
        if not products:
            raise RuntimeError("found 0 products; the site may have changed its layout")
    except Exception as e:
        failures = state.get("failures", 0) + 1
        state["failures"] = failures
        log.error(f"Check failed ({failures} in a row): {e}")
        if failures == fail_after:
            notify("⚠️ HMT watcher is failing", f"The last {failures} checks failed. Latest error:\n{e}")
        save_state(state)
        ping_healthcheck("/fail")
        return 1

    if state.get("failures", 0) >= fail_after:
        notify("✅ HMT watcher recovered", "Checks are working again.")
    state["failures"] = 0

    now = datetime.now()
    now_s = now.isoformat(timespec="seconds")
    old = state.get("products", {})
    known = set(state.get("known", []))
    first_run = not known
    details = state.setdefault("details", {})
    last_alert = state.setdefault("last_alert", {})

    became_available, went_away, new_listings = [], [], []
    for pid, p in products.items():
        was_available = old.get(pid, {}).get("status") == "available"
        if p["status"] == "available" and not was_available:
            became_available.append(p)
        elif was_available and p["status"] != "available":
            went_away.append(p)
        if pid not in known and p["status"] != "available":
            new_listings.append(p)

    # Keep briefly-missing products so a flaky page doesn't cause false "restocks".
    snapshot = {pid: dict(p, missing=0) for pid, p in products.items()}
    for pid, prev in old.items():
        if pid in products:
            continue
        missing = prev.get("missing", 0) + 1
        if missing < MISSING_RUNS_BEFORE_GONE:
            snapshot[pid] = dict(prev, missing=missing)
        elif prev.get("status") == "available":
            went_away.append(prev)

    record_history(
        [[now_s, "in_stock", p["id"], p["name"], p["price"], p["url"]] for p in became_available]
        + [[now_s, "out_of_stock", p["id"], p["name"], p["price"], p["url"]] for p in went_away]
    )

    available_now = [p for p in products.values() if p["status"] == "available"]
    log.info(f"{len(products)} products, {len(available_now)} in stock, "
             f"{len(became_available)} just came in, {len(went_away)} just went out")

    if first_run:
        pairs = [x for x in with_details(session, available_now, details) if matches_filters(*x)]
        for p, _ in pairs:
            last_alert[p["id"]] = now_s
        body = (f"Tracking {len(products)} watches every {setting_int('CHECK_INTERVAL_MINUTES', 3)} min.\n"
                f"Filters: {describe_filters()}\n\n"
                + (f"In stock now ({len(pairs)}):\n\n{describe(pairs)}" if pairs
                   else "Nothing matching your filters is in stock right now.")
                + "\n\nFrom now on you'll only hear when something new comes in.")
        notify("👋 HMT watcher started", body)
    else:
        cooldown = timedelta(hours=setting_int("ALERT_COOLDOWN_HOURS", 6))
        candidates = []
        for p in became_available:
            last = last_alert.get(p["id"])
            if last and now - datetime.fromisoformat(last) < cooldown:
                log.info(f"Not repeating alert for {p['name']} (already alerted at {last})")
                continue
            candidates.append(p)
        in_stock = [x for x in with_details(session, candidates, details) if matches_filters(*x)]
        listed = []
        if flag("ALERT_NEW_LISTINGS", False):
            listed = [x for x in with_details(session, new_listings, details) if matches_filters(*x)]

        sections = []
        if in_stock:
            sections.append(f"🟢 IN STOCK NOW ({len(in_stock)})\n\n{describe(in_stock)}")
        if listed:
            sections.append(f"🆕 NEWLY LISTED, NOT BUYABLE YET ({len(listed)})\n\n{describe(listed)}")
        if sections:
            subject = (f"🟢 HMT: {len(in_stock)} watch(es) in stock" if in_stock
                       else f"🆕 HMT: {len(listed)} new listing(s)")
            notify(subject, "\n\n".join(sections))
            for p, _ in in_stock:
                last_alert[p["id"]] = now_s

    today = now.date().isoformat()
    if state.get("last_prune") != today:
        prune_history(setting_int("HISTORY_KEEP_DAYS", 30))
        cutoff = now - timedelta(days=30)
        state["last_alert"] = {k: v for k, v in last_alert.items() if datetime.fromisoformat(v) > cutoff}
        state["last_prune"] = today

    state["products"] = snapshot
    state["known"] = sorted(known | set(products), key=int)
    state["last_success"] = now_s
    save_state(state)
    ping_healthcheck()
    return 0


def loop():
    minutes = max(1, setting_int("CHECK_INTERVAL_MINUTES", 3))
    log.info(f"Checking every {minutes} min. Press Ctrl+C to stop.")
    try:
        while True:
            try:
                run_check()
            except Exception as e:      # never let one bad run end the loop
                log.exception(f"Unexpected error: {e}")
            time.sleep(minutes * 60 + random.randint(0, 20))
    except KeyboardInterrupt:
        log.info("Stopped")
    return 0


def dump(show_all):
    state = load_state()
    session = make_session()
    products = fetch_products(session)
    cache = state.setdefault("details", {})
    items = sorted(products.values(), key=lambda p: int(p["id"]), reverse=True)
    if show_all:
        pairs = [(p, cache.get(p["id"], {})) for p in items]   # cached details only, to stay light
    else:
        pairs = with_details(session, [p for p in items if p["status"] == "available"], cache)
    save_state(state)

    print(f"Filters: {describe_filters()}\n")
    print(f"{'ID':>5}  {'STATUS':<12} {'PRICE':<10} {'GENDER':<7} {'MOVEMENT':<20} {'MATCH':<5}  NAME")
    for p, d in pairs:
        match = "yes" if matches_filters(p, d) else "no"
        print(f"{p['id']:>5}  {p['status']:<12} {p['price']:<10} {d.get('gender', '-'):<7} "
              f"{d.get('movement', '-'):<20} {match:<5}  {p['name']}")
    available = sum(1 for p in products.values() if p["status"] == "available")
    print(f"\n{len(products)} watches on the site, {available} in stock, "
          f"{sum(1 for p, d in pairs if matches_filters(p, d))} shown above match your filters")
    return 0


def main():
    parser = argparse.ArgumentParser(description="HMT watch stock checker")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--loop", action="store_true", help="keep checking every CHECK_INTERVAL_MINUTES")
    group.add_argument("--dump", action="store_true", help="list watches in stock and their details")
    group.add_argument("--test-alert", action="store_true", help="send a test alert")
    group.add_argument("--reset", action="store_true", help="forget saved state")
    parser.add_argument("--all", action="store_true", help="with --dump: include watches not in stock")
    args = parser.parse_args()

    load_env(ENV_FILE)
    setup_logging()

    if args.loop:
        return loop()
    if args.dump:
        return dump(args.all)
    if args.test_alert:
        return 0 if notify("✅ HMT watcher test", "If you can read this, alerts are working.") else 1
    if args.reset:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
        log.info("State cleared; the next run will re-learn current stock without alerts")
        return 0
    return run_check()


if __name__ == "__main__":
    sys.exit(main())
