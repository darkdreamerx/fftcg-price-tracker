#!/usr/bin/env python3
"""FF TCG Price Tracker.

A small local app that tracks Final Fantasy TCG (Square Enix) prices for
singles and sealed products. It uses only the Python standard library, keeps
its data in a SQLite file next to this script, and serves a web page at
http://127.0.0.1:8765 that opens in your browser.

Prices come from tcgcsv.com, which republishes TCGplayer's catalog and prices
once a day. Each daily snapshot is stored, so price history grows over time.
"""

import json
import os
import platform
import re
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import shops

APP_VERSION = "1.6.0"
# Where the Update button gets new versions (a public GitHub repo: "owner/name").
UPDATE_REPO = os.environ.get("FFTCG_UPDATE_REPO", "darkdreamerx/fftcg-price-tracker")
UPDATE_BRANCH = "main"
APP_FILES = ["app.py", "shops.py", "index.html", "README.txt",
             "Start (Mac).command", "Start (Windows).bat"]
HERE = os.path.dirname(os.path.abspath(__file__))
# Your data lives outside the app folder, so a new version of the app can
# replace the folder without touching your prices, collection or watch list.
DATA_DIR = os.path.join(os.path.expanduser("~"), "FFTCG Price Tracker Data")
DB_PATH = os.environ.get("FFTCG_DB", os.path.join(DATA_DIR, "prices.db"))


def move_old_data():
    """First run of this version: bring over prices.db from an older copy of the
    app (this folder, or another copy next to it, e.g. in Downloads)."""
    if os.environ.get("FFTCG_DB") or os.path.exists(DB_PATH):
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    candidates = [os.path.join(HERE, "prices.db")]
    parent = os.path.dirname(HERE)
    try:
        for name in os.listdir(parent):
            candidates.append(os.path.join(parent, name, "prices.db"))
    except OSError:
        pass
    found = [c for c in candidates if os.path.isfile(c)]
    if found:
        import shutil
        newest = max(found, key=os.path.getmtime)
        shutil.copy2(newest, DB_PATH)
        print("Moved your saved data from %s" % newest)
SOURCE = os.environ.get("FFTCG_SOURCE", "https://tcgcsv.com").rstrip("/")
CATEGORY_ID = 24  # "Final Fantasy TCG" on TCGplayer / tcgcsv
USER_AGENT = "FFTCGPriceTracker/%s (personal use)" % APP_VERSION
HOST = "127.0.0.1"
PORT = int(os.environ.get("FFTCG_PORT", "8765"))
CHECK_EVERY_SECONDS = 6 * 60 * 60  # look for a new daily snapshot every 6 hours
REQUEST_GAP_SECONDS = 0.15  # be polite to tcgcsv (it asks for ~100 ms)

db_lock = threading.Lock()
refresh_lock = threading.Lock()
refresh_state = {"running": False, "message": "", "error": "", "progress": 0}
shop_lock = threading.Lock()
shop_state = {"running": False, "message": ""}
SHOP_REFRESH_HOURS = 20


# --------------------------------------------------------------------------- db

def connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


DB = None


def init_db():
    global DB
    DB = connect()
    DB.executescript("""
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS sets (
        group_id INTEGER PRIMARY KEY, name TEXT, abbreviation TEXT,
        published_on TEXT, modified_on TEXT);
    CREATE TABLE IF NOT EXISTS products (
        product_id INTEGER PRIMARY KEY, group_id INTEGER, name TEXT,
        number TEXT, rarity TEXT, element TEXT, card_type TEXT, cost TEXT,
        power TEXT, job TEXT, category TEXT, description TEXT,
        is_sealed INTEGER, image_url TEXT, url TEXT);
    CREATE TABLE IF NOT EXISTS prices (
        product_id INTEGER, subtype TEXT, day TEXT,
        low REAL, mid REAL, high REAL, market REAL, direct_low REAL,
        PRIMARY KEY (product_id, subtype, day));
    CREATE INDEX IF NOT EXISTS prices_day ON prices(day);
    CREATE TABLE IF NOT EXISTS current_prices (
        product_id INTEGER, subtype TEXT, day TEXT,
        low REAL, mid REAL, high REAL, market REAL, direct_low REAL,
        PRIMARY KEY (product_id, subtype));
    CREATE TABLE IF NOT EXISTS collection (
        id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER,
        subtype TEXT, qty INTEGER, paid REAL, added_on TEXT);
    CREATE TABLE IF NOT EXISTS watch (
        id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER,
        subtype TEXT, target REAL, created_on TEXT,
        triggered_on TEXT, triggered_price REAL, seen INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS shops (
        id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE, name TEXT,
        platform TEXT, currency TEXT, last_run TEXT, status TEXT,
        listings INTEGER, matched INTEGER);
    CREATE TABLE IF NOT EXISTS shop_listings (
        shop_id INTEGER, product_id INTEGER, subtype TEXT, title TEXT, url TEXT,
        price REAL, currency TEXT, price_usd REAL, in_stock INTEGER, day TEXT);
    CREATE INDEX IF NOT EXISTS shop_listings_product ON shop_listings(product_id, subtype);
    """)
    DB.commit()
    row = DB.execute("SELECT value FROM meta WHERE key='shops_seed_version'").fetchone()
    if int(row[0] if row else 0) < shops.SEED_VERSION:
        for url in shops.DEFAULT_SHOPS:
            DB.execute("INSERT OR IGNORE INTO shops(url, name, status) VALUES (?, ?, ?)",
                       (url, urllib.parse.urlparse(url).netloc, "Not checked yet"))
        DB.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('shops_seed_version', ?)",
                   (str(shops.SEED_VERSION),))
        DB.execute("DELETE FROM meta WHERE key='shops_last_run'")  # check new shops soon
        DB.commit()


