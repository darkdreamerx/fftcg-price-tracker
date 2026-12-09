"""Read Final Fantasy TCG prices from independent online card shops.

Supported shop platforms:
  * Shopify (most small card shops): public /products.json feeds.
  * WooCommerce: the public Store API at /wp-json/wc/store/v1/products.

Each shop listing is matched to a TCGplayer product by its card number
(e.g. 27-001R) for singles, or by set name and product kind (booster box,
pack, case...) for sealed products. Prices in other currencies are converted
to USD with a daily exchange rate.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "Mozilla/5.0 (compatible; FFTCGPriceTracker/1.1; personal price checker)"
GAP = 1.2  # seconds between requests to the same shop
MAX_PAGES = 60  # 250 products per page -> up to 15,000 products per collection
SCAN_PAGES = 20  # pages to scan when a shop has no Final Fantasy collection

CARDMARKET_URL = "https://www.cardmarket.com/en/FinalFantasy"
CARDMARKET_GAME = 9  # Final Fantasy on Cardmarket's public data downloads
CARDMARKET_FILES = "https://downloads.s3.cardmarket.com/productCatalog"

CC_SHOPS = [  # known Crystal Commerce stores selling FFTCG singles
    "https://carte.levalet.com",
    "https://www.atlascollectables.com",
    "https://www.sequencecomics.ca",
]

# Starting list, verified as readable. Bump SEED_VERSION when adding shops so
# existing installs pick up the new ones.
SEED_VERSION = 5
DEFAULT_SHOPS = [
    # Marketplaces (many sellers each)
    CARDMARKET_URL,                              # Europe, thousands of sellers (EUR)
    # United States (USD)
    "https://www.cardcaverntradingcards.com",
    "https://knightanddaygames.com",
    "https://totalcards.net",
    "https://riftgate.com",
    "https://flipsidegaming.com",
    "https://phantomich.com",
    "https://cardboardtradingpost.com",
    # Canada (CAD)
    "https://www.cardboardmemories.ca",
    "https://pastimesports.ca",
    # United Kingdom (GBP)
    "https://thecardvault.co.uk",
    "https://hodgestradingcards.com",
    "https://zatu.com",
    "https://www.asmodee.co.uk",
    # Australia (AUD) and New Zealand (NZD)
    "https://www.goodgames.com.au",
    "https://vaultgames.com.au",
    "https://www.hobbyco.com.au",
    "https://tcgcollectornz.com",
    # Hong Kong (HKD), Taiwan and Japan
    "https://beehivetcg.com/collections/final-fantansy-tcg-english-version",
    "https://hobbyxstore.com",
    "https://www.tcghobby.com",
    "https://japan-figure.com",
    # Added from the worldwide sweep (Dec 2026). Shops that turn out to be
    # unreadable or to carry no FFTCG are hidden in the app automatically.
    "https://store.401games.ca/collections/all-final-fantasy-tcg",      # Canada
    "https://hairyt.com/collections/final-fantasy-tcg-singles",         # Canada
    "https://us.hairyt.com/collections/final-fantasy-tcg-singles",      # US
    "https://komodocollectibles.ca",                                    # Canada
    "https://hardbrickgames.com/collections/final-fantasy-tcg-singles", # US
    "https://tcgtitans.com/collections/final-fantasy-tcg-singles",      # US
    "https://thehaventabletop.com/collections/final-fantasy-tcg-singles-1",  # US
    "https://www.gamersgauntlet.net",                                   # US
    "https://www.beardedcollectibles.com/collections/final-fantasy",    # US
    "https://apollietcg.com/collections/final-fantasy-singles",         # UK
    "https://glitchguild.co.uk",                                        # UK
    "https://displaybox.co.uk",                                         # UK (WooCommerce)
    "https://hobbysag.com/collections/final-fantasy-tcg",               # France
    "https://popngames.com",                                            # Spain/Mexico
    "https://bestcollect.ae",                                           # UAE (WooCommerce)
    "https://www.legendsarchive.com.au/collections/all-fftcg",          # Australia, FFTCG specialist
    "https://tcg.goodgames.com.au/collections/final-fantasy-singles",   # Australia
    "https://www.thetraders.com.au/collections/tcg-singles/brand_final-fantasy",  # Australia
    "https://gamesempire.com.au/collections/final-fantasy-tcg",         # Australia
    "https://kccollectibles.com.au/collections/final-fantasy-singles",  # Australia
    "https://www.supergamers.com.au/collections/final-fantasy",         # Australia
    "https://www.gameology.com.au/collections/final-fantasy",           # Australia
    "https://mightycollectibles.com.au",                                # Australia (WooCommerce)
    "https://game-academia.com/collections/final-fantasy-trading-card-game",  # Singapore
    "https://www.greyogregames.com",                                    # Singapore
    "https://shop.greengatehobbies.com",                                # Southeast Asia
    "https://en.chitoroshop.com/collections/final-fantasy-trading-cards",     # Japan
    "https://www.1collectibles.com/collections/final-fantasy",          # Asia
    "https://www.tcgcanucks.ca",                                        # Canada
] + CC_SHOPS  # Crystal Commerce: checked during "Search the web" only

FF_WORDS = re.compile(r"final\s*fantan?sy|fftcg|ff\s*tcg", re.I)
NOT_FFTCG = re.compile(r"magic|mtg|gathering|commander|secret\s*lair", re.I)
NUMBER_RE = re.compile(r"(?<![\w-])((?:PR|B|C|S)-\d{3}[A-Z]?|\d{1,2}-\d{3}[A-Z]?)(?![\w])", re.I)
FOIL_RE = re.compile(r"\bfoil\b", re.I)
NM_RE = re.compile(r"near\s*mint|\bnm\b|default title|^new$|^sealed$", re.I)
SPECIAL_RE = re.compile(r"full\s*art|alternate|alt\.?\s*art|promo|\bjp\b|japanese", re.I)


# ------------------------------------------------------------------ http

class SlowDown(Exception):
    """The shop kept answering 429 Too Many Requests."""


# Optional scraping service (ScraperAPI). Only used when a shop refuses us
# directly (403 Forbidden, 429 Too Many Requests, 503), and only up to the
# monthly limit the user set. The app fills these in from its settings.
SCRAPER = {"key": "", "limit": 0, "used": 0, "month": "", "save": None}
SCRAPER_RETRY = (403, 429, 503)
SCRAPER_API = "https://api.scraperapi.com/?api_key=%s&url=%s"
_scraper_lock = __import__("threading").Lock()


def via_scraper(url, ctx, accept="text/html", limit=3_000_000):
    """Fetch url through ScraperAPI. Returns bytes, or None when no key is set
    or this month's limit is used up."""
    month = time.strftime("%Y-%m")
    with _scraper_lock:
        if not SCRAPER["key"]:
            return None
        if SCRAPER["month"] != month:
            SCRAPER.update(month=month, used=0)
        if SCRAPER["limit"] and SCRAPER["used"] >= SCRAPER["limit"]:
            return None
        SCRAPER["used"] += 1
        used = SCRAPER["used"]
    if SCRAPER["save"]:
        try:
            SCRAPER["save"](month, used)
        except Exception:
            pass
    api = SCRAPER_API % (
        urllib.parse.quote(SCRAPER["key"], safe=""), urllib.parse.quote(url, safe=""))
    req = urllib.request.Request(api, headers={"Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=70, context=ctx) as resp:
            return resp.read(limit)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("the ScraperAPI key was not accepted, or its credits are used up")
        raise


_last_hit = {}
_pace_lock = __import__("threading").Lock()


def _pace(url):
    """At most one request per GAP seconds to the same website."""
    host = urllib.parse.urlparse(url).netloc
    with _pace_lock:
        wait = _last_hit.get(host, 0) + GAP - time.time()
        _last_hit[host] = max(time.time(), _last_hit.get(host, 0) + GAP)
    if wait > 0:
        time.sleep(wait)


def get_json(url, ctx, tries=2):
    """Fetch JSON. On "429 Too Many Requests" back off and retry (several times
    when tries > 1); quick one-shot callers (tries=1) give up straight away."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    last = None
    backoff = [5, 20, 60, 120] if tries > 1 else []
    attempts = 0
    while True:
        _pace(url)
        try:
            with urllib.request.urlopen(req, timeout=40, context=ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in SCRAPER_RETRY and (e.code != 429 or not backoff):
                body = via_scraper(url, ctx, "application/json")
                if body is not None:
                    return json.loads(body.decode("utf-8"))
            if e.code == 429:
                if not backoff:
                    raise SlowDown()
                wait = backoff.pop(0)
                try:
                    wait = max(wait, min(int(e.headers.get("Retry-After") or 0), 180))
                except ValueError:
                    pass
                time.sleep(wait)
                continue
            raise
        except Exception as e:  # timeouts etc.
            last = e
            attempts += 1
            if attempts >= tries:
                raise last
            time.sleep(2)


def normalize_url(url):
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    u = urllib.parse.urlparse(url)
    base = "%s://%s" % (u.scheme.lower(), u.netloc.lower())
    m = re.search(r"/collections/([^?#]+?)/?(?:products\.json)?$", u.path)
    return base, (m.group(1).strip("/") if m else None)


def exchange_rates(ctx):
    """USD-based exchange rates, e.g. {"CAD": 1.38, ...}."""
    for url in ("https://open.er-api.com/v6/latest/USD",
                "https://api.frankfurter.app/latest?from=USD"):
        try:
            rates = get_json(url, ctx).get("rates") or {}
            if rates:
                rates["USD"] = 1.0
                return rates
        except Exception:
            continue
    return {}


# --------------------------------------------------------------- readers

def read_shopify(base, collection, meta, ctx, progress=None):
    """Return (shop_name, currency, items). Each item is a dict with
    title, url, text, variants [(title, price, available)]."""
    name = meta.get("name") or base
    currency = (meta.get("currency") or "USD").upper()

    handles = [collection] if collection else find_collections(base, ctx)
    items, seen = [], set()

    def add(products):
        for p in products:
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            tags = p.get("tags") or []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",")]
            items.append({
                "title": p.get("title") or "",
                "url": "%s/products/%s" % (base, p.get("handle")),
                "text": " ".join([p.get("title") or "", p.get("handle") or "",
                                  p.get("product_type") or "", p.get("vendor") or ""] + tags),
                "variants": [(v.get("title") or "", float(v.get("price") or 0),
                              bool(v.get("available"))) for v in p.get("variants") or []],
            })

    if handles:
        for h in handles:
            for page in range(1, MAX_PAGES + 1):
                if progress:
                    progress("%s: reading page %d" % (name, page))
                data = get_json("%s/collections/%s/products.json?limit=250&page=%d"
                                % (base, h, page), ctx)
                prods = data.get("products") or []
                add(prods)
                if len(prods) < 250:
                    break
    else:
        # No Final Fantasy collection: scan the whole catalog (capped).
        for page in range(1, SCAN_PAGES + 1):
            if progress:
                progress("%s: scanning page %d" % (name, page))
            prods = get_json("%s/products.json?limit=250&page=%d" % (base, page),
                             ctx).get("products") or []
            add([p for p in prods if FF_WORDS.search(
                " ".join([p.get("title") or "", p.get("vendor") or "",
                          p.get("product_type") or ""] + (p.get("tags") or [])))])
            if len(prods) < 250:
                break
    return name, currency, items


def find_collections(base, ctx):
    found = []
    for page in range(1, 6):
        cols = get_json("%s/collections.json?limit=250&page=%d" % (base, page),
                        ctx).get("collections") or []
        for c in cols:
            label = "%s %s" % (c.get("title") or "", c.get("handle") or "")
            if FF_WORDS.search(label) and not NOT_FFTCG.search(label) \
                    and (c.get("products_count") or 0) > 0:
                found.append(c)
        if len(cols) < 250:
            break
    # Biggest first; an "all" collection usually covers the others.
    found.sort(key=lambda c: c.get("products_count") or 0, reverse=True)
    return [c["handle"] for c in found[:3]]


def read_woocommerce(base, ctx, progress=None):
    items, currency = [], "USD"
    for page in range(1, 41):
        if progress:
            progress("%s: reading page %d" % (base, page))
        prods = get_json("%s/wp-json/wc/store/v1/products?search=%s&per_page=100&page=%d"
                         % (base, urllib.parse.quote("final fantasy"), page), ctx)
        for p in prods:
            pr = p.get("prices") or {}
            minor = int(pr.get("currency_minor_unit") or 2)
            currency = (pr.get("currency_code") or currency).upper()
            price = float(pr.get("price") or 0) / (10 ** minor)
            items.append({
                "title": p.get("name") or "",
                "url": p.get("permalink") or base,
                "text": " ".join([p.get("name") or ""] +
                                 [c.get("name", "") for c in p.get("categories") or []]),
                "variants": [("", price, bool(p.get("is_in_stock")))],
            })
        if len(prods) < 100:
            break
    return urllib.parse.urlparse(base).netloc, currency, items


def read_cardmarket(ctx, progress=None):
    """Cardmarket's public daily price guide (trend price across all its sellers)."""
    if progress:
        progress("Cardmarket: downloading price guide")
    guide = {g["idProduct"]: g for g in get_json(
        "%s/priceGuide/price_guide_%d.json" % (CARDMARKET_FILES, CARDMARKET_GAME), ctx
    ).get("priceGuides") or []}
    items = []
    for kind in ("singles", "nonsingles"):
        if progress:
            progress("Cardmarket: downloading %s list" % kind)
        try:
            products = get_json("%s/productList/products_%s_%d.json"
                                % (CARDMARKET_FILES, kind, CARDMARKET_GAME), ctx).get("products") or []
        except Exception:
            continue
        for p in products:
            g = guide.get(p.get("idProduct"))
            if not g:
                continue
            name = p.get("name") or ""
            search = re.sub(r"\s*\([^)]*\)\s*$", "", name)
            url = "%s/Products/Search?searchString=%s" % (CARDMARKET_URL, urllib.parse.quote(search))
            for foil, trend, low in ((False, g.get("trend"), g.get("low")),
                                     (True, g.get("trend-foil"), g.get("low-foil"))):
                price = trend or g.get("avg-foil" if foil else "avg")
                if not price:
                    continue
                items.append({
                    "title": name + (" (Foil)" if foil else "") + " - trend price",
                    "url": url,
                    "text": name + (" foil" if foil else ""),
                    "variants": [("", float(price), low is not None)],
                })
    return "Cardmarket (Europe)", "EUR", items


def read_shop(url, ctx, progress=None):
    """Return (name, platform, currency, items) or raise with a friendly message."""
    if "cardmarket.com" in url.lower():
        name, currency, items = read_cardmarket(ctx, progress)
        return name, "Marketplace", currency, items
    base, collection = normalize_url(url)
    meta = None
    try:
        meta = get_json(base + "/meta.json", ctx)
    except SlowDown:
        raise
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("the shop blocked automated price checks (HTTP %d)" % e.code)
    except Exception:
        pass
    if isinstance(meta, dict) and ("myshopify_domain" in meta or "currency" in meta):
        name, currency, items = read_shopify(base, collection, meta, ctx, progress)
        return name, "Shopify", currency, items
    try:
        name, currency, items = read_woocommerce(base, ctx, progress)
        return name, "WooCommerce", currency, items
    except Exception:
        pass
    if is_crystal_commerce(base, ctx):
        raise CrystalCommerceShop()
    raise RuntimeError("couldn't read this shop. It may be down, or built on a website "
                       "type that isn't supported yet (Shopify and WooCommerce shops work)")


# -------------------------------------------------------------- matching

def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def sealed_kind(title):
    t = title.lower()
    if "case" in t:
        return "case"
    if "booster box" in t or "display" in t:
        return "box"
    if "starter" in t:
        return "starter"
    if "pack" in t:
        return "pack"
    return None


class Matcher:
    """Maps shop listings to (product_id, subtype)."""

    def __init__(self, products, sets):
        # products: rows with product_id, group_id, name, number, is_sealed
        self.by_number, self.by_base = {}, {}
        self.sealed = {}  # group_id -> {kind: [(name, product_id)]}
        for p in products:
            if p["is_sealed"]:
                kind = sealed_kind(p["name"] or "")
                if kind:
                    self.sealed.setdefault(p["group_id"], {}).setdefault(kind, []).append(
                        (p["name"], p["product_id"]))
            elif p["number"]:
                num = p["number"].upper()
                self.by_number.setdefault(num, []).append(p)
                self.by_base.setdefault(base_number(num), []).append(p)
        # Each set can be named several ways: "Dreamlike Oceans", "Opus 28",
        # "Opus XXVIII". Longest names first so "Opus XIV" beats "Opus I".
        names = []
        for s in sets:
            aliases = {norm(s["name"])}
            abbr = (s.get("abbreviation") or "").strip().upper()
            m = re.match(r"^(?:OP)?(\d+)$", abbr)
            special = re.search(r"starter|deck|champion|collection|promo", s["name"] or "", re.I)
            if m and not special:
                n = int(m.group(1))
                aliases |= {"opus %d" % n, "opus " + roman(n).lower()}
            names += [(a, s["group_id"]) for a in aliases if a]
        self.sets = sorted(names, key=lambda s: -len(s[0]))

    def match(self, item):
        text = item["text"]
        if NOT_FFTCG.search(item["title"]):
            return None
        m = NUMBER_RE.search(item["title"]) or NUMBER_RE.search(text)
        if m:
            num = m.group(1).upper()
            cands = self.by_number.get(num) or self.by_base.get(base_number(num)) or []
            if not cands:
                return None
            special = bool(SPECIAL_RE.search(item["title"]))
            best = [c for c in cands if bool(SPECIAL_RE.search(c["name"] or "")) == special] or cands
            best.sort(key=lambda c: len(c["name"] or ""))
            subtype = "Foil" if FOIL_RE.search(text) else "Normal"
            return best[0]["product_id"], subtype
        kind = sealed_kind(item["title"])
        if not kind:
            return None
        title = " " + norm(item["title"]) + " "
        for set_name, gid in self.sets:
            if " " + set_name + " " in title:
                options = self.sealed.get(gid, {}).get(kind)
                if options:
                    options = sorted(options, key=lambda o: len(o[0]))
                    return options[0][1], "Normal"
                return None
        return None


def roman(n):
    out = ""
    for value, letters in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
                           (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
                           (5, "V"), (4, "IV"), (1, "I")):
        while n >= value:
            out += letters
            n -= value
    return out


def base_number(num):
    return re.sub(r"[A-Z]$", "", num)


def best_variant(variants):
    """Pick the Near Mint (or only) price, preferring what's in stock."""
    nm = [v for v in variants if NM_RE.search(v[0] or "")] or variants
    in_stock = [v for v in nm if v[2] and v[1] > 0]
    pool = in_stock or [v for v in nm if v[1] > 0]
    if not pool:
        return None
    v = min(pool, key=lambda v: v[1])
    return v[1], bool(in_stock)


# ------------------------------------------------- any shop page (web search)

PAGE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
LDJSON_RE = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)
META_RE = re.compile(r'<meta[^>]+(?:property|name|itemprop)=["\']([^"\']+)["\'][^>]+content=["\']([^"\']*)["\']', re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


def get_text(url, ctx, limit=3_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": PAGE_UA,
                                               "Accept": "text/html,application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            return resp.read(limit).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in SCRAPER_RETRY:
            body = via_scraper(url, ctx, "text/html,application/json", limit)
            if body is not None:
                return body.decode("utf-8", "replace")
        raise


def _walk(node):
    if isinstance(node, list):
        for n in node:
            yield from _walk(n)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                yield from _walk(node[key])


def parse_price_page(html):
    """Find a product price on any shop page using standard markup.

    Returns dict(title, price, currency, in_stock) or None. Uses schema.org
    JSON-LD (used by Shopify, WooCommerce, BigCommerce and most shop software),
    then falls back to Open Graph / microdata price tags."""
    title_m = TITLE_RE.search(html)
    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""
    if "crystalcommerce" in html.lower():
        found = parse_crystal_commerce(html)
        if found:
            return found
    for block in LDJSON_RE.findall(html):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for node in _walk(data):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" not in types:
                continue
            offers = node.get("offers")
            offers = offers if isinstance(offers, list) else [offers] if offers else []
            best = None
            for o in _walk(offers):
                price = o.get("price") or o.get("lowPrice")
                try:
                    price = float(str(price).replace(",", ""))
                except (TypeError, ValueError):
                    continue
                if price <= 0:
                    continue
                stock = "instock" in str(o.get("availability", "")).lower().replace("_", "")
                cand = (not stock, price, o.get("priceCurrency"))
                if best is None or cand < best:
                    best = cand
            if best:
                return {"title": node.get("name") or page_title, "price": best[1],
                        "currency": (best[2] or "").upper() or None, "in_stock": not best[0]}
    meta = {k.lower(): v for k, v in META_RE.findall(html)}
    for pk, ck in (("product:price:amount", "product:price:currency"),
                   ("og:price:amount", "og:price:currency"), ("price", "pricecurrency")):
        if meta.get(pk):
            try:
                price = float(meta[pk].replace(",", ""))
            except ValueError:
                continue
            avail = meta.get("product:availability") or meta.get("og:availability") or "instock"
            return {"title": meta.get("og:title") or page_title, "price": price,
                    "currency": (meta.get(ck) or "").upper() or None,
                    "in_stock": "out" not in avail.lower()}
    return None


CC_FORM_RE = re.compile(r'<form[^>]+class="add-to-cart-form"[^>]*>', re.I)
CC_ATTR_RE = re.compile(r'data-(name|price|variant|category)="([^"]*)"', re.I)
CC_PRICE_RE = re.compile(r'class="regular price"[^>]*>([^<]+)<', re.I)
CC_FINISH_RE = re.compile(r'<li class="finish">.*?<a[^>]*>([^<]+)</a>', re.S | re.I)
CURRENCY_SIGNS = (("CAD$", "CAD"), ("C$", "CAD"), ("AUD$", "AUD"), ("A$", "AUD"),
                  ("NZD$", "NZD"), ("US$", "USD"), ("USD", "USD"), ("CAD", "CAD"),
                  ("€", "EUR"), ("EUR", "EUR"), ("£", "GBP"), ("GBP", "GBP"),
                  ("HK$", "HKD"), ("S$", "SGD"), ("¥", "JPY"), ("$", None))


def split_price(text):
    """'CAD$ 0.35' -> (0.35, 'CAD'). Currency is None for a bare '$'."""
    text = unescape_html(text or "").strip()
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", text)
    if not m:
        return None, None
    price = float(m.group(1).replace(",", ""))
    for sign, code in CURRENCY_SIGNS:
        if sign in text:
            return price, code
    return price, None


def unescape_html(s):
    import html as _html
    return _html.unescape(s)


def parse_crystal_commerce(html):
    """Crystal Commerce product page: read the main product only (the page
    also lists related products further down)."""
    start = html.find("single-product")
    end = html.find("</article>", start)
    if start < 0:
        return None
    main = html[start:end if end > 0 else len(html)]
    name_m = re.search(r'<h1[^>]*class="title"[^>]*>(.*?)</h1>', main, re.S)
    name = unescape_html(re.sub(r"<[^>]+>|\s+", " ", name_m.group(1)).strip()) if name_m else ""
    finish = CC_FINISH_RE.search(main)
    if finish and "regular" not in finish.group(1).lower() and finish.group(1).lower() not in name.lower():
        name += " (%s)" % unescape_html(finish.group(1).strip())
    offers = []
    for form in CC_FORM_RE.findall(main):
        attrs = {k.lower(): unescape_html(v) for k, v in CC_ATTR_RE.findall(form)}
        price, cur = split_price(attrs.get("price"))
        if price:
            nm = bool(re.search(r"near\s*mint|nm", attrs.get("variant", ""), re.I))
            offers.append((not nm, price, cur))
    in_stock = bool(offers) and 'stock-indicator in-stock' in main
    if not offers:  # sold out: no add-to-cart buttons, but a price may still show
        m = CC_PRICE_RE.search(main)
        if m:
            price, cur = split_price(m.group(1))
            if price:
                offers.append((False, price, cur))
    if not offers:
        return None
    _, price, cur = min(offers)
    return {"title": name, "price": price, "currency": cur, "in_stock": in_stock}


SKIP_DOMAINS = ("ebay.", "tcgplayer.com", "cardmarket.com", "wikipedia.org", "reddit.com",
                "youtube.com", "facebook.com", "instagram.com", "pinterest.", "x.com",
                "twitter.com", "fandom.com", "square-enix", "tiktok.com", "amazon.",
                "pricecharting.com", "carousell.", "mercadolibre.", "fftcg.boards.net")


def brave_search(query, key, ctx, count=20):
    url = "https://api.search.brave.com/res/v1/web/search?count=%d&q=%s" % (
        count, urllib.parse.quote(query))
    req = urllib.request.Request(url, headers={"X-Subscription-Token": key,
                                               "Accept": "application/json",
                                               "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 422):
            raise RuntimeError("the Brave Search key was not accepted. Check it in the Shops tab.")
        if e.code == 429:
            raise RuntimeError("the Brave Search monthly allowance is used up, or too many "
                               "searches at once. Try again later.")
        raise
    out = []
    for r in (data.get("web") or {}).get("results") or []:
        link = r.get("url") or ""
        host = urllib.parse.urlparse(link).netloc.lower()
        if not host or any(d in host for d in SKIP_DOMAINS):
            continue
        out.append({"url": link, "host": host, "title": r.get("title") or ""})
    return out


def read_any_page(url, ctx):
    """Price from any shop product page, or None."""
    html = get_text(url, ctx)
    found = parse_price_page(html)
    if found and not found.get("currency"):
        # Shopify pages sometimes omit currency in markup; ask the shop.
        try:
            base, _ = normalize_url(url)
            found["currency"] = (get_json(base + "/meta.json", ctx, tries=1).get("currency")
                                 or "").upper() or None
        except Exception:
            pass
    return found


# ------------------------------------------ ask a shop directly (live search)

_currency_cache = {}


def shop_currency(base, ctx):
    if base not in _currency_cache:
        try:
            meta = get_json(base + "/meta.json", ctx, tries=1)
            _currency_cache[base] = (meta.get("currency") or "").upper() or None \
                if isinstance(meta, dict) else None
        except Exception:
            _currency_cache[base] = None
    return _currency_cache[base]


def _to_price(v):
    if v is None:
        return None
    if isinstance(v, int):  # some Shopify endpoints give cents
        return v / 100.0
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def search_shop(base, query, ctx):
    """Use a shop's own search to find a card. Returns (platform, [items]) where
    items are dicts with title, url, price, currency, in_stock. Raises if the
    shop can't be searched this way."""
    q = urllib.parse.quote(query)
    # Shopify predictive search
    try:
        data = get_json("%s/search/suggest.json?q=%s&resources[type]=product"
                        "&resources[limit]=10" % (base, q), ctx, tries=1)
        prods = ((data.get("resources") or {}).get("results") or {}).get("products")
        if prods is not None:
            cur = shop_currency(base, ctx)
            out = []
            for p in prods:
                price = _to_price(p.get("price") or p.get("price_min"))
                if not price:
                    continue
                link = p.get("url") or ""
                link = urllib.parse.urljoin(base + "/", link.split("?")[0])
                out.append({"title": p.get("title") or "", "url": link, "price": price,
                            "currency": cur, "in_stock": bool(p.get("available"))})
            return "Shopify", out
    except Exception:
        pass
    # WooCommerce Store API
    data = get_json("%s/wp-json/wc/store/v1/products?search=%s&per_page=10" % (base, q),
                    ctx, tries=1)
    out = []
    for p in data if isinstance(data, list) else []:
        pr = p.get("prices") or {}
        minor = int(pr.get("currency_minor_unit") or 2)
        price = float(pr.get("price") or 0) / (10 ** minor)
        if price:
            out.append({"title": p.get("name") or "", "url": p.get("permalink") or base,
                        "price": price, "currency": (pr.get("currency_code") or "").upper() or None,
                        "in_stock": bool(p.get("is_in_stock"))})
    return "WooCommerce", out


# ------------------------------------------- Crystal Commerce (live search only)



class CrystalCommerceShop(Exception):
    """Raised by read_shop: this shop is only checked during live search."""


def is_crystal_commerce(base, ctx):
    try:
        return "crystalcommerce" in get_text(base + "/", ctx, limit=200_000).lower()
    except Exception:
        return False


def parse_cc_list(html, base):
    """Product tiles on a Crystal Commerce search or category page."""
    out = []
    for block in html.split('<li class="product"')[1:]:
        block = block.split("</li>", 1)[0] if "</li>" in block else block
        name_m = re.search(r'<h4[^>]*class="name[^"]*"[^>]*title="([^"]*)"', block) or \
            re.search(r'<h4[^>]*class="name[^"]*"[^>]*>([^<]*)<', block)
        link_m = re.search(r'href="(/catalog/[^"]+)"', block)
        if not name_m or not link_m:
            continue
        offers = []
        for form in CC_FORM_RE.findall(block):
            attrs = {k.lower(): unescape_html(v) for k, v in CC_ATTR_RE.findall(form)}
            price, cur = split_price(attrs.get("price"))
            if price:
                offers.append((price, cur))
        in_stock = bool(offers) and "in-stock" in block
        if not offers:
            m = CC_PRICE_RE.search(block)
            price, cur = split_price(m.group(1)) if m else (None, None)
            if price:
                offers.append((price, cur))
        if not offers:
            continue
        price, cur = min(offers)
        out.append({"title": unescape_html(name_m.group(1)).strip(),
                    "url": base + unescape_html(link_m.group(1)),
                    "price": price, "currency": cur, "in_stock": in_stock})
    return out


def search_crystal_commerce(base, query, ctx):
    url = "%s/products/search?q=%s&c=1" % (base, urllib.parse.quote(query))
    try:
        html = get_text(url, ctx)
    except urllib.error.HTTPError as e:
        raise RuntimeError("HTTP %d" % e.code)
    return parse_cc_list(html, base)