def q(sql, args=()):
    with db_lock:
        return [dict(r) for r in DB.execute(sql, args).fetchall()]


def x(sql, args=()):
    with db_lock:
        cur = DB.execute(sql, args)
        DB.commit()
        return cur


def meta_get(key, default=None):
    rows = q("SELECT value FROM meta WHERE key=?", (key,))
    return rows[0]["value"] if rows else default


def meta_set(key, value):
    x("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))


def scraper_settings():
    """Hand the ScraperAPI key and this month's usage to shops.py."""
    month = time.strftime("%Y-%m")
    used = int(meta_get("scraper_used", "0") or 0) if meta_get("scraper_month") == month else 0
    shops.SCRAPER.update(key=meta_get("scraper_key") or "",
                         limit=int(meta_get("scraper_limit", "1000") or 0),
                         used=used, month=month, save=save_scraper_use)


def save_scraper_use(month, used):
    meta_set("scraper_month", month)
    meta_set("scraper_used", used)


# ---------------------------------------------------------------------- fetch

_ssl_ctx = None


def ssl_context():
    """An SSL context that trusts the computer's own root certificates.

    Python from python.org on a Mac ships without any trusted certificates
    until "Install Certificates.command" is run, which makes every HTTPS
    request fail. To avoid that manual step, also load the roots from the
    macOS system keychain (and from certifi, if it happens to be installed).
    """
    global _ssl_ctx
    if _ssl_ctx is not None:
        return _ssl_ctx
    ctx = ssl.create_default_context()
    try:
        import certifi  # optional
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    if platform.system() == "Darwin":
        for keychain in ("/System/Library/Keychains/SystemRootCertificates.keychain",
                         "/Library/Keychains/System.keychain"):
            try:
                pem = subprocess.run(["security", "find-certificate", "-a", "-p", keychain],
                                     capture_output=True, text=True, timeout=30).stdout
                if "BEGIN CERTIFICATE" in pem:
                    ctx.load_verify_locations(cadata=pem)
            except Exception:
                pass
    _ssl_ctx = ctx
    return ctx


def fetch(path, as_json=True):
    req = urllib.request.Request(SOURCE + path, headers={"User-Agent": USER_AGENT})
    ctx = ssl_context() if SOURCE.startswith("https") else None
    for attempt, wait in enumerate((3, 10, 30, None)):
        try:
            with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
                body = resp.read().decode("utf-8")
            break
        except urllib.error.URLError as e:
            # Name lookup failures and dropped connections are often brief
            # (for example right after the computer wakes up), so retry.
            if wait is None or getattr(e, "code", None) in (403, 404):
                host = urllib.parse.urlparse(SOURCE).netloc
                reason = getattr(e, "reason", e)
                if "nodename" in str(reason) or "Name or service" in str(reason) \
                        or "getaddrinfo" in str(reason):
                    raise RuntimeError(
                        "your computer couldn't look up %s. Check that you're online and "
                        "that no VPN, ad blocker or network filter is blocking that site "
                        "(try opening https://%s/last-updated.txt in your browser)" % (host, host))
                raise
            time.sleep(wait)
    time.sleep(REQUEST_GAP_SECONDS)
    return json.loads(body) if as_json else body.strip()


def ext(product, key):
    for item in product.get("extendedData") or []:
        if item.get("name") == key:
            return item.get("value")
    return None


def looks_sealed(product):
    if ext(product, "Number"):
        return False
    rarity = (ext(product, "Rarity") or "").strip().lower()
    if rarity and rarity != "none":
        return False
    return True


def refresh(force=False):
    """Download the newest daily snapshot. Returns True if new data was saved."""
    if not refresh_lock.acquire(blocking=False):
        return False
    refresh_state.update(running=True, error="", progress=0,
                         message="Checking for new prices...")
    try:
        stamp = fetch("/last-updated.txt", as_json=False)
        if not force and stamp == meta_get("source_updated"):
            refresh_state["message"] = "Prices are already up to date."
            meta_set("last_check", now_iso())
            return False
        day = parse_day(stamp)
        groups = fetch("/tcgplayer/%d/groups" % CATEGORY_ID)["results"]
        total = len(groups)
        product_rows, price_rows, set_rows = [], [], []
        for i, g in enumerate(groups, 1):
            refresh_state["message"] = "Downloading %s (%d of %d)" % (g["name"], i, total)
            refresh_state["progress"] = int(100 * (i - 1) / max(total, 1))
            gid = g["groupId"]
            set_rows.append((gid, g["name"], g.get("abbreviation"),
                             g.get("publishedOn"), g.get("modifiedOn")))
            for p in fetch("/tcgplayer/%d/%d/products" % (CATEGORY_ID, gid))["results"]:
                product_rows.append((
                    p["productId"], gid, p.get("name"), ext(p, "Number"),
                    ext(p, "Rarity"), ext(p, "Element"), ext(p, "CardType"),
                    ext(p, "Cost"), ext(p, "Power"), ext(p, "Job"),
                    ext(p, "Category"), ext(p, "Description"),
                    1 if looks_sealed(p) else 0,
                    p.get("imageUrl"), p.get("url")))
            for pr in fetch("/tcgplayer/%d/%d/prices" % (CATEGORY_ID, gid))["results"]:
                price_rows.append((
                    pr["productId"], pr.get("subTypeName") or "Normal", day,
                    pr.get("lowPrice"), pr.get("midPrice"), pr.get("highPrice"),
                    pr.get("marketPrice"), pr.get("directLowPrice")))
        with db_lock:
            DB.executemany("INSERT OR REPLACE INTO sets VALUES (?,?,?,?,?)", set_rows)
            DB.executemany("INSERT OR REPLACE INTO products VALUES "
                           "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", product_rows)
            DB.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?,?)", price_rows)
            DB.execute("DELETE FROM current_prices")
            DB.executemany("INSERT OR REPLACE INTO current_prices VALUES (?,?,?,?,?,?,?,?)",
                           price_rows)
            DB.commit()
        meta_set("source_updated", stamp)
        meta_set("last_check", now_iso())
        meta_set("price_day", day)
        fired = check_watch_list()
        refresh_state["message"] = "Updated %d products across %d sets." % (
            len(product_rows), total)
        if fired:
            refresh_state["message"] += " %d price alert(s)!" % len(fired)
        return True
    except Exception as e:  # network trouble etc. Keep the app usable.
        refresh_state["error"] = "Could not update prices: %s" % e
        refresh_state["message"] = ""
        return False
    finally:
        refresh_state["running"] = False
        refresh_state["progress"] = 100
        refresh_lock.release()


def parse_day(stamp):
    try:
        return date.fromisoformat(stamp.strip()[:10]).isoformat()
    except ValueError:
        return date.today().isoformat()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def background_updates():
    while True:
        refresh()
        if shops_due():
            refresh_shops()
        time.sleep(CHECK_EVERY_SECONDS)


# --------------------------------------------------------------------- alerts

def check_watch_list():
    rows = q("""SELECT w.id, w.target, p.name, c.market, c.low,
                       (SELECT MIN(price_usd) FROM shop_listings sl WHERE sl.product_id = w.product_id
                          AND sl.subtype = w.subtype AND sl.in_stock = 1) AS shop
                FROM watch w JOIN current_prices c
                  ON c.product_id = w.product_id AND c.subtype = w.subtype
                JOIN products p ON p.product_id = w.product_id
                WHERE w.triggered_on IS NULL""")
    fired = []
    for r in rows:
        tcg = r["market"] if r["market"] is not None else r["low"]
        options = [(p, where) for p, where in ((tcg, "TCGplayer"), (r["shop"], "a shop"))
                   if p is not None]
        if not options:
            continue
        price, where = min(options)
        if price <= r["target"]:
            x("UPDATE watch SET triggered_on=?, triggered_price=?, seen=0 WHERE id=?",
              (now_iso(), price, r["id"]))
            fired.append((r, price, where))
    for r, price, where in fired:
        notify("FF TCG price alert", "%s is $%.2f at %s (your target $%.2f)" % (
            r["name"], price, where, r["target"]))
    return fired


def notify(title, text):
    """Best-effort desktop notification. Never raises."""
    try:
        system = platform.system()
        if system == "Darwin":
            script = 'display notification %s with title %s' % (
                json.dumps(text), json.dumps(title))
            subprocess.Popen(["osascript", "-e", script])
        elif system == "Windows":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$n=New-Object System.Windows.Forms.NotifyIcon;"
                "$n.Icon=[System.Drawing.SystemIcons]::Information;"
                "$n.Visible=$true;"
                "$n.ShowBalloonTip(10000,%s,%s,'Info');"
                "Start-Sleep -Seconds 11;$n.Dispose()"
            ) % (ps_quote(title), ps_quote(text))
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                              "-Command", ps],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif system == "Linux":
            subprocess.Popen(["notify-send", title, text])
    except Exception:
        pass


def ps_quote(s):
    return "'" + s.replace("'", "''") + "'"


# --------------------------------------------------------------------- shops

def refresh_shops(only_id=None, only_ids=None):
    """Read every shop (or one) and match its listings to products."""
    # A full check is skipped if one is already running; a single new shop waits its turn.
    if only_id:
        only_ids = [only_id]
    if not shop_lock.acquire(blocking=bool(only_ids)):
        return
    shop_state.update(running=True, message="Checking shops...")
    try:
        products = q("SELECT product_id, group_id, name, number, is_sealed FROM products")
        if not products:
            shop_state["message"] = "Waiting for TCGplayer data before checking shops."
            return
        matcher = shops.Matcher(products, q("SELECT group_id, name, abbreviation FROM sets"))
        ctx = ssl_context()
        rates = shops.exchange_rates(ctx)
        if rates:
            meta_set("fx_rates", json.dumps(rates))
        else:
            rates = json.loads(meta_get("fx_rates") or "{}")
        targets = q("SELECT * FROM shops") if not only_ids else [
            s for s in q("SELECT * FROM shops") if s["id"] in set(only_ids)]
        slowed = []
        day = date.today().isoformat()
        done = [0]

        def process(shop):
            label = shop["name"] or shop["url"]

            def progress(msg):
                shop_state["message"] = "Checking shops (%d of %d done): %s" % (
                    done[0], len(targets), msg)
            progress(label)
            try:
                name, platform_name, currency, items = shops.read_shop(shop["url"], ctx, progress)
                rate = rates.get(currency) if currency != "USD" else 1.0
                rows = []
                for item in items:
                    hit = matcher.match(item)
                    if not hit:
                        continue
                    pick = shops.best_variant(item["variants"])
                    if not pick:
                        continue
                    price, in_stock = pick
                    usd = round(price / rate, 2) if rate else None
                    rows.append((shop["id"], hit[0], hit[1], item["title"], item["url"],
                                 price, currency, usd, 1 if in_stock else 0, day))
                if not q("SELECT 1 FROM shops WHERE id=?", (shop["id"],)):
                    return  # removed while we were reading it
                with db_lock:
                    DB.execute("DELETE FROM shop_listings WHERE shop_id=?", (shop["id"],))
                    DB.executemany("INSERT INTO shop_listings VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
                    DB.commit()
                note = "OK" if rows else "No Final Fantasy TCG products found"
                if currency != "USD" and not rate:
                    note += " (couldn't get the %s exchange rate)" % currency
                x("UPDATE shops SET name=?, platform=?, currency=?, last_run=?, status=?, "
                  "listings=?, matched=? WHERE id=?",
                  (name, platform_name, currency, now_iso(), note, len(items), len(rows),
                   shop["id"]))
            except shops.SlowDown:
                slowed.append(shop["id"])
                x("UPDATE shops SET status=? WHERE id=?",
                  ("Busy: the shop asked us to slow down, trying again in 20 minutes "
                   "(earlier prices kept)", shop["id"]))
            except shops.CrystalCommerceShop:
                x("UPDATE shops SET last_run=?, platform=?, status=?, matched=0 WHERE id=?",
                  (now_iso(), "Crystal Commerce",
                   'Checked when you use "Search the web" (this shop blocks daily checks)',
                   shop["id"]))
            except Exception as e:
                x("UPDATE shops SET last_run=?, status=? WHERE id=?",
                  (now_iso(), "Problem: %s" % e, shop["id"]))
            finally:
                done[0] += 1

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(process, targets))
        if not only_ids:
            meta_set("shops_last_run", now_iso())
        if slowed:
            threading.Timer(20 * 60, refresh_shops, kwargs={"only_ids": slowed}).start()
        check_watch_list()
        shop_state["message"] = "Shop prices updated."
    finally:
        shop_state["running"] = False
        shop_lock.release()


def shops_due():
    last = meta_get("shops_last_run")
    if not last:
        return True
    try:
        then = datetime.fromisoformat(last)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - then > timedelta(hours=SHOP_REFRESH_HOURS)


def web_search(product_id, subtype):
    """Find a card on shops across the web.

    1. Search the web a couple of different ways (2 Brave searches).
    2. For every shop that turns up, ask the shop's own search for this exact
       card (Shopify and WooCommerce), which finds it even when the web result
       was a different page of that shop.
    3. For other shops, read the page the web search found.
    Every listing is checked against the card number (or set, for sealed)."""
    key = meta_get("brave_key")
    if not key:
        return {"error": "no_key"}
    item = product_detail(product_id)
    if not item:
        return {"error": "Product not found."}
    name = re.sub(r"\s*\([^)]*\)", "", item["name"] or "").strip()
    sealed = bool(item["is_sealed"])
    number = (item["number"] or "").upper()
    base_num = shops.base_number(number)
    foil = " foil" if subtype == "Foil" else ""
    if sealed:
        name_q = name
        queries = ['"%s" final fantasy tcg' % name,
                   '%s final fantasy trading card game buy' % name]
        shop_query = name
    else:
        name = re.sub(r"\s+EX$", "", name)  # TCGplayer adds "EX"; shops usually don't
        queries = ['"%s" %s fftcg%s' % (base_num, name, foil),
                   '%s %s "final fantasy" tcg single%s' % (name, number, foil)]
        shop_query = base_num
    ctx = ssl_context()

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = list(pool.map(lambda qq: shops.brave_search(qq, key, ctx), queries))
    results, seen = [], set()
    for batch in batches:
        for r in batch:
            if r["url"] not in seen:
                seen.add(r["url"])
                results.append(r)
    by_host = {}
    for r in results:
        by_host.setdefault(r["host"], []).append(r)

    rates = json.loads(meta_get("fx_rates") or "{}")
    tracked = {urllib.parse.urlparse(s["url"]).netloc.lower() for s in shop_list()}
    set_name = shops.norm(item.get("set_name") or "")

    def relevant(title):
        t = (title or "").upper()
        if sealed:
            kind = shops.sealed_kind(name)
            return (shops.norm(name) in shops.norm(title) or set_name and set_name in shops.norm(title)) \
                and (not kind or shops.sealed_kind(title) == kind)
        m = shops.NUMBER_RE.search(t)
        if not m or shops.base_number(m.group(1).upper()) != base_num:
            return False
        return ("FOIL" in t) == (subtype == "Foil")

    stats = {"blocked": 0, "no_price": 0, "other_cards": 0}
    report = []  # what each shop answered, shown under "Details"
    if sealed:
        shop_queries = [name]
    else:
        shop_queries = [base_num, name, number]  # shops' own search boxes differ

    def per_host(host):
        hits = by_host[host]
        base = "https://" + host
        listings = []
        platform_name = None
        for sq in shop_queries:
            try:
                platform_name, listings = shops.search_shop(base, sq, ctx)
            except Exception:
                platform_name = None
                break
            if any(relevant(f["title"]) for f in listings):
                break
        if not platform_name:
            for r in hits[:3]:
                try:
                    found = shops.read_any_page(r["url"], ctx)
                except Exception:
                    stats["blocked"] += 1
                    continue
                if not found:
                    stats["no_price"] += 1
                    continue
                found["url"] = r["url"]
                found["title"] = found["title"] or r["title"]
                listings.append(found)
        out = []
        for f in listings:
            ok = relevant(f["title"])
            if not ok:
                stats["other_cards"] += 1
                continue
            cur = f.get("currency") or "USD"
            rate = 1.0 if cur == "USD" else rates.get(cur)
            out.append({"shop": host, "url": f["url"], "title": f["title"],
                        "price": f["price"], "currency": cur,
                        "price_usd": round(f["price"] / rate, 2) if rate else None,
                        "in_stock": bool(f["in_stock"]), "relevant": True,
                        "tracked": host in tracked})
        report.append({"shop": host, "how": platform_name and (platform_name + " shop search")
                       or "web page", "outcome": ("found %d" % len(out)) if out else
                       ("%d listing(s), none for this card" % len(listings)) if listings
                       else "no price found"})
        return out

    hosts = list(by_host)[:30]

    def per_cc(base):
        host = urllib.parse.urlparse(base).netloc
        listings, seen_any, error = [], 0, None
        for sq in shop_queries:
            try:
                got = shops.search_crystal_commerce(base, sq, ctx)
            except Exception as e:
                error = str(e)
                break
            seen_any += len(got)
            listings = [f for f in got if relevant(f["title"])]
            if listings:
                break
        if error and not listings:
            stats["blocked"] += 1
            report.append({"shop": host, "how": "Crystal Commerce shop search",
                           "outcome": "couldn't search: %s" % error})
            return []
        out = []
        for f in listings:
            cur = f.get("currency") or "USD"
            rate = 1.0 if cur == "USD" else rates.get(cur)
            out.append({"shop": host, "url": f["url"], "title": f["title"],
                        "price": f["price"], "currency": cur,
                        "price_usd": round(f["price"] / rate, 2) if rate else None,
                        "in_stock": bool(f["in_stock"]), "relevant": True, "tracked": True})
        report.append({"shop": host, "how": "Crystal Commerce shop search",
                       "outcome": ("found %d" % len(out)) if out else
                       "%d result(s), none for this card" % seen_any})
        return out

    cc_bases = sorted({shops.normalize_url(s["url"])[0] for s in shop_list()
                       if s.get("platform") == "Crystal Commerce"} | set(
                           shops.normalize_url(u)[0] for u in shops.CC_SHOPS))
    cc_hosts = {urllib.parse.urlparse(b).netloc for b in cc_bases}
    hosts = [h for h in hosts if h not in cc_hosts]
    with ThreadPoolExecutor(max_workers=10) as pool:
        found = [f for group in pool.map(per_host, hosts) for f in group]
        found += [f for group in pool.map(per_cc, cc_bases) for f in group]
    hosts += list(cc_hosts)
    found.sort(key=lambda f: (not f["in_stock"],
                              f["price_usd"] if f["price_usd"] is not None else 1e9))
    return {"query": " | ".join(queries), "searched": len(results), "shops": len(hosts),
            "results": found, "stats": stats,
            "report": sorted(report, key=lambda r: (not r["outcome"].startswith("found"), r["shop"]))}


def shop_list():
    return q("SELECT * FROM shops ORDER BY name COLLATE NOCASE")


# ------------------------------------------------------------------- queries

SORTS = {
    "name": "p.name", "set": "s.published_on", "number": "p.number",
    "rarity": "p.rarity", "element": "p.element", "market": "c.market",
    "low": "c.low", "change7": "change7", "change30": "change30", "shop": "best_shop",
}


def list_products(params):
    where, args = ["1=1"], []
    # Every word must match somewhere, so "Sephiroth 3-039R" finds "Sephiroth EX" (3-039R).
    for word in params.get("search", "").split():
        where.append("(p.name LIKE ? OR p.number LIKE ? OR p.job LIKE ? OR p.category LIKE ? "
                     "OR p.element LIKE ? OR s.name LIKE ?)")
        args += ["%" + word + "%"] * 6
    if params.get("set"):
        where.append("p.group_id = ?")
        args.append(int(params["set"]))
    kind = params.get("kind")
    if params.get("instock") == "1":
        where.append("EXISTS (SELECT 1 FROM shop_listings sl WHERE sl.product_id = p.product_id "
                     "AND sl.subtype = COALESCE(c.subtype, 'Normal') AND sl.in_stock = 1)")
    if kind == "singles":
        where.append("p.is_sealed = 0")
    elif kind == "sealed":
        where.append("p.is_sealed = 1")
    for key, col in (("rarity", "p.rarity"), ("element", "p.element"),
                     ("type", "p.card_type"), ("finish", "COALESCE(c.subtype, 'Normal')")):
        if params.get(key):
            where.append(col + " = ?")
            args.append(params[key])
    for key, op in (("min", ">="), ("max", "<=")):
        if params.get(key):
            where.append("COALESCE(c.market, c.low) %s ?" % op)
            args.append(float(params[key]))
    sort = SORTS.get(params.get("sort", "market"), "c.market")
    order = "ASC" if params.get("order") == "asc" else "DESC"
    limit = min(int(params.get("limit", 200)), 2000)
    offset = int(params.get("offset", 0))
    day = meta_get("price_day") or date.today().isoformat()
    d7 = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    d30 = (date.fromisoformat(day) - timedelta(days=30)).isoformat()
    base = """
      FROM products p
      LEFT JOIN current_prices c ON c.product_id = p.product_id
      LEFT JOIN sets s ON s.group_id = p.group_id
      WHERE """ + " AND ".join(where)
    total = q("SELECT COUNT(*) AS n " + base, args)[0]["n"]
    rows = q("""
      SELECT p.product_id, p.name, p.number, p.rarity, p.element, p.card_type,
             p.is_sealed, p.image_url, p.url, s.name AS set_name,
             COALESCE(c.subtype, 'Normal') AS subtype, c.low, c.mid, c.high, c.market, c.direct_low,
             (c.market - (SELECT h.market FROM prices h WHERE h.product_id = c.product_id
                AND h.subtype = c.subtype AND h.day <= ? ORDER BY h.day DESC LIMIT 1)) AS change7,
             (c.market - (SELECT h.market FROM prices h WHERE h.product_id = c.product_id
                AND h.subtype = c.subtype AND h.day <= ? ORDER BY h.day DESC LIMIT 1)) AS change30,
             (SELECT MIN(sl.price_usd) FROM shop_listings sl WHERE sl.product_id = p.product_id
                AND sl.subtype = COALESCE(c.subtype, 'Normal') AND sl.in_stock = 1) AS best_shop,
             (SELECT COUNT(*) FROM shop_listings sl WHERE sl.product_id = p.product_id
                AND sl.subtype = COALESCE(c.subtype, 'Normal') AND sl.in_stock = 1) AS shop_count
      """ + base + " ORDER BY " + sort + " IS NULL, " + sort + " " + order +
             ", p.name LIMIT ? OFFSET ?", [d7, d30] + args + [limit, offset])
    return {"total": total, "rows": rows}


def filters():
    def distinct(col, table="products"):
        return [r["v"] for r in q("SELECT DISTINCT %s AS v FROM %s WHERE %s IS NOT NULL "
                                  "AND %s <> '' ORDER BY v" % (col, table, col, col))]
    return {
        "sets": q("SELECT group_id, name, abbreviation FROM sets ORDER BY published_on DESC"),
        "rarities": distinct("rarity"),
        "elements": distinct("element"),
        "types": distinct("card_type"),
        "finishes": distinct("subtype", "current_prices"),
    }


def history(product_id, subtype):
    return q("SELECT day, low, mid, high, market FROM prices WHERE product_id=? "
             "AND subtype=? ORDER BY day", (product_id, subtype))


def product_detail(product_id):
    rows = q("SELECT p.*, s.name AS set_name FROM products p LEFT JOIN sets s "
             "ON s.group_id = p.group_id WHERE p.product_id=?", (product_id,))
    if not rows:
        return None
    item = rows[0]
    item["prices"] = q("SELECT * FROM current_prices WHERE product_id=?", (product_id,))
    name = item["name"] or ""
    query = urllib.parse.quote_plus("FFTCG " + name + (" " + item["number"] if item["number"] else ""))
    item["links"] = {
        "TCGplayer": item["url"],
        "eBay sold": "https://www.ebay.com/sch/i.html?_nkw=%s&LH_Sold=1&LH_Complete=1" % query,
        "eBay listings": "https://www.ebay.com/sch/i.html?_nkw=%s" % query,
    }
    item["shops"] = q("""SELECT s.name AS shop, s.url AS shop_url, l.subtype, l.title, l.url,
                                l.price, l.currency, l.price_usd, l.in_stock, l.day
                         FROM shop_listings l JOIN shops s ON s.id = l.shop_id
                         WHERE l.product_id = ?
                         ORDER BY l.in_stock DESC, l.price_usd IS NULL, l.price_usd""",
                      (product_id,))
    return item


def collection():
    rows = q("""SELECT col.id, col.product_id, col.subtype, col.qty, col.paid,
                       p.name, p.number, p.rarity, p.is_sealed, p.image_url,
                       s.name AS set_name, c.market, c.low
                FROM collection col
                JOIN products p ON p.product_id = col.product_id
                LEFT JOIN sets s ON s.group_id = p.group_id
                LEFT JOIN current_prices c ON c.product_id = col.product_id
                     AND c.subtype = col.subtype
                ORDER BY COALESCE(c.market, c.low, 0) * col.qty DESC""")
    value = sum((r["market"] if r["market"] is not None else (r["low"] or 0)) * r["qty"]
                for r in rows)
    paid = sum((r["paid"] or 0) * r["qty"] for r in rows)
    return {"rows": rows, "value": round(value, 2), "paid": round(paid, 2),
            "count": sum(r["qty"] for r in rows)}


def watch_list():
    return q("""SELECT w.*, p.name, p.number, p.image_url, s.name AS set_name,
                       c.market, c.low
                FROM watch w JOIN products p ON p.product_id = w.product_id
                LEFT JOIN sets s ON s.group_id = p.group_id
                LEFT JOIN current_prices c ON c.product_id = w.product_id
                     AND c.subtype = w.subtype
                ORDER BY w.triggered_on IS NULL, w.triggered_on DESC, w.created_on DESC""")


def status():
    return {
        "version": APP_VERSION,
        "price_day": meta_get("price_day"),
        "last_check": meta_get("last_check"),
        "products": q("SELECT COUNT(*) AS n FROM products")[0]["n"],
        "history_days": q("SELECT COUNT(DISTINCT day) AS n FROM prices")[0]["n"],
        "new_alerts": q("SELECT COUNT(*) AS n FROM watch WHERE triggered_on IS NOT NULL "
                        "AND seen = 0")[0]["n"],
        "refresh": dict(refresh_state),
        "shops": dict(shop_state),
    }


# -------------------------------------------------------------------- update

def update_url(name):
    base = os.environ.get("FFTCG_UPDATE_BASE") or \
        "https://raw.githubusercontent.com/%s/%s" % (UPDATE_REPO, UPDATE_BRANCH)
    return "%s/%s?t=%d" % (base, urllib.parse.quote(name), int(time.time()))


def download(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Cache-Control": "no-cache"})
    ctx = ssl_context() if url.startswith("https") else None
    with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
        return resp.read()


def version_tuple(v):
    return tuple(int(p) for p in re.findall(r"\d+", v or "0"))


def check_update():
    if not (UPDATE_REPO or os.environ.get("FFTCG_UPDATE_BASE")):
        return {"current": APP_VERSION, "configured": False, "available": False}
    try:
        latest = download(update_url("version.txt")).decode("utf-8").strip()
    except Exception as e:
        return {"current": APP_VERSION, "configured": True, "available": False,
                "error": "Couldn't check for updates: %s" % e}
    return {"current": APP_VERSION, "latest": latest, "configured": True,
            "available": version_tuple(latest) > version_tuple(APP_VERSION)}


def apply_update():
    """Download every app file, check it, then replace the old files and restart.
    Your data folder is never touched."""
    files = {}
    for name in APP_FILES:
        files[name] = download(update_url(name))
    for name in ("app.py", "shops.py"):  # refuse a broken download
        compile(files[name], name, "exec")
    for name, data in files.items():
        path = os.path.join(HERE, name)
        tmp = path + ".new"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        if name.endswith(".command"):
            os.chmod(path, 0o755)
    threading.Timer(1.0, restart).start()


def restart():
    env = dict(os.environ, FFTCG_NO_BROWSER="1", FFTCG_RESTART="1")
    script = os.path.join(HERE, "app.py")
    if platform.system() == "Windows":
        subprocess.Popen([sys.executable, script], env=env, cwd=HERE)
        os._exit(0)
    os.environ.update(env)
    os.execv(sys.executable, [sys.executable, script])


# ---------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def blocked(self, path):
        """Only this app's own page may use the app.

        * The Host check stops other websites from reaching it through
          "DNS rebinding" tricks.
        * The X-FFTCG header can only be sent by this app's page: browsers
          refuse to let another website add it to a request to this address,
          so other sites can't change settings or use up your searches."""
        host = (self.headers.get("Host") or "").lower()
        if host not in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT):
            return True
        # Read-only status stays open so a page from an older version can
        # still notice the app restarting after an update.
        if path.startswith("/api/") and path not in ("/api/collection.csv", "/api/status") \
                and self.headers.get("X-FFTCG") != "1":
            return True
        return False

    def deny(self):
        self.send_json({"error": "forbidden"}, 403)

    def route(self):
        u = urllib.parse.urlparse(self.path)
        params = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        return u.path, params

    def do_GET(self):
        path, params = self.route()
        if self.blocked(path):
            return self.deny()
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/status":
                self.send_json(status())
            elif path == "/api/filters":
                self.send_json(filters())
            elif path == "/api/products":
                self.send_json(list_products(params))
            elif path.startswith("/api/product/"):
                item = product_detail(int(path.rsplit("/", 1)[1]))
                self.send_json(item or {"error": "not found"}, 200 if item else 404)
            elif path == "/api/history":
                self.send_json(history(int(params["id"]), params.get("subtype", "Normal")))
            elif path == "/api/collection":
                self.send_json(collection())
            elif path == "/api/collection.csv":
                self.send_csv()
            elif path == "/api/watch":
                self.send_json(watch_list())
            elif path == "/api/shops":
                self.send_json(shop_list())
            elif path == "/api/settings":
                scraper_settings()
                self.send_json({"has_brave_key": bool(meta_get("brave_key")),
                                "has_scraper_key": bool(meta_get("scraper_key")),
                                "scraper_limit": shops.SCRAPER["limit"],
                                "scraper_used": shops.SCRAPER["used"]})
            elif path == "/api/update":
                self.send_json(check_update())
            elif path == "/api/websearch":
                try:
                    self.send_json(web_search(int(params["id"]), params.get("subtype", "Normal")))
                except Exception as e:
                    self.send_json({"error": str(e)})
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)

    def send_csv(self):
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Name", "Number", "Set", "Finish", "Qty", "Paid each",
                    "Market each", "Market total"])
        for r in collection()["rows"]:
            each = r["market"] if r["market"] is not None else r["low"]
            w.writerow([r["name"], r["number"], r["set_name"], r["subtype"], r["qty"],
                        r["paid"], each, round((each or 0) * r["qty"], 2)])
        body = buf.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Disposition", "attachment; filename=fftcg-collection.csv")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path, _ = self.route()
        if self.blocked(path):
            return self.deny()
        try:
            data = self.read_json()
            if path == "/api/refresh":
                threading.Thread(target=refresh, kwargs={"force": bool(data.get("force"))},
                                 daemon=True).start()
                self.send_json({"ok": True})
            elif path == "/api/collection":
                if data.get("id"):
                    x("UPDATE collection SET qty=?, paid=? WHERE id=?",
                      (int(data["qty"]), data.get("paid"), int(data["id"])))
                else:
                    x("INSERT INTO collection(product_id, subtype, qty, paid, added_on) "
                      "VALUES (?,?,?,?,?)", (int(data["product_id"]),
                                             data.get("subtype", "Normal"),
                                             int(data.get("qty", 1)), data.get("paid"),
                                             now_iso()))
                self.send_json({"ok": True})
            elif path == "/api/watch":
                x("INSERT INTO watch(product_id, subtype, target, created_on) VALUES (?,?,?,?)",
                  (int(data["product_id"]), data.get("subtype", "Normal"),
                   float(data["target"]), now_iso()))
                check_watch_list()
                self.send_json({"ok": True})
            elif path == "/api/shops":
                url = (data.get("url") or "").strip()
                if not url:
                    return self.send_json({"error": "Enter a shop's web address."}, 400)
                base, collection = shops.normalize_url(url)
                stored = base + ("/collections/" + collection if collection else "")
                cur = x("INSERT OR IGNORE INTO shops(url, name, status) VALUES (?,?,?)",
                        (stored, urllib.parse.urlparse(base).netloc, "Checking..."))
                new_id = cur.lastrowid if cur.rowcount else q(
                    "SELECT id FROM shops WHERE url=?", (stored,))[0]["id"]
                threading.Thread(target=refresh_shops, args=(new_id,), daemon=True).start()
                self.send_json({"ok": True, "id": new_id})
            elif path == "/api/settings":
                if "brave_key" in data:
                    meta_set("brave_key", (data["brave_key"] or "").strip())
                if "scraper_key" in data:
                    meta_set("scraper_key", (data["scraper_key"] or "").strip())
                if "scraper_limit" in data:
                    meta_set("scraper_limit", max(0, int(data["scraper_limit"] or 0)))
                scraper_settings()
                self.send_json({"ok": True})
            elif path == "/api/update":
                apply_update()
                self.send_json({"ok": True})
            elif path == "/api/shops/refresh":
                threading.Thread(target=refresh_shops, daemon=True).start()
                self.send_json({"ok": True})
            elif path == "/api/watch/seen":
                x("UPDATE watch SET seen=1 WHERE triggered_on IS NOT NULL")
                self.send_json({"ok": True})
            elif path == "/api/watch/reset":
                x("UPDATE watch SET triggered_on=NULL, triggered_price=NULL, seen=0 WHERE id=?",
                  (int(data["id"]),))
                self.send_json({"ok": True})
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 400)

    def do_DELETE(self):
        path, params = self.route()
        if self.blocked(path):
            return self.deny()
        try:
            if path == "/api/collection":
                x("DELETE FROM collection WHERE id=?", (int(params["id"]),))
            elif path == "/api/watch":
                x("DELETE FROM watch WHERE id=?", (int(params["id"]),))
            elif path == "/api/shops":
                x("DELETE FROM shop_listings WHERE shop_id=?", (int(params["id"]),))
                x("DELETE FROM shops WHERE id=?", (int(params["id"]),))
            else:
                return self.send_json({"error": "not found"}, 404)
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"error": str(e)}, 400)


def main():
    if sys.version_info < (3, 8):
        print("This app needs Python 3.8 or newer. Get it from https://www.python.org/downloads/")
        sys.exit(1)
    move_old_data()
    init_db()
    scraper_settings()
    server = None
    # After an update the old copy may need a moment to let go of the port.
    for _ in range(20 if os.environ.get("FFTCG_RESTART") == "1" else 1):
        try:
            server = ThreadingHTTPServer((HOST, PORT), Handler)
            break
        except OSError:
            time.sleep(0.5)
    if server is None:
        # Already running (or port busy): just open the browser to it.
        print("The app seems to be running already. Opening it in your browser.")
        webbrowser.open("http://%s:%d" % (HOST, PORT))
        return
    threading.Thread(target=background_updates, daemon=True).start()
    url = "http://%s:%d" % (HOST, PORT)
    print("FF TCG Price Tracker is running at " + url)
    print("Leave this window open while you use it. Close it (or press Ctrl+C) to stop.")
    if os.environ.get("FFTCG_NO_BROWSER") != "1":
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
