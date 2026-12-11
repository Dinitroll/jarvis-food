"""«Цены» — prices of Osher Ad and Hazi Hinam (Israeli price-transparency law)
plus manually entered prices (e.g. Mania), served over a small JSON API.

Standard library only, so the add-on image stays tiny on a Raspberry Pi.
"""

import datetime
import ftplib
import gzip
import html
import html.parser
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
import traceback
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ha import HAClient
from recipes import RecipeBook
import vocab
import sources
from pantry import Pantry, fmt_amount
from planner import Planner, menu_start, MEAL_NAMES, product_name
import random
import socket

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "prices.db")
OPTIONS_PATH = os.path.join(DATA_DIR, "options.json")
PORT = int(os.environ.get("PORT", "8099"))
UA = "Mozilla/5.0 (X11; Linux aarch64) JarvisFood/0.1"

os.environ.setdefault("TZ", "Asia/Jerusalem")
if hasattr(time, "tzset"):
    time.tzset()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("prices")

CHAIN_NAMES = {cid: info[0] for cid, info in sources.CHAINS.items()}
# Store icons: the chains' own site icons, fetched at run time for display only.
CHAIN_SITES = {cid: info[1] for cid, info in sources.CHAINS.items()}
CHAIN_SITES["mania"] = os.environ.get("MANIA_SITE", "")
CHAIN_BY_NAME = {name: cid for cid, name in CHAIN_NAMES.items()}
CHAIN_BY_NAME["Мания"] = "mania"


def enabled_chains():
    chains = meta_get("chains_enabled", None)
    if chains is None:
        chains = list(sources.DEFAULT_ENABLED)
    return [c for c in chains if c in sources.CHAINS]


def chain_logo(chain):
    site = CHAIN_SITES.get(chain)
    path = os.path.join(DATA_DIR, "logos", chain + ".png")
    if os.path.exists(path):
        return path
    if not site:
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        data = http_get(f"https://www.google.com/s2/favicons?domain={site}&sz=64", timeout=20)
    except Exception:  # pylint: disable=broad-except
        return None
    if len(data) < 200:
        return None
    with open(path, "wb") as fh:
        fh.write(data)
    return path

DEFAULT_OPTIONS = {
    "cities": [],
    "osherad_store_ids": [],
    "hazihinam_store_ids": [],
    "refresh_hour": 3,
}


def load_options():
    opts = dict(DEFAULT_OPTIONS)
    try:
        with open(OPTIONS_PATH, encoding="utf-8") as fh:
            opts.update(json.load(fh))
    except FileNotFoundError:
        pass
    return opts


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

_db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS stores (
                chain TEXT, store_id TEXT, name TEXT, city TEXT, address TEXT,
                selected INTEGER DEFAULT 0, items INTEGER DEFAULT 0,
                file TEXT, updated TEXT,
                PRIMARY KEY (chain, store_id));
            CREATE TABLE IF NOT EXISTS items (
                chain TEXT, store_id TEXT, code TEXT, name TEXT, manufacturer TEXT,
                price REAL, unit_price REAL, unit TEXT, qty TEXT, weighted INTEGER,
                PRIMARY KEY (chain, store_id, code));
            CREATE INDEX IF NOT EXISTS items_code ON items(code);
            CREATE TABLE IF NOT EXISTS manual (
                id INTEGER PRIMARY KEY AUTOINCREMENT, store TEXT, name TEXT,
                price REAL, unit TEXT, updated TEXT);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT, summary TEXT, description TEXT,
                bought_at TEXT, archived_at TEXT);
            """
        )


def meta_get(key, default=None):
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def meta_set(key, value):
    with _db_lock, db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# File decoding and XML parsing (chains differ: gzip / zip / utf-16 / case)
# --------------------------------------------------------------------------


def unpack(raw):
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    elif raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            raw = zf.read(zf.namelist()[0])
    return raw


def to_text(raw):
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", errors="replace")
    head = raw[:200].decode("ascii", "ignore").lower()
    match = re.search(r"encoding=[\"']([\w-]+)", head)
    enc = match.group(1) if match else "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def parse_xml(raw):
    text = to_text(unpack(raw))
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    return ET.fromstring(text)


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def records(root, required):
    """Yield {lowercased_child_tag: text} for every element that has all
    the required child tags. Works whatever the nesting and tag case."""
    for el in root.iter():
        kids = {}
        for child in el:
            kids[_local(child.tag)] = (child.text or "").strip()
        if all(key in kids for key in required):
            yield kids


def norm_id(value):
    value = (value or "").strip()
    return str(int(value)) if value.isdigit() else value


def to_float(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


FILE_RE = re.compile(r"(?i)^(pricefull|price|promofull|promo|storesfull|stores?)(\d{13})(.*)$")


def file_info(name):
    """('pricefull' | 'price' | 'stores' | ..., store_id or None, timestamp)."""
    base = os.path.basename(name).split(".")[0]
    match = FILE_RE.match(base)
    if not match:
        return None
    kind = match.group(1).lower()
    if kind.startswith("store"):
        kind = "stores"
    groups = [g for g in re.split(r"[-_]", match.group(3)) if g.isdigit()]
    # Chain-[SubChain]-Store-YYYYMMDD-HHMMSS (or a single 12/14-digit stamp):
    # short groups are subchain/store ids (store is the last), long ones the time.
    short = [g for g in groups if len(g) <= 4]
    store = norm_id(short[-1]) if short else None
    stamp = "".join(g for g in groups if len(g) > 4)
    return kind, store, stamp


# Israeli CBS locality codes, used by chains that write City as a number.
CITY_CODES = {
    "ראשון לציון": "8300", "חולון": "6600", "בת ים": "6200", "תל אביב": "5000",
    "רמת גן": "8600", "גבעתיים": "6300", "נס ציונה": "7200", "רחובות": "8400",
    "יבנה": "2660", "אשדוד": "70", "פתח תקווה": "7900", "באר יעקב": "2530",
    "ירושלים": "3000", "חיפה": "4000", "באר שבע": "9000", "נתניה": "7400",
    "ראש העין": "2640", "לוד": "7000", "רמלה": "8500", "אור יהודה": "2400",
}


# --------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------


def http_get(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _strip_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


# --------------------------------------------------------------------------
# Refresh
# --------------------------------------------------------------------------

_refresh_lock = threading.Lock()
_state = {"running": False, "step": "", "started": None}


def newest(entries, kind, store=None):
    best = None
    for entry in entries:
        info = file_info(entry["name"])
        if not info or info[0] != kind:
            continue
        if store is not None and info[1] != store:
            continue
        if best is None or info[2] > best[0]:
            best = (info[2], entry)
    return best[1] if best else None


def update_stores(chain, root):
    rows = []
    for rec in records(root, ["storeid"]):
        if not ("storename" in rec or "city" in rec or "address" in rec):
            continue
        rows.append(
            (chain, norm_id(rec.get("storeid")), rec.get("storename", ""), rec.get("city", ""), rec.get("address", ""))
        )
    with _db_lock, db() as conn:
        conn.executemany(
            """INSERT INTO stores(chain, store_id, name, city, address) VALUES (?,?,?,?,?)
               ON CONFLICT(chain, store_id) DO UPDATE SET
               name=excluded.name, city=excluded.city, address=excluded.address""",
            rows,
        )
    return len(rows)


def city_matches(city, city_field, hay):
    """A store's City may be a CBS code or a name; a street can carry a city
    name too, so a numeric City is compared by code only."""
    if city_field.isdigit():
        return city_field in (CITY_CODES.get(city), norm_id(city))
    return city in hay


def select_stores(chain, opts):
    explicit = [norm_id(s) for s in opts.get(f"{chain}_store_ids") or []]
    cities = [c.strip() for c in opts.get("cities") or [] if c.strip()]
    with _db_lock, db() as conn:
        conn.execute("UPDATE stores SET selected=0 WHERE chain=?", (chain,))
        stores = conn.execute("SELECT * FROM stores WHERE chain=?", (chain,)).fetchall()
        chosen = []
        for store in stores:
            hay = " ".join([store["city"] or "", store["address"] or "", store["name"] or ""])
            city_field = norm_id(store["city"] or "")
            if explicit:
                ok = store["store_id"] in explicit
            else:
                ok = any(city_matches(city, city_field, hay) for city in cities)
            if ok:
                chosen.append(store["store_id"])
        conn.executemany(
            "UPDATE stores SET selected=1 WHERE chain=? AND store_id=?", [(chain, s) for s in chosen]
        )
    return chosen


def load_prices(chain, store_id, entry, raw):
    root = parse_xml(raw)
    rows = []
    for rec in records(root, ["itemcode", "itemprice"]):
        price = to_float(rec.get("itemprice"))
        if price is None:
            continue
        rows.append(
            (
                chain,
                store_id,
                rec.get("itemcode", ""),
                rec.get("itemname") or rec.get("itemnm") or "",
                rec.get("manufacturername") or rec.get("manufacturename") or "",
                price,
                to_float(rec.get("unitofmeasureprice")),
                rec.get("unitofmeasure", ""),
                rec.get("quantity", ""),
                1 if rec.get("bisweighted", "0") in ("1", "true", "True") else 0,
            )
        )
    with _db_lock, db() as conn:
        conn.execute("DELETE FROM items WHERE chain=? AND store_id=?", (chain, store_id))
        conn.executemany("INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute(
            "UPDATE stores SET items=?, file=?, updated=? WHERE chain=? AND store_id=?",
            (len(rows), entry["name"], now_iso(), chain, store_id),
        )
    return len(rows)


def refresh_chain(chain, opts, report):
    _state["step"] = f"{chain}: список файлов"
    source = sources.CHAINS[chain][2]()
    entries = source.list_files()
    report["files_listed"] = len(entries)
    meta_set(f"files_{chain}", [e["name"] for e in entries])

    stores_entry = newest(entries, "stores")
    if stores_entry:
        _state["step"] = f"{chain}: магазины"
        report["stores_file"] = stores_entry["name"]
        report["stores_found"] = update_stores(chain, parse_xml(source.fetch(stores_entry)))
    else:
        report["warning"] = "файл магазинов не найден"

    chosen = select_stores(chain, opts)
    report["selected"] = chosen
    if not chosen:
        report["warning"] = (
            "ни один магазин не подошёл под города; смотри /api/stores?all=1 "
            "и укажи номера магазинов в настройках приложения"
        )
    for store_id in chosen:
        store_entries = entries
        if hasattr(source, "files_for_store"):
            _state["step"] = f"{chain}: файлы магазина {store_id}"
            store_entries = source.files_for_store(store_id)
        entry = newest(store_entries, "pricefull", store_id)
        if not entry:
            report.setdefault("missing_price_files", []).append(store_id)
            continue
        _state["step"] = f"{chain}: магазин {store_id}"
        count = load_prices(chain, store_id, entry, source.fetch(entry))
        report.setdefault("loaded", {})[store_id] = count
        log.info("%s store %s: %d items from %s", chain, store_id, count, entry["name"])


def refresh(only=None):
    if not _refresh_lock.acquire(blocking=False):
        return False
    _state.update(running=True, started=now_iso(), step="")
    try:
        opts = load_options()
        previous = (meta_get("last_refresh", {}) or {}).get("chains", {}) if only else {}
        result = {c: r for c, r in previous.items() if c in enabled_chains()}
        for chain in (only or enabled_chains()):
            report = {}
            try:
                refresh_chain(chain, opts, report)
            except Exception as exc:  # pylint: disable=broad-except
                log.error("%s failed: %s", chain, exc)
                report["error"] = f"{type(exc).__name__}: {exc}"
                report["trace"] = traceback.format_exc()[-1500:]
            result[chain] = report
        meta_set("last_refresh", {"finished": now_iso(), "chains": result})
        if PLANNER:
            PLANNER.reset_caches()
        if not only and all("error" not in r for r in result.values()):
            meta_set("last_ok", now_iso())
    finally:
        _state.update(running=False, step="")
        _refresh_lock.release()
    return True


def scheduler():
    time.sleep(5)
    while True:
        try:
            opts = load_options()
            last = meta_get("last_refresh", {}) or {}
            last_ok = meta_get("last_ok")
            finished = last.get("finished")
            now = datetime.datetime.now()
            due = finished is None
            if finished:
                age = now - datetime.datetime.fromisoformat(finished)
                if now.hour == int(opts.get("refresh_hour", 3)) and age > datetime.timedelta(hours=12):
                    due = True
                if last_ok is None and age > datetime.timedelta(hours=2):
                    due = True  # retry failed first loads every 2 hours
                if age > datetime.timedelta(hours=30):
                    due = True
            if due:
                log.info("Starting price refresh")
                refresh()
                log.info("Price refresh done")
        except Exception:  # pylint: disable=broad-except
            log.exception("scheduler error")
        time.sleep(600)


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------



# Russian words people say -> Hebrew words in chain item names.
RU_PHRASES = {
    "сливочное масло": "חמאה", "масло сливочное": "חמאה",
    "подсолнечное масло": "שמן חמניות", "оливковое масло": "שמן זית",
    "куриное филе": "חזה עוף", "филе курицы": "חזה עוף", "куриная грудка": "חזה עוף",
    "куриные бедра": "ירכיים עוף", "томатная паста": "רסק עגבניות",
    "овсяные хлопья": "שיבולת שועל", "сметана": "שמנת חמוצה", "сливки": "שמנת מתוקה",
}
RU_WORDS = {
    "куриц": "עוף", "курин": "עוף", "курочк": "עוף", "цыпл": "עוף", "филе": "חזה",
    "грудк": "חזה", "бедр": "ירכיים", "крыл": "כנפיים", "индейк": "הודו",
    "говяд": "בקר", "говяж": "בקר", "телят": "עגל", "фарш": "טחון", "свин": "חזיר", "печен": "כבד",
    "рыб": "דג", "лосос": "סלמון", "тунец": "טונה", "тунц": "טונה", "селед": "הרינג",
    "молок": "חלב", "кефир": "קפיר", "йогурт": "יוגורט", "творог": "קוטג",
    "сыр": "גבינה", "яйц": "ביצים", "хлеб": "לחם", "батон": "לחם", "лаваш": "לאפה",
    "рис": "אורז", "гречк": "כוסמת", "макарон": "פסטה", "спагетт": "ספגטי",
    "мук": "קמח", "сахар": "סוכר", "соль": "מלח", "картош": "תפוח אדמה",
    "картоф": "תפוח אדמה", "лук": "בצל", "морков": "גזר", "свекл": "סלק",
    "капуст": "כרוב", "помидор": "עגבני", "томат": "עגבני", "огур": "מלפפון",
    "перец": "פלפל", "перц": "פלפל", "чеснок": "שום", "кабач": "קישוא",
    "баклажан": "חציל", "яблок": "תפוח", "банан": "בננה", "апельсин": "תפוז",
    "лимон": "לימון", "горох": "אפונה", "фасол": "שעועית", "чечевиц": "עדשים",
    "овсян": "שיבולת שועל", "кофе": "קפה", "чай": "תה", "гриб": "פטריות",
    "шампиньон": "פטריות", "укроп": "שמיר", "петруш": "פטרוזיליה", "кинз": "כוסברה",
    "майонез": "מיונז", "кетчуп": "קטשופ", "масл": "שמן", "сметан": "שמנת חמוצה",
    "сливк": "שמנת מתוקה", "кукуруз": "תירס", "консерв": "שימורי", "мед": "דבש",
    "шоколад": "שוקולד", "печень": "עוגיות", "сок": "מיץ", "вод": "מים",
}
_CYR = re.compile(r"[а-яё]", re.I)


def ru_to_he(query):
    """Translate a Russian food query word by word. Returns (hebrew, unknown)."""
    text = query.lower().replace("ё", "е").strip()
    text = re.sub(r"(?:номер|номеро?к|№|нр\.?)\s*(\d+)", r"מס \1", text)
    exact = vocab.NORM.get(text)
    if exact:
        return exact, []
    cyr = " ".join(w for w in text.split() if _CYR.search(w))
    whole = vocab.lookup(cyr) if cyr else None
    if whole:
        extra = [w for w in text.split() if not _CYR.search(w)]
        return " ".join([whole] + extra), []
    for phrase, he in RU_PHRASES.items():
        if phrase.replace("ё", "е") in text:
            text = text.replace(phrase.replace("ё", "е"), " " + he + " ")
    out, unknown = [], []
    keys = sorted(RU_WORDS, key=len, reverse=True)
    for word in text.split():
        if not _CYR.search(word):
            out.append(word)
            continue
        he = next((RU_WORDS[k] for k in keys if word.startswith(k)), None)
        if he:
            out.append(he)
        else:
            unknown.append(word)
    return " ".join(out), unknown


def search(query, limit=15, manual_query=None):
    words = [w for w in re.split(r"\s+", query.strip()) if w]
    if not words:
        return []
    cond = " AND ".join(["i.name LIKE ?"] * len(words))
    params = [f"%{w}%" for w in words]
    with db() as conn:
        rows = conn.execute(
            f"""SELECT i.*, s.name AS store_name, s.city AS store_city
                FROM items i JOIN stores s ON s.chain=i.chain AND s.store_id=i.store_id
                WHERE s.selected=1 AND {cond}
                ORDER BY i.price LIMIT 8000""",
            params,
        ).fetchall()
        # SQLite LIKE ignores case only for ASCII, so match Cyrillic in Python.
        mwords = [w.casefold().replace("ё", "е") for w in re.split(r"\s+", (manual_query or query).strip()) if w]
        manual = [
            r for r in conn.execute("SELECT * FROM manual").fetchall()
            if all(w in r["name"].casefold().replace("ё", "е") for w in mwords)
        ]

    products = {}
    for row in rows:
        prod = products.setdefault(
            row["code"],
            {
                "code": row["code"],
                "name": row["name"],
                "manufacturer": row["manufacturer"],
                "quantity": row["qty"],
                "unit": row["unit"],
                "weighted": bool(row["weighted"]),
                "offers": [],
            },
        )
        for key, col in (("manufacturer", "manufacturer"), ("quantity", "qty"), ("unit", "unit")):
            if not prod[key] and row[col]:
                prod[key] = row[col]
        prod["offers"].append(
            {
                "chain": CHAIN_NAMES.get(row["chain"], row["chain"]),
                "store": row["store_name"],
                "price": row["price"],
                "unit_price": row["unit_price"],
            }
        )
    result = list(products.values())
    for prod in result:
        prod["offers"].sort(key=lambda o: o["price"])
        prod["best_price"] = prod["offers"][0]["price"]
    for row in manual:
        result.append(
            {
                "code": f"manual-{row['id']}",
                "name": row["name"],
                "unit": row["unit"],
                "manual": True,
                "best_price": row["price"],
                "offers": [{"chain": row["store"], "store": row["store"], "price": row["price"], "updated": row["updated"]}],
            }
        )
    qtok = tokens(query)
    for prod in result:
        if prod.get("manual"):
            prod["match"] = 2
            continue
        rel = relevance(qtok, prod["name"])
        prod["match"] = rel - (1 if rel and demoted(qtok, prod["name"]) else 0)
    result = [p for p in result if p["match"] > 0]
    # exact matches first; inside a group fresh/weighted goods first, then by price
    for prod in result:
        prod["starts"] = prod.get("manual") or starts_with_query(qtok, prod["name"])
    # exact matches first; then names that start with the asked word (חלב 3% before שוקו חלב);
    # fresh goods by weight before packed ones only for cuts like "בקר מס 3"; then price
    result.sort(key=lambda p: (-p["match"], not p["starts"], not p.get("weighted"), p["best_price"]))
    return result[:limit]



# ---- relevance: whole-word matching for Hebrew item names ----
HE_PREFIXES = "והבלמשכ"
_TOKEN_RE = re.compile(r"[\w%]+", re.U)
# Things that contain a food word but are not that food.
DEMOTE_WORDS = ("בטעם", "צמחי", "צמחיים", "לכלב", "לכלבים", "לחתול", "לחתולים", "דוגלי", "מיאו", "פרמיו",
                "ויסקס", "פריסקיז", "פדיגרי", "ציר", "אבקת מרק", "סויה")


def tokens(text):
    return [t for t in _TOKEN_RE.findall((text or "").replace("'", "").replace('"', "").lower()) if t]


PLURAL_ENDINGS = ("ים", "ות", "יות")


def word_matches(token, word, construct=False):
    """Whole-word match with Hebrew one-letter prefixes (ו/ה/ב/ל/מ/ש/כ) and plural
    endings only — so חלב finds חלב but not חלבה (halva) or חלבי (dairy)."""
    if token.isdigit() or word.isdigit():
        return token == word
    for w in (word, word[1:] if len(word) > len(token) and word[0] in HE_PREFIXES else None):
        if not w:
            continue
        if w == token:
            return True
        if w.startswith(token) and len(token) >= 3:
            rest = w[len(token):]
            if rest in PLURAL_ENDINGS or (construct and rest == "י"):
                return True
        # עגבני (stem in the dictionary) -> עגבניות
        if token.endswith("י") and w.startswith(token) and w[len(token):] in ("ות", "ה", "ם"):
            return True
    return False


def name_has(token, words, construct=False):
    return any(word_matches(token, w, construct) for w in words)


def relevance(query_tokens, name):
    """2 = every query word is a whole word in the name, 1 = the main word is, 0 = no."""
    words = tokens(name)
    hits = [name_has(t, words, construct=i < len(query_tokens) - 1) for i, t in enumerate(query_tokens)]
    if all(hits):
        return 2
    main = [t for t in query_tokens if not t.isdigit() and t not in ("מס",)]
    if main and name_has(main[0], words):
        return 1
    return 0


def starts_with_query(query_tokens, name):
    """The product *is* the thing asked for: its name starts with the main query word."""
    words = tokens(name)
    main = [t for t in query_tokens if not t.isdigit() and t != "מס"]
    return bool(words and main and word_matches(main[0], words[0], construct=True))


def demoted(query_tokens, name):
    words = tokens(name)
    return any(d in (name or "") and not any(d.startswith(t) for t in query_tokens) for d in DEMOTE_WORDS) \
        or any(w in ("לכלבים", "לחתולים") for w in words)


DEFAULT_SETTINGS = {
    "budget": 800,
    "shopping_day": 5,
    "shopping_time": "утро",
    "adults": 2,
    "kids": 0,
    "meals": {"0": ["lunch", "dinner"], "1": ["lunch", "dinner"], "2": ["lunch", "dinner"],
              "3": ["breakfast", "lunch", "dinner"], "4": ["breakfast", "lunch", "dinner"],
              "5": ["breakfast", "lunch", "dinner"], "6": ["breakfast", "lunch", "dinner"]},
    "cook_for_two_days": True,
    "lunch_from_leftovers": True,
    "max_cook_minutes": 40,
    "dislikes": [],
    "equipment": ["плита", "духовка"],
    "use_mania_for_meat": True,
    "plan_auto": True,
    "plan_days_before": 1,
    "plan_hour": 19,
    "notify_targets": [],
}


def get_settings():
    saved = meta_get("settings", {}) or {}
    return {**DEFAULT_SETTINGS, **saved}


def find(query, limit=20):
    """Search for the UI: accepts Russian or Hebrew. Returns exact matches and,
    separately, related goods (same main word, e.g. other beef products)."""
    he, unknown = (ru_to_he(query) if _CYR.search(query) else (query, []))
    if not he and query.strip():
        found = search(query, 200, manual_query=query)
    else:
        found = search(he, 400, manual_query=query) if he else []
    exact = [p for p in found if p["match"] >= 2]
    related = [p for p in found if p["match"] < 2]
    # Related goods: everything with the main word (e.g. all beef), not only those that also have "3".
    qtok = tokens(he)
    main = [t for t in qtok if not t.isdigit() and t != "מס"]
    if he and len(qtok) > 1 and main:
        seen = {p["code"] for p in exact} | {p["code"] for p in related}
        for prod in search(main[0], 400):
            if prod["code"] in seen or prod.get("manual"):
                continue
            rel = relevance(qtok, prod["name"])
            if rel >= 1 and not demoted(qtok, prod["name"]):
                prod["match"] = 1
                related.append(prod)
        related.sort(key=lambda p: (not starts_with_query(qtok, p["name"]), not p.get("weighted"), p["best_price"]))
    main_word = next((w for w in query.split() if _CYR.search(w)), None) or (he.split()[0] if he else query)
    return {"query": query, "hebrew": he, "unknown": unknown, "results": exact[:limit],
            "related": related[:40], "related_total": len(related), "main_word": main_word}


def chains_info():
    enabled = enabled_chains()
    report = (meta_get("last_refresh", {}) or {}).get("chains", {})
    with db() as conn:
        rows = conn.execute("SELECT chain, name, address, city, items FROM stores WHERE selected=1").fetchall()
    stores = {}
    for r in rows:
        stores.setdefault(r["chain"], []).append({"name": r["name"], "address": r["address"], "items": r["items"]})
    out = []
    for cid, (name, _site, _f) in sources.CHAINS.items():
        rep = report.get(cid, {})
        out.append({"id": cid, "name": name, "enabled": cid in enabled, "stores": stores.get(cid, []),
                    "error": rep.get("error"), "warning": rep.get("warning"),
                    "loading": _state["running"] and _state["step"].startswith(cid)})
    return out


def set_chain(chain, enabled):
    chains = enabled_chains()
    if enabled and chain not in chains:
        chains.append(chain)
    if not enabled:
        chains = [c for c in chains if c != chain]
        with _db_lock, db() as conn:
            conn.execute("UPDATE stores SET selected=0 WHERE chain=?", (chain,))
    meta_set("chains_enabled", chains)
    if enabled:
        threading.Thread(target=_refresh_when_free, args=([chain],), daemon=True).start()


def _refresh_when_free(only):
    for _ in range(120):
        if refresh(only):
            return
        time.sleep(15)


def status():
    with db() as conn:
        stores = [dict(r) for r in conn.execute("SELECT * FROM stores WHERE selected=1 ORDER BY chain, store_id")]
        total = conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"]
        manual = conn.execute("SELECT COUNT(*) AS n FROM manual").fetchone()["n"]
    return {
        "running": _state["running"],
        "step": _state["step"],
        "items_total": total,
        "manual_prices": manual,
        "selected_stores": stores,
        "last_ok": meta_get("last_ok"),
        "last_refresh": meta_get("last_refresh"),
        "options": load_options(),
    }


def manual_set(name, price, unit="кг", store="Мания"):
    name, store, unit = name.strip(), (store or "Мания").strip(), (unit or "кг").strip()
    price = to_float(price)
    if not name or price is None:
        raise ValueError("нужны name и price")
    with _db_lock, db() as conn:
        existing = conn.execute("SELECT id FROM manual WHERE store=? AND name=?", (store, name)).fetchone()
        if existing:
            conn.execute("UPDATE manual SET price=?, unit=?, updated=? WHERE id=?",
                         (price, unit, now_iso(), existing["id"]))
        else:
            conn.execute("INSERT INTO manual(store, name, price, unit, updated) VALUES (?,?,?,?,?)",
                         (store, name, price, unit, now_iso()))
    return {"ok": True, "store": store, "name": name, "price": price, "unit": unit}


# --------------------------------------------------------------------------
# Recipes, shopping list (Home Assistant todo) and Jarvis requests
# --------------------------------------------------------------------------

BOOK = None
HA = None
PANTRY = None
PLANNER = None
MEDIA_DIR = os.environ.get("MEDIA_DIR", "/media")
SHOP_ENTITY = os.environ.get("SHOP_ENTITY", "todo.shopping_list")
STAPLES = {"соль", "масло", "специи", "сахар", "сода"}


def best_offer(hebrew):
    if not hebrew:
        return None
    found = search(hebrew, 1)
    if not found:
        return None
    offer = found[0]["offers"][0]
    return {"product": found[0]["name"], "chain": offer["chain"], "price": offer["price"]}


def recipe_full(recipe, with_prices=True):
    from pantry import to_unit, fmt_amount  # pylint: disable=import-outside-toplevel
    out = dict(recipe)
    out["ingredients"] = []
    home = PANTRY.items() if PANTRY else []
    for ing in recipe["ingredients"]:
        item = dict(ing)
        if with_prices and ing.get("group") not in STAPLES:
            item["offer"] = best_offer(ing.get("he"))
        if ing.get("group") in STAPLES:
            item["home"] = "staple"
        else:
            have = [h for h in home if ing.get("group") and ing["group"] in _groups_of(h["name"])]
            if have:
                h = have[0]
                need = to_unit(ing.get("qty"), ing.get("unit"), h.get("unit"), ing.get("group")) if h.get("amount") is not None else None
                item["home"] = "enough" if need is None or h["amount"] >= need * 0.9 else "short"
                item["home_text"] = fmt_amount(h.get("amount"), h.get("unit")) if h.get("amount") is not None else "есть"
            else:
                item["home"] = "missing"
        out["ingredients"].append(item)
    out["photo"] = BOOK.photo_info(recipe["id"])
    return out


def need_ha():
    if HA is None:
        raise ConnectionError("нет связи с Home Assistant")


def shopping_items():
    need_ha()
    resp = HA.call_service("todo", "get_items", {}, {"entity_id": SHOP_ENTITY}, return_response=True)
    return (resp or {}).get(SHOP_ENTITY, {}).get("items", [])


_hint_cache = {"key": None, "hints": {}}


def shopping_repack():
    """Turn 'Сливки — 300 мл' on the list into whole packs: 'Сливки — 2 × 250 мл'."""
    from pantry import parse_amount, fmt_amount  # pylint: disable=import-outside-toplevel
    import math  # pylint: disable=import-outside-toplevel
    notes = meta_get("item_desc", {}) or {}
    changed = []
    for it in shopping_items():
        if it.get("status") == "completed" or " — " not in it["summary"]:
            continue
        title, amount_text = it["summary"].split(" — ", 1)
        if "×" in amount_text:
            continue
        _n, amount, unit = parse_amount(f"{title} {amount_text}")
        if amount is None or unit not in ("кг", "л", "шт"):
            continue
        he = (notes.get(it["summary"]) or {}).get("he") if isinstance(notes.get(it["summary"]), dict) else None
        mine = learned_packs().get(title.strip().lower()) or learned_packs().get((vocab.canonical(title) or "").lower())
        packed = None
        if mine:
            n = max(1, math.ceil(amount / mine["size"] - 0.05)) if mine["unit"] == unit or {mine["unit"], unit} == {"кг", "л"} else 0
            if n:
                label = fmt_amount(mine["size"], mine["unit"])
                packed = {"text": label if n == 1 else f"{n} × {label}"}
        if not packed:
            packed = PLANNER.round_to_packs(amount, unit, he or vocab.lookup(title) or "")
        if not packed or packed["text"] == amount_text:
            continue
        new = f"{title} — {packed['text']}"
        HA.call_service("todo", "update_item", {"item": it["uid"], "rename": new}, {"entity_id": SHOP_ENTITY})
        if it["summary"] in notes:
            notes[new] = notes.pop(it["summary"])
        changed.append(f"{it['summary']} → {packed['text']}")
    meta_set("item_desc", notes)
    return changed


def live_hint(name, he=None, group=None):
    """Cheapest place to buy now, among the stores that are switched on (and own stores)."""
    key = (meta_get("last_ok"), tuple(enabled_chains()), manual_version())
    if _hint_cache["key"] != key:
        _hint_cache.update(key=key, hints={})
    ck = (name, he, group)
    if ck not in _hint_cache["hints"]:
        he = he or vocab.lookup(name)
        entry = {"he": he, "group": group or next(iter(_groups_of(name)), None), "name": name}
        _hint_cache["hints"][ck] = store_hint(entry, get_settings()) if (he or entry["group"]) else ""
    return _hint_cache["hints"][ck]


def _groups_of(name):
    from recipes import parse_have as _ph  # pylint: disable=import-outside-toplevel
    return _ph(name)[0]


def manual_version():
    with db() as conn:
        row = conn.execute("SELECT COUNT(*) AS n, MAX(updated) AS u FROM manual").fetchone()
    return (row["n"], row["u"])


def item_descriptions(items):
    notes = meta_get("item_desc", {}) or {}
    for item in items:
        if item.get("description"):
            continue
        note = notes.get(item["summary"])
        if isinstance(note, str):  # older entries: "Store, от X ₪ · меню: …"
            src = re.search(r"((?:для|меню):.*)$", note)
            note = {"src": src.group(1) if src else ""}
        note = note or {}
        name = item["summary"].split(" — ")[0]
        hint = live_hint(name, note.get("he"), note.get("group")) if item.get("status") != "completed" else ""
        item["description"] = " · ".join(x for x in (hint, note.get("src")) if x)
    return items


def enrich_items(items):
    """Add category (for grouping) and source (recipe / menu) for the UI."""
    item_descriptions(items)
    for item in items:
        item["category"] = vocab.category_of(item["summary"].split(" — ")[0])
        # a product from a recipe or the menu is food even if the dictionary doesn't know it
        if item["category"] == "Другое" and "меню:" in (item.get("description") or "") + "" or \
                item["category"] == "Другое" and "для:" in (item.get("description") or ""):
            item["category"] = "Крупы и бакалея"
        item["group"] = vocab.shop_group(item["category"])
        desc = item.get("description") or ""
        match = re.search(r"(для|меню):\s*(.+)$", desc)
        item["source"] = ("menu" if match.group(1) == "меню" else "recipe") if match else None
        item["source_name"] = match.group(2).strip() if match else None
    return items


def shopping_add(text, description=None, meta=None):
    """Add to the HA list. HA's own shopping list can't hold a description, so the
    item's source (dish) and Hebrew search word are kept here; the store hint is
    worked out fresh each time from the stores that are on now."""
    HA.call_service("todo", "add_item", {"item": text}, {"entity_id": SHOP_ENTITY})
    if description or meta:
        with _shop_lock:
            notes = meta_get("item_desc", {}) or {}
            notes[text] = meta or {"src": description}
            if len(notes) > 500:
                notes = dict(list(notes.items())[-300:])
            meta_set("item_desc", notes)


HISTORY_DAYS = 30
_shop_lock = threading.Lock()


def _done_time(item, seen):
    """When an item was ticked: HA's own 'completed' if it has one, else when we first saw it ticked."""
    stamp = item.get("completed") or seen.get(item["uid"])
    if not stamp:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def archive_items(items, seen):
    """Save ticked items to purchase history, then remove them from the HA list."""
    if not items:
        return 0
    item_descriptions(items)
    now = now_iso()
    with _db_lock, db() as conn:
        conn.executemany(
            "INSERT INTO purchases(summary, description, bought_at, archived_at) VALUES (?,?,?,?)",
            [(i["summary"], i.get("description") or "",
              (_done_time(i, seen) or datetime.datetime.now()).isoformat(timespec="seconds"), now) for i in items],
        )
    HA.call_service("todo", "remove_item", {"item": [i["uid"] for i in items]}, {"entity_id": SHOP_ENTITY})
    return len(items)


def shopping_housekeeping(clear_all_done=False):
    """Remember when items get ticked; move items ticked before today to history;
    drop history older than 30 days."""
    need_ha()
    with _shop_lock:
        items = shopping_items()
        seen = meta_get("done_seen", {}) or {}
        now = datetime.datetime.now()
        done = [i for i in items if i.get("status") == "completed"]
        for item in done:
            seen.setdefault(item["uid"], now.isoformat(timespec="seconds"))
        pantry_from_list(done, items)
        today = now.date()
        to_archive = [i for i in done if clear_all_done or ((_done_time(i, seen) or now).date() < today)]
        archived = archive_items(to_archive, seen)
        live = {i["uid"] for i in items} - {i["uid"] for i in to_archive}
        seen = {uid: ts for uid, ts in seen.items() if uid in live and uid in {i["uid"] for i in done}}
        meta_set("done_seen", seen)
        if PANTRY:
            PANTRY.expire()
        cutoff = (now - datetime.timedelta(days=HISTORY_DAYS)).isoformat(timespec="seconds")
        with _db_lock, db() as conn:
            conn.execute("DELETE FROM purchases WHERE bought_at < ?", (cutoff,))
        return archived


def pantry_from_list(done, items):
    """Ticked shopping items go to the pantry once; unticking takes them back out."""
    if PANTRY is None:
        return
    added = meta_get("pantry_uids", {}) or {}
    changed = False
    for item in done:
        if item["uid"] not in added:
            pid = PANTRY.add(item["summary"], qty=(item["summary"].split(" — ")[1] if " — " in item["summary"] else ""),
                             source="список")
            added[item["uid"]] = pid
            changed = True
    open_uids = {i["uid"] for i in items if i.get("status") != "completed"}
    for uid in [u for u in added if u in open_uids]:
        if added[uid]:
            PANTRY.remove(added[uid])
        added.pop(uid)
        changed = True
    live = {i["uid"] for i in items}
    for uid in [u for u in added if u not in live]:
        added.pop(uid)  # archived to history: keep pantry row, forget the uid
        changed = True
    if changed:
        meta_set("pantry_uids", added)


def week_start(settings):
    """Last shopping day (settings: 0=Sunday … 6=Saturday) up to today."""
    day = int(settings.get("shopping_day", 5))
    py_day = (day - 1) % 7  # Python: Monday=0
    today = datetime.date.today()
    back = (today.weekday() - py_day) % 7
    start = today - datetime.timedelta(days=back)
    return datetime.datetime.combine(start, datetime.time())


def spending():
    settings = get_settings()
    start = week_start(settings)
    rows = PANTRY.spent_since(start)
    return {"since": start.date().isoformat(), "spent": round(sum(r["total"] or 0 for r in rows), 2),
            "budget": settings.get("budget"), "receipts": rows}


RECEIPT_PROMPT = """Это фото кассового чека из израильского магазина. Распознай его.
Ответь ТОЛЬКО JSON без пояснений и без ```:
{"store": "сеть по-русски, если узнаёшь: Ошер Ад, Хаци Хинам, Мания (מעדני מניה), Рами Леви, Шуферсаль, Йохананоф, Тив Таам, Виктори, Карфур, Супер-Фарм; иначе название как на чеке",
 "date": "YYYY-MM-DD или пусто", "total": итог к оплате числом,
 "items": [{"he": "строка товара как на чеке", "ru": "нормальное короткое название по-русски в именительном падеже, например «Молоко 3%», «Куриное филе», «Огурцы»",
            "qty": количество числом, "unit": "шт" или "кг", "price": итоговая сумма строки после скидок числом,
            "unit_price": цена за кг или за штуку числом или null,
            "amount": сколько продукта пришло домой числом, "amount_unit": "кг" | "л" | "шт",
            "size": "объём или вес одной штуки, например «1.5 л», «500 г», или null"}]}
Правила для amount: весовое (овощи, фрукты, мясо на развес) — в кг; молоко, кефир, сливки, масло, соки в пакетах — в литрах
(2 пакета по 1 л = 2 л); вода, газировка, пиво, вино и всё в бутылках и банках — в штуках (amount = число бутылок, size = объём одной);
яйца — в штуках (лоток 12 = 12); хлеб, пита, лаваш — в штуках; фасованные крупы, мука, сахар, творог, сыр, фарш в упаковке — в кг (по весу упаковки).
Не включай в items пакеты, залог за бутылки, строки скидок (вычти скидку из цены товара), итоги, налоги и способ оплаты.
Если строка неразборчива — всё равно добавь её с he и ru="?"."""


def _ai_receipt(stamp, attachment=None, text=None):
    entity = ai_task_entity()
    instructions = RECEIPT_PROMPT
    if text:
        instructions += ("\n\nЧек пришёл ссылкой, вот его данные (названия на иврите). Если у строки указана фасовка по базе цен, "
                         "amount = количество × фасовка (например 2 × 200 мл = 0.4 л):\n" + text[:30000])
    payload = {"task_name": f"receipt {stamp}", "instructions": instructions, "entity_id": entity}
    if attachment:
        payload["attachments"] = [attachment]
    resp = HA.call_service("ai_task", "generate_data", payload, return_response=True, timeout=180)
    data = parse_ai_json((resp or {}).get("data"))
    items = []
    for it in data.get("items") or []:
        ru = (it.get("ru") or "").strip()
        cat = vocab.category_of(ru) if ru and ru != "?" else vocab.category_of(it.get("he") or "")
        items.append({**it, "ru": ru, "category": cat, "food": cat in vocab.FOOD_CATEGORIES or cat == "Другое"})
    result = {"id": stamp, "store": data.get("store") or "", "date": data.get("date") or datetime.date.today().isoformat(),
              "total": to_float(data.get("total")), "items": items}
    result["matches"] = receipt_matches(items, result["date"])
    result["old"] = receipt_is_old(result["date"])
    meta_set("receipt_" + stamp, result)
    return result


def _save_receipt_file(stamp, content, ext):
    folder = os.path.join(MEDIA_DIR, "jarvis_food", "receipts")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"{stamp}.{ext}"), "wb") as fh:
        fh.write(content)
    src = meta_get("receipt_src_" + stamp, {}) or {}
    src["file"] = f"jarvis_food/receipts/{stamp}.{ext}"
    meta_set("receipt_src_" + stamp, src)
    mime = {"jpg": "image/jpeg", "png": "image/png", "pdf": "application/pdf"}[ext]
    return {"media_content_id": f"media-source://media_source/local/jarvis_food/receipts/{stamp}.{ext}",
            "media_content_type": mime}


def recognize_receipt(content, content_type="image/jpeg"):
    need_ha()
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    ext = "pdf" if "pdf" in (content_type or "") or content[:4] == b"%PDF" else "jpg"
    return _ai_receipt(stamp, attachment=_save_receipt_file(stamp, content, ext))


class _TextOfPage(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.links, self._skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        a = dict(attrs)
        for key in ("href", "src", "data"):
            if a.get(key):
                self.links.append(a[key])
        if tag in ("tr", "div", "p", "br", "li", "table"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        if tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip() + " ")


def _http_get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
        "Accept-Language": "he,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return resp.read(), resp.headers.get("Content-Type", ""), resp.geturl()


def recognize_receipt_url(url):
    """A digital receipt sent as a link (SMS from the store): a page, a PDF or a picture."""
    need_ha()
    url = (url or "").strip()
    match = re.search(r"https?://\S+", url)
    if not match:
        raise ValueError("это не ссылка")
    url = match.group(0).rstrip(").,")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    meta_set("receipt_src_" + stamp, {"url": url})
    body, ctype, final = _http_get(url)
    pz = _pairzon_doc(final)
    if pz:
        return _pairzon_receipt(stamp, pz)
    for _hop in range(2):
        if "pdf" in ctype or body[:4] == b"%PDF":
            return _ai_receipt(stamp, attachment=_save_receipt_file(stamp, body, "pdf"))
        if ctype.startswith("image/"):
            return _ai_receipt(stamp, attachment=_save_receipt_file(stamp, body, "png" if "png" in ctype else "jpg"))
        page = _TextOfPage()
        page.feed(body.decode("utf-8", "replace"))
        text = re.sub(r"[ \t]+", " ", "".join(page.parts))
        text = re.sub(r"\n\s*\n+", "\n", text).strip()
        if len(re.findall(r"\d+\.\d\d", text)) >= 3:
            return _ai_receipt(stamp, text=text)
        # an empty shell: follow a PDF / receipt link or iframe inside it
        nxt = next((l for l in page.links if re.search(r"\.pdf|pdf|receipt|invoice|kabala|document|download", l, re.I)), None)
        if not nxt:
            break
        body, ctype, final = _http_get(urllib.parse.urljoin(final, nxt))
    raise RuntimeError("страница чека открывается только в браузере — сделай скриншот чека и загрузи его как фото, "
                       "или пришли мне ссылку, посмотрю, как её прочитать")


def _pack_by_code(code):
    """Shelf pack of a barcode from the chains' price files: '1 кг', '200 мл', '12 шт'."""
    if not code:
        return None
    from planner import parse_pack  # pylint: disable=import-outside-toplevel
    with db() as conn:
        row = conn.execute("SELECT name, qty, unit, weighted FROM items WHERE code=? LIMIT 1", (str(code),)).fetchone()
    if not row or row["weighted"]:
        return None
    pk = parse_pack(row["qty"], row["unit"], row["name"])
    return fmt_amount(*pk) if pk else None


def _pairzon_doc(final_url):
    parts = urllib.parse.urlparse(final_url)
    q = urllib.parse.parse_qs(parts.query)
    if "pairzon.com" not in parts.netloc or not q.get("id"):
        return None
    api = f"{parts.scheme}://{parts.netloc}/v1.0/documents/{q['id'][0]}?p={q.get('p', [''])[0]}"
    raw, _ct, _f = _http_get(api)
    return json.loads(raw.decode("utf-8", "replace"))


SKIP_LINES = re.compile(r"מיחזור|פיקדון|שקית|הנחה|קופון|עיגול")


def _translate_names(names):
    """Hebrew shop names -> short Russian names, many at once (small answer, no token limit trouble)."""
    out = {}
    for start in range(0, len(names), 40):
        chunk = names[start:start + 40]
        prompt = ("Переведи названия товаров с израильского чека на русский: коротко, в именительном падеже, "
                  "как в списке покупок («Гель для стирки», «Рис персидский», «Мука», «Сахар», «Лук», «Виноград красный»). "
                  "Бренды пиши как они звучат (שוופס — Швепс, תנובה — Тнува, אסם — Осем), не подменяй другими. "
                  "Ответь ТОЛЬКО JSON-массивом строк той же длины и в том же порядке, без пояснений:\n"
                  + json.dumps(chunk, ensure_ascii=False))
        resp = HA.call_service("ai_task", "generate_data", {"task_name": "receipt names", "instructions": prompt,
                                                             "entity_id": ai_task_entity()},
                               return_response=True, timeout=120)
        raw = (resp or {}).get("data")
        if not isinstance(raw, list):
            m = re.search(r"\[.*\]", str(raw or ""), re.S)
            raw = json.loads(m.group(0)) if m else []
        for he, ru in zip(chunk, raw):
            out[he] = str(ru).strip()
    return out


def _pairzon_receipt(stamp, d):
    """Read an Osher Ad digital receipt straight from its data: exact lines, weights and barcodes."""
    from planner import parse_pack  # pylint: disable=import-outside-toplevel
    store = d.get("store") or {}
    chain = ((store.get("business") or {}).get("name") or "").strip()
    store_ru = {"אושר עד": "Ошер Ад"}.get(chain, chain)
    date = next((str(v) for k, v in d.items() if re.search("date|time|created", k, re.I) and v), "")
    m = re.search(r"\d{4}-\d\d-\d\d", date)
    lines = []
    for it in d.get("items") or []:
        he = (it.get("name") or "").strip()
        price = to_float(it.get("total")) or to_float(it.get("price")) or 0
        if not he or SKIP_LINES.search(he) or price <= 0:
            continue
        qty = to_float(it.get("quantity")) or 1
        weight = to_float(it.get("weight"))
        amount, unit, size = qty, "шт", None
        if weight:
            amount, unit, qty = round(weight / 1000, 3), "кг", round(weight / 1000, 3)
        else:
            with db() as conn:
                row = conn.execute("SELECT name, qty, unit, weighted FROM items WHERE code=? LIMIT 1",
                                   (str(it.get("code") or ""),)).fetchone()
            pk = parse_pack(row["qty"], row["unit"], row["name"]) if row and not row["weighted"] else None
            if not pk:
                pk = parse_pack(None, None, he)
            if pk:
                size = fmt_amount(*pk)
                amount, unit = round(qty * pk[0], 3), pk[1]
        lines.append({"he": he, "code": it.get("code"), "qty": qty, "unit": "кг" if weight else "шт", "price": price,
                      "unit_price": round(price / qty, 2) if qty else None,
                      "amount": amount, "amount_unit": unit, "size": size})
    names = _translate_names([l["he"] for l in lines]) if lines else {}
    items = []
    for l in lines:
        ru = names.get(l["he"]) or ""
        cat = vocab.category_of(ru) if ru else vocab.category_of(l["he"])
        items.append({**l, "ru": ru, "category": cat, "food": cat in vocab.FOOD_CATEGORIES or cat == "Другое"})
    result = {"id": stamp, "store": store_ru, "date": m.group(0) if m else datetime.date.today().isoformat(),
              "total": to_float(d.get("total")), "items": items}
    result["matches"] = receipt_matches(items, result["date"])
    result["old"] = receipt_is_old(result["date"])
    meta_set("receipt_" + stamp, result)
    return result


def _pairzon_text(final_url):
    """Osher Ad (and other Pairzon) digital receipts: the page loads /v1.0/documents/<id>?p=<p> as JSON."""
    parts = urllib.parse.urlparse(final_url)
    if "pairzon.com" not in parts.netloc:
        return None
    q = urllib.parse.parse_qs(parts.query)
    if not q.get("id"):
        return None
    api = f"{parts.scheme}://{parts.netloc}/v1.0/documents/{q['id'][0]}?p={q.get('p', [''])[0]}"
    raw, _ct, _f = _http_get(api)
    d = json.loads(raw.decode("utf-8", "replace"))
    store = d.get("store") or {}
    business = store.get("business") or {}
    lines = [f"Сеть: {business.get('name') or ''}; филиал: {store.get('name') or ''}",
             "Дата: " + next((str(v) for k, v in d.items() if re.search("date|time|created", k, re.I) and v), ""),
             f"Итого: {d.get('total') or d.get('totalAmount') or ''}",
             "Товары (название | штрихкод | количество | вес кг | сумма | фасовка по базе цен):"]
    for it in d.get("items") or []:
        weight = it.get("weight")
        extra = "; ".join(f"{a.get('key')}: {a.get('value')}" for a in it.get("additionalInfo") or [] if a.get("key"))
        lines.append(" | ".join(str(x) for x in (
            it.get("name") or "", it.get("code") or "", it.get("quantity") or "",
            round(weight / 1000, 3) if weight else "", it.get("total") or it.get("price") or "",
            _pack_by_code(it.get("code")) or "")) + (f"  ({extra})" if extra else ""))
    pays = [f"{p.get('name')}: {p.get('amount')}" for p in d.get("payments") or []]
    if pays:
        lines.append("Оплаты и скидки: " + "; ".join(pays))
    return "\n".join(lines)


def import_receipt_from_checks(receipt):
    """A grocery receipt read by the «Чеки» app: stock, shopping list, spending — once per receipt."""
    from planner import parse_pack  # pylint: disable=import-outside-toplevel
    done = meta_get("imported_receipts", []) or []
    if receipt.get("id") in done:
        return {"skipped": "уже загружен"}
    total = to_float(receipt.get("total"))
    if total:
        with db() as conn:
            same = conn.execute("SELECT 1 FROM receipts WHERE substr(bought_at,1,10)=? AND abs(total-?)<0.01",
                                (str(receipt.get("date") or "")[:10], total)).fetchone()
        if same:  # the same receipt was already scanned here
            return {"skipped": "такой чек уже есть в «Еде»"}
    items = []
    for it in receipt.get("items") or []:
        qty = to_float(it.get("qty")) or 1
        amount, unit, size = None, None, None
        if it.get("unit") == "кг":
            amount, unit = qty, "кг"
        elif it.get("code"):
            with db() as conn:
                row = conn.execute("SELECT name, qty, unit, weighted FROM items WHERE code=? LIMIT 1",
                                   (str(it["code"]),)).fetchone()
            pk = parse_pack(row["qty"], row["unit"], row["name"]) if row and not row["weighted"] else None
            if pk:
                amount, unit, size = round(qty * pk[0], 3), pk[1], fmt_amount(*pk)
        if amount is None:
            pk = parse_pack(None, None, it.get("he") or "")
            if pk:
                amount, unit, size = round(qty * pk[0], 3), pk[1], fmt_amount(*pk)
        ru = it.get("ru") or ""
        cat = vocab.category_of(ru) if ru else vocab.category_of(it.get("he") or "")
        items.append({"he": it.get("he"), "ru": ru, "qty": qty, "unit": it.get("unit") or "шт", "price": it.get("price"),
                      "amount": amount, "amount_unit": unit, "size": size, "category": cat,
                      "food": cat in vocab.FOOD_CATEGORIES or cat == "Другое"})
    result = confirm_receipt({"store": receipt.get("store"), "date": receipt.get("date"), "total": receipt.get("total"),
                              "items": [i for i in items if i["food"]]}, forward=False)
    done.append(receipt.get("id"))
    meta_set("imported_receipts", done[-500:])
    result.pop("spending", None)
    return result


def receipt_matches(items, date=None):
    """What each receipt line means for the shopping list: tick / correct the amount / new."""
    if receipt_is_old(date):
        return [{"list": None, "state": "new"} for _ in items]
    try:
        listed = shopping_items() if HA is not None else []
    except Exception:  # pylint: disable=broad-except
        listed = []
    out = []
    for it in items:
        keys = {_list_key(it.get("ru") or ""), _list_key(it.get("he") or "")} - {""}
        hit = next((i for i in listed if _key_match(_list_key(i["summary"].split(" — ")[0]), keys)), None)
        out.append({"list": hit["summary"] if hit else None,
                    "state": ("bought" if hit.get("status") == "completed" else "open") if hit else "new"})
    return out


def _key_match(key, keys):
    return bool(key) and key in keys


def receipt_is_old(date):
    try:
        return (datetime.date.today() - datetime.date.fromisoformat(str(date)[:10])).days > 3
    except ValueError:
        return False


def forward_to_checks(data, items):
    """Keep the «Чеки» app in sync: it gets the receipt with its original (file or link), once."""
    rid = str(data.get("id") or "")
    if not rid or HA is None or rid.startswith("checks-"):
        return
    src = meta_get("receipt_src_" + rid, {}) or {}
    payload = {"action": "import_from_food", "request_id": "food-" + rid, "receipt_id": "food-" + rid,
               "store": data.get("store"), "date": data.get("date"), "total": to_float(data.get("total")),
               "file": src.get("file"), "url": src.get("url"),
               "items": [{"he": i.get("he"), "ru": i.get("ru") if i.get("ru") != "?" else "", "qty": to_float(i.get("qty")),
                          "unit": i.get("unit"), "price": to_float(i.get("price")), "code": i.get("code"),
                          "food": 1 if i.get("food", True) else 0} for i in items]}
    try:
        HA.fire_event("jarvis_checks_request", payload)
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("forward to checks: %s", exc)


def confirm_receipt(data, forward=True):
    """Save a checked receipt: pantry, tick the shopping list, Mania prices, spending."""
    store = (data.get("store") or "").strip()
    items = [i for i in data.get("items") or [] if i.get("keep", True) and (i.get("ru") or i.get("he"))]
    try:
        when = datetime.datetime.fromisoformat(data.get("date") or "")
    except ValueError:
        when = datetime.datetime.now()
    total = to_float(data.get("total")) or round(sum(to_float(i.get("price")) or 0 for i in items), 2)
    PANTRY.save_receipt(store, when.isoformat(timespec="seconds"), total, items)
    to_pantry, mania, ticked, corrected = [], [], [], []
    listed = shopping_items() if HA is not None and not receipt_is_old(data.get("date")) else []
    from_list = meta_get("pantry_uids", {}) or {}
    pantry_rows = {r["id"]: r for r in PANTRY.items()}
    used_uids = set()
    recent = datetime.datetime.now() - datetime.timedelta(days=3)
    for it in items:
        name = it.get("ru") if it.get("ru") and it["ru"] != "?" else it.get("he")
        qty = f"{it.get('qty') or ''} {it.get('unit') or ''}".strip()
        amount = to_float(it.get("amount"))
        unit = it.get("amount_unit") if it.get("amount_unit") in ("кг", "л", "шт") else None
        if amount is None or unit is None:
            amount, unit = None, None
        keys = {_list_key(it.get("ru") or ""), _list_key(it.get("he") or "")} - {""}
        hit = next((i for i in listed if i["uid"] not in used_uids
                    and _key_match(_list_key(i["summary"].split(" — ")[0]), keys)), None)
        row = None
        if hit:
            used_uids.add(hit["uid"])
            if hit.get("status") == "completed":
                row = pantry_rows.get(from_list.get(hit["uid"]))  # ticked earlier: its stock row
        if row is None and listed:
            # ticked earlier and already archived: a fresh row from the list with the same name
            row = next((r for r in pantry_rows.values() if r.get("source") == "список"
                        and r.get("added_at", "") >= recent.isoformat() and _key_match(_list_key(r["name"]), keys)
                        and (not hit or hit.get("status") == "completed")), None)
        if row is not None:
            # the receipt knows best how much came home
            if amount is not None and (row.get("amount") != amount or row.get("unit") != unit):
                PANTRY.set_amount(row["id"], amount, unit)
                corrected.append(f"{row['name']}: {fmt_amount(row.get('amount'), row.get('unit')) or '?'} → {fmt_amount(amount, unit)}")
            pantry_rows.pop(row["id"], None)
        else:
            pid = PANTRY.add(name, qty="" if amount is not None else qty, source=f"чек {store}".strip(),
                             price=to_float(it.get("price")), amount=amount, unit=unit,
                             size=it.get("size") if unit == "шт" else None)
            if pid:
                to_pantry.append(name)
            if hit and hit.get("status") != "completed":
                HA.call_service("todo", "update_item", {"item": hit["uid"], "status": "completed"},
                                {"entity_id": SHOP_ENTITY})
                ticked.append(hit["summary"])
                from_list[hit["uid"]] = None  # in stock already, from the receipt
                seen = meta_get("done_seen", {}) or {}
                seen[hit["uid"]] = now_iso()
                meta_set("done_seen", seen)
        own = [x.lower() for x in (meta_get("own_stores", ["Мания"]) or [])]
        if (store.lower() in own or "мани" in store.lower()) and it.get("ru") and it["ru"] != "?":
            punit = it.get("unit") or "шт"
            price = to_float(it.get("unit_price")) or (
                (to_float(it.get("price")) or 0) / (to_float(it.get("qty")) or 1))
            if price:
                manual_set(it["ru"], round(price, 2), punit, store if store.lower() in own else "Мания")
                mania.append(it["ru"])
    meta_set("pantry_uids", from_list)
    if forward:
        forward_to_checks(data, items)
    return {"pantry": to_pantry, "ticked": ticked, "corrected": corrected, "mania_prices": mania, "total": total,
            "spending": spending()}


def _list_key(text):
    text = (text or "").lower().replace("ё", "е").strip()
    canon = vocab.canonical(text) or vocab.best_name(text)
    return (canon or text).lower().replace("ё", "е")[:6]


def ai_task_entity():
    entity = os.environ.get("AI_TASK_ENTITY")
    if entity:
        return entity
    entity = pick_ai_task(HA.request({"type": "get_states"}))
    if not entity:
        raise RuntimeError("в Home Assistant нет ИИ-задач (AI Task)")
    return entity


def pick_ai_task(states):
    """The everyday AI task: skip Jarvis's slow «думает» entity (web search) when another one exists."""
    ids = sorted(st["entity_id"] for st in states
                 if st["entity_id"].startswith("ai_task.") and st["state"] != "unavailable")
    plain = [e for e in ids if e not in smart_entities()]
    return (plain or ids or [None])[0]


def smart_entities():
    try:
        with open(os.path.join(os.environ.get("MEDIA_DIR", "/media"), "jarvis", "shared.json"), encoding="utf-8") as fh:
            shared = json.load(fh)
    except (OSError, ValueError):
        shared = {}
    return set(shared.get("smart_entities") or ["ai_task.dzharvis_dumaet"])


def jarvis_shared():
    try:
        with open(os.path.join(os.environ.get("MEDIA_DIR", "/media"), "jarvis", "shared.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def parse_ai_json(raw):
    if isinstance(raw, dict):
        return raw
    match = re.search(r"\{.*\}", str(raw or ""), re.S)
    if not match:
        raise RuntimeError("ИИ не вернул данные")
    return json.loads(match.group(0))



# --------------------------------------------------------------------------
# Weekly plan: pantry check -> menu -> shopping list
# --------------------------------------------------------------------------

MEAT_GROUPS_SHOP = {"говядина", "курица", "фарш"}


def ingress_url():
    slug = os.environ.get("APP_SLUG") or socket.gethostname().replace("-", "_", 1)
    return f"/{slug}"  # the sidebar panel


def open_url():
    """What a tapped notification opens: the iPhone app's own deep link (a plain path shows the last page instead)."""
    return "homeassistant://navigate" + ingress_url()


def notify(message, title="Джарвис"):
    if HA is None:
        return []
    targets = get_settings().get("notify_targets") or []
    if not targets:
        try:
            services = HA.request({"type": "get_services"}).get("notify", {})
            targets = [s for s in services if s.startswith("mobile_app_")]
        except Exception:  # pylint: disable=broad-except
            targets = []
    sent = []
    for target in targets:
        try:
            extra = {"url": open_url(), "clickAction": ingress_url(), "group": "jarvis-food"}
            shared = jarvis_shared()
            if shared.get("avatar_url"):
                extra["image"] = shared["avatar_url"]
            HA.call_service("notify", target, {"title": title, "message": message, "data": extra})
            sent.append(target)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("notify %s failed: %s", target, exc)
    return sent


def get_plan():
    return meta_get("plan")


def save_plan(plan):
    meta_set("plan", plan)
    return plan


def plan_start(send=True):
    settings = get_settings()
    plan = PLANNER.build(settings)
    plan.update(status="pantry", created=now_iso())
    save_plan(plan)
    if send:
        shop = datetime.date.fromisoformat(plan["shop_day"])
        day = ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"][shop.weekday()]
        notify(f"Готовлю список покупок на закупку {day}. Проверьте, что есть дома, и меню на неделю.")
    return plan


def plan_swap(n, meal, recipe_id=None):
    plan = get_plan()
    settings = get_settings()
    if not recipe_id:
        alts = PLANNER.alternatives(plan, n, meal, settings)
        if not alts:
            return plan
        n, meal = PLANNER.source_slot(plan, n, meal)
        current = plan["days"][n]["meals"][meal]["id"]
        seen = plan.setdefault("seen", {}).setdefault(f"{n}-{meal}", [])
        seen.append(current)
        fresh = [a for a in alts if a["id"] not in seen] or alts
        recipe_id = fresh[0]["id"] if len(fresh) == 1 else random.choice(fresh[:5])["id"]
    PLANNER.replace(plan, n, meal, recipe_id, settings)
    return save_plan(plan)


def learned_packs():
    return meta_get("learned_packs") or {}


def learn_pack(name, size, unit):
    """'Всегда так': the user's own pack size for a product, by Russian and Hebrew name."""
    if not unit or unit not in ("кг", "л", "шт") or not size or size <= 0:
        return
    packs = learned_packs()
    keys = {vocab.canonical(name).lower(), name.strip().lower()}
    he = vocab.lookup(name)
    if he:
        keys.add("he:" + he)
    for k in keys:
        packs[k] = {"size": size, "unit": unit}
    meta_set("learned_packs", packs)
    if PLANNER:
        PLANNER.reset_caches()


def pack_for_name(name):
    packs = learned_packs()
    for k in (name.strip().lower(), vocab.canonical(name).lower()):
        if k in packs:
            return packs[k]
    return PLANNER.pack_for(vocab.lookup(name) or "") if PLANNER else None


def store_hint(entry, settings):
    offer = best_offer(entry.get("he"))
    hint = f"{offer['chain']}, от {offer['price']:g} ₪" if offer else ""
    best_price = offer["price"] if offer else None
    # own stores (prices entered by hand or from their receipts)
    groups = {entry.get("group")} - {None} or _groups_of(entry.get("name") or "")
    if groups and (settings.get("use_mania_for_meat", True) or not groups & MEAT_GROUPS_SHOP):
        with db() as conn:
            manual = [dict(r) for r in conn.execute("SELECT * FROM manual")]
        per = PLANNER.unit_price(entry.get("he")) if PLANNER and entry.get("he") else None
        for m in manual:
            if not (_groups_of(m["name"]) & groups):
                continue
            cheaper = (not offer) or (per and per[1] == "кг" and m["unit"] == "кг" and m["price"] <= per[0]) \
                or (m["unit"] != "кг" and best_price and m["price"] <= best_price) \
                or (groups & MEAT_GROUPS_SHOP and settings.get("use_mania_for_meat", True) and m["unit"] == "кг"
                    and (not per or per[1] != "кг" or m["price"] <= per[0]))
            if cheaper:
                hint = f"{m['store']}, {m['price']:g} ₪/{m['unit']}"
                break
    return hint


def plan_approve_menu():
    plan = get_plan()
    settings = get_settings()
    items = PLANNER.shopping_list(plan, settings)
    need_ha()
    # already on the list, bought or not: a rebuild must not bring back what was just bought
    existing = {i["summary"].split(" — ")[0].lower() for i in shopping_items()}
    added = []
    for entry in items:
        title = entry["name"]
        if title.lower() in existing:
            continue
        text = f"{title} — {entry['amount_text']}" if entry.get("amount_text") else title
        shopping_add(text, meta={"src": "меню: " + ", ".join(entry["dishes"][:3]), "he": entry.get("he"),
                                 "group": entry.get("group")})
        added.append(text)
    plan.update(status="done", approved=now_iso(), list=added)
    save_plan(plan)
    notify(f"Список покупок готов: {len(added)} продуктов, меню примерно на {plan.get('total', 0):g} ₪.")
    return {"added": added, "total": plan.get("total")}


def plan_rebuild_list():
    """Replace the not-yet-bought items that came from the menu with a fresh, merged list."""
    plan = get_plan()
    if not plan or plan.get("status") != "done":
        raise ValueError("меню ещё не утверждено")
    notes = meta_get("item_desc", {}) or {}
    ours = set(plan.get("list") or [])
    stale = [i["uid"] for i in shopping_items() if i.get("status") != "completed"
             and (i["summary"] in ours or "меню:" in (notes.get(i["summary"]) or ""))]
    if stale:
        HA.call_service("todo", "remove_item", {"item": stale}, {"entity_id": SHOP_ENTITY})
    plan["status"] = "menu"
    save_plan(plan)
    return plan_approve_menu()


def plan_custom(n, meal, name):
    """Put a dish the user typed into the menu now; write its recipe in the background if there is none."""
    plan = get_plan()
    n, meal = PLANNER.source_slot(plan, n, meal)
    existing = next((r for r in BOOK.all() if r["name"].strip().lower() == name.strip().lower()), None)
    if existing:
        return plan_swap(n, meal, existing["id"])
    pid = "pending:" + name
    plan["days"][n]["meals"][meal] = {"id": pid, "name": name, "cook": True, "pending": True, "note": "Джарвис пишет рецепт…"}
    save_plan(plan)

    def worker():
        try:
            recipe = generate_recipe(name)
            rid, note = recipe["id"], None
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("custom dish %s: %s", name, exc)
            rid, note = None, "рецепт не получился — выбери вручную"
        current = get_plan()
        for day in current.get("days", []):
            for m2, slot in day["meals"].items():
                if slot and slot.get("id") == pid:
                    if rid:
                        day["meals"][m2] = {"id": rid, "name": recipe["name"], "minutes": recipe.get("minutes"), "cook": True}
                    else:
                        slot.update(pending=False, note=note)
        PLANNER.price(current, get_settings())
        save_plan(current)
    threading.Thread(target=worker, daemon=True).start()
    return plan


def plan_today():
    plan = get_plan()
    if not plan:
        return None
    today = datetime.date.today().isoformat()
    for day in plan["days"]:
        if day["date"] == today:
            return {MEAL_NAMES[m]: (s["name"] + (f" ({s['note']})" if s.get("note") else "")) for m, s in day["meals"].items() if s}
    return None


NAG_UNTIL = {"утро": 11, "день": 15, "вечер": 20}


def plan_nag():
    """On shopping day, remind every hour (from 8:00 until the shopping time) while the plan is not approved."""
    plan = get_plan()
    if not plan or plan.get("status") in (None, "done"):
        return False
    now = datetime.datetime.now()
    if plan.get("shop_day") != now.date().isoformat():
        return False
    settings = get_settings()
    if not 8 <= now.hour < NAG_UNTIL.get(settings.get("shopping_time"), 20):
        return False
    last = plan.get("last_nag")
    if last and now - datetime.datetime.fromisoformat(last) < datetime.timedelta(minutes=55):
        return False
    step = "проверьте, что есть дома, и утвердите меню" if plan["status"] == "pantry" else "утвердите меню"
    notify(f"Сегодня закупка, а список покупок ещё не готов — {step}. Напомню через час.")
    plan["last_nag"] = now.isoformat(timespec="seconds")
    save_plan(plan)
    return True


def plan_due():
    """Is it time to start the weekly plan (the evening before shopping)?"""
    settings = get_settings()
    if not settings.get("plan_auto", True):
        return False
    shop, _start = menu_start(settings)
    remind = datetime.datetime.combine(shop - datetime.timedelta(days=int(settings.get("plan_days_before", 1))),
                                       datetime.time(int(settings.get("plan_hour", 19))))
    now = datetime.datetime.now()
    if not remind <= now < datetime.datetime.combine(shop, datetime.time(23, 59)):
        return False
    plan = get_plan()
    return not plan or plan.get("shop_day") != shop.isoformat()


def shopping_history():
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, summary, description, bought_at FROM purchases ORDER BY bought_at DESC, id DESC")]


def shopping_janitor():
    time.sleep(20)
    while True:
        try:
            if HA is not None and HA.connected.is_set() and PLANNER and plan_due():
                log.info("Starting weekly plan")
                plan_start()
            if HA is not None and HA.connected.is_set() and PLANNER and plan_nag():
                log.info("Reminded about the unapproved plan")
            if HA is not None and HA.connected.is_set():
                moved = shopping_housekeeping()
                if moved:
                    log.info("Moved %d bought items to history", moved)
        except Exception:  # pylint: disable=broad-except
            log.exception("shopping housekeeping failed")
        time.sleep(300)


def shopping_recipe(recipe):
    open_items = {i["summary"].split(" — ")[0].lower() for i in shopping_items() if i.get("status") == "needs_action"}
    added = []
    for ing in recipe["ingredients"]:
        if ing.get("group") in STAPLES:
            continue
        name = product_name(ing["name"])
        if name.lower() in open_items:
            continue
        qty = f"{ing['qty']} {ing['unit']}".strip() if ing.get("qty") else ""
        shopping_add(f"{name} — {qty}" if qty else name,
                     meta={"src": f"для: {recipe['name']}", "he": ing.get("he"), "group": ing.get("group")})
        added.append(name)
    return added


SUPERVISOR_TOKEN = None

GROUP_NAMES = ("говядина, курица, фарш, рыба, сосиски, колбаса, яйца, молоко, творог, сыр, сметана, сливки, кефир, "
               "рис, гречка, макароны, картошка, лук, морковь, свёкла, капуста, помидоры, огурцы, перец, чеснок, "
               "горох, горошек, чечевица, грибы, мука, овсянка, хлеб, кабачок, фрукты, лимон, майонез, сухари, "
               "зелень, томатная паста, солёные огурцы, сливочное масло, соль, масло, специи, сахар")


def generate_recipe(name):
    """Ask Home Assistant's AI Task (Claude) to write a recipe in our format and save it."""
    need_ha()
    settings = get_settings()
    instructions = f"""Напиши домашний рецепт блюда «{name}» — именно его, в самом обычном домашнем варианте, без добавок,
которых нет в названии; в поле name верни «{name}». Для семьи в Израиле: {settings.get('adults', 2)} взрослых и {settings.get('kids', 0)} детей.
Кашрут не нужен. Продукты — из обычного израильского супермаркета (Ошер Ад, Хаци Хинам). Техника на кухне: {', '.join(settings.get('equipment') or ['плита'])}.
Ответь ТОЛЬКО JSON-объектом без пояснений и без ```:
{{"name": "название по-русски", "photo_q": "название блюда по-английски для поиска фото", "tags": ["суп" | "второе" | "завтрак" | "салат" | "выпечка"],
"meals": ["breakfast" | "lunch" | "dinner"], "minutes": общее время в минутах, "servings": порций, "days": на сколько дней хватит семье (1 или 2),
"equipment": ["плита", ...], "ingredients": [{{"name": "по-русски", "qty": число, "unit": "г | кг | мл | шт | ст. л. | ч. л. | пучок | по вкусу",
"he": "1–2 слова на иврите, как товар называется на полке израильского супермаркета (например אורז, חזה עוף, גבינה צהובה); пусто для соли и специй",
"group": "одно из: {GROUP_NAMES}", "main": true для основных продуктов, false для соли, масла, специй и мелочей}}],
"steps": [{{"text": "шаг по-русски, коротко и понятно", "timer": минут ожидания в этом шаге или 0}}]}}"""
    entity = os.environ.get("AI_TASK_ENTITY")
    if not entity:
        entity = pick_ai_task(HA.request({"type": "get_states"}))
    if not entity:
        raise RuntimeError("в Home Assistant нет ИИ-задач (AI Task)")
    resp = HA.call_service("ai_task", "generate_data",
                           {"task_name": f"recipe {name}", "instructions": instructions, "entity_id": entity},
                           return_response=True, timeout=120)
    raw = (resp or {}).get("data")
    if isinstance(raw, str):
        text = raw.strip()
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise RuntimeError("ИИ не вернул рецепт")
        raw = json.loads(match.group(0))
    if not isinstance(raw, dict):
        raise RuntimeError("ИИ вернул что-то непонятное")
    raw["ai"] = True
    return BOOK.save_user(raw)


def speech_to_text(wav, language="ru"):
    """Send a 16 kHz mono WAV to Home Assistant's STT (the same engine Jarvis uses)."""
    need_ha()
    preferred = os.environ.get("STT_ENTITY")
    states = HA.request({"type": "get_states"})
    stts = [st["entity_id"] for st in states if st["entity_id"].startswith("stt.") and st["state"] != "unavailable"]
    if preferred in stts:
        stts.remove(preferred)
        stts.insert(0, preferred)
    if not stts:
        raise RuntimeError("в Home Assistant нет доступного распознавания речи")
    last_error = None
    auth = {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}
    for entity in stts:
        url = f"http://supervisor/core/api/stt/{entity}"
        lang = language
        try:  # ask the engine what it accepts, and pick its Russian code
            with urllib.request.urlopen(urllib.request.Request(url, headers=auth), timeout=10) as resp:
                caps = json.loads(resp.read().decode("utf-8"))
            langs = caps.get("languages") or []
            lang = next((l for l in langs if l.lower() == language), None) or \
                next((l for l in langs if l.lower().startswith(language)), None) or lang
            log.info("STT %s accepts %s", entity, {k: v for k, v in caps.items() if k != "languages"})
        except Exception:  # pylint: disable=broad-except
            caps = {}
        req = urllib.request.Request(
            url, data=wav, method="POST",
            headers={
                **auth,
                "Content-Type": "audio/wav",
                "X-Speech-Content": f"format=wav; codec=pcm; sample_rate=16000; bit_rate=16; channel=1; language={lang}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            if result.get("result") == "success" and result.get("text"):
                return {"text": result["text"].strip(), "engine": entity}
            last_error = f"{entity}: {result}"
        except urllib.error.HTTPError as exc:
            last_error = f"{entity}: HTTP {exc.code} {exc.read()[:200]!r} caps={ {k: v for k, v in caps.items() if k != 'languages'} } lang={lang}"
        except Exception as exc:  # pylint: disable=broad-except
            last_error = f"{entity}: {type(exc).__name__} {exc}"
        log.warning("STT %s", last_error)
    raise RuntimeError("не удалось распознать речь (" + str(last_error) + ")")


def jarvis_action(action, data):
    settings = get_settings()
    if action == "price":
        res = find(data.get("query", ""), 5)
        pack = lambda items: [  # noqa: E731
            {"name": p["name"], "size": f"{p.get('quantity') or ''} {p.get('unit') or ''}".strip(),
             "by_weight": bool(p.get("weighted")),
             "offers": [f"{o['chain']} {o['price']:g} ₪" for o in p["offers"][:3]]}
            for p in items]
        out = {"hebrew": res["hebrew"], "unknown": res["unknown"], "exact": pack(res["results"])}
        if not res["results"]:
            out["note"] = "точного совпадения нет, вот похожее"
            out["similar"] = pack(res["related"][:5])
        return out
    if action == "import_receipt":
        return import_receipt_from_checks(data.get("receipt") or {})
    if action == "mania_price":
        default_store = (meta_get("own_stores", ["Мания"]) or ["Мания"])[0]
        return manual_set(data.get("name", ""), data.get("price"), data.get("unit") or "кг", data.get("store") or default_store)
    if action == "cook":
        res = BOOK.suggest(data.get("have", ""), settings.get("dislikes", []), 5)
        return res
    if action in ("recipe", "recipe_to_list"):
        recipe = BOOK.find_by_name(data.get("name", ""))
        if not recipe:
            return {"error": "рецепт не найден", "available": [r["name"] for r in BOOK.all()]}
        if action == "recipe_to_list":
            return {"recipe": recipe["name"], "added": shopping_recipe(recipe)}
        return {"name": recipe["name"], "minutes": recipe["minutes"], "servings": recipe["servings"],
                "ingredients": [f"{i['name']} {i['qty']} {i['unit']}".strip() for i in recipe["ingredients"]],
                "steps": [s["text"] + (f" (таймер {s['timer']} мин)" if s.get("timer") else "") for s in recipe["steps"]]}
    if action == "generate_recipe":
        return BOOK.summary(generate_recipe(data.get("name", "")))
    if action == "recipes_list":
        return [f"{r['name']} — {r['minutes']} мин; {', '.join(BOOK.flags(r))}" for r in BOOK.all()]
    if action == "add_recipe":
        recipe = data.get("recipe")
        if isinstance(recipe, str):
            recipe = json.loads(recipe)
        return BOOK.summary(BOOK.save_user(recipe))
    if action == "settings_get":
        return settings
    if action == "settings_set":
        changes = data.get("changes") or {}
        if isinstance(changes, str):
            changes = json.loads(changes)
        for key, value in changes.items():
            if key in DEFAULT_SETTINGS:
                settings[key] = value
        meta_set("settings", settings)
        return settings
    if action == "plan_status":
        plan = get_plan() or {}
        return {"status": {"pantry": "ждёт проверки кладовой", "menu": "ждёт утверждения меню",
                           "done": "утверждено, список покупок готов"}.get(plan.get("status"), "плана нет"),
                "shop_day": plan.get("shop_day"), "estimated_total": plan.get("total"), "budget": settings.get("budget"),
                "today": plan_today(),
                "menu": [{"day": d["label"], **{MEAL_NAMES[m]: s["name"] for m, s in d["meals"].items() if s}}
                         for d in plan.get("days", [])]}
    if action == "plan_start":
        plan = plan_start(send=False)
        return {"status": "составлено, проверь кладовую и меню во вкладке «Еда»", "estimated_total": plan.get("total")}
    if action == "plan_approve":
        plan = get_plan()
        if not plan:
            return {"error": "плана нет — сначала составь меню"}
        return plan_approve_menu()
    if action == "pantry":
        items = PANTRY.items()
        sp = spending()
        return {"at_home": [f"{i['name']}" + (f" — {i['amount_text']}" if i.get("amount_text") else "") +
                            (f", осталось ~{i['days_left']} дн." if i.get("days_left") is not None and i["days_left"] < 4 else "")
                            for i in items],
                "spent_this_week": f"{sp['spent']} из {sp['budget']} ₪ с {sp['since']}"}
    if action == "pantry_add":
        names = [n.strip() for n in re.split(r"[,;]", data.get("names", "")) if n.strip()]
        return {"updated": [PANTRY.update_by_text(n) for n in names]}
    if action == "pantry_remove":
        names = [n.strip() for n in re.split(r"[,;]", data.get("names", "")) if n.strip()]
        return {"removed": PANTRY.remove_names(names)}
    if action == "cooked":
        recipe = BOOK.find_by_name(data.get("name", ""))
        if not recipe:
            return {"error": "рецепт не найден"}
        return {"recipe": recipe["name"], "written_off": PANTRY.cooked(recipe)}
    if action == "cook_from_pantry":
        return BOOK.suggest(PANTRY.text(), settings.get("dislikes", []), 5)
    if action == "history":
        days = int(data.get("days") or 7)
        since = (datetime.datetime.now() - datetime.timedelta(days=days)).isoformat(timespec="seconds")
        return [f"{h['bought_at'][:10]}: {h['summary']}" for h in shopping_history() if h["bought_at"] >= since]
    if action == "briefing":
        return briefing()
    if action == "status":
        st = status()
        return {"last_ok": st["last_ok"], "items": st["items_total"],
                "stores": [f"{s['chain']} {s['name']}" for s in st["selected_stores"]]}
    return {"error": f"неизвестное действие {action}"}


def briefing():
    """Everything Jarvis needs for the morning summary and the evening defrost hint."""
    plan = get_plan() or {}
    items = PANTRY.items()
    fresh_first = sorted(items, key=lambda i: bool(i.get("frozen")))
    today = datetime.date.today()
    out = {"plan_status": {"pantry": "ждёт проверки кладовой", "menu": "ждёт утверждения меню",
                           "done": "утверждено"}.get(plan.get("status"), "плана нет"),
           "shop_day": plan.get("shop_day")}
    for key, date in (("today", today), ("tomorrow", today + datetime.timedelta(days=1))):
        meals, defrost = {}, []
        day = next((d for d in plan.get("days", []) if d.get("date") == date.isoformat()), None)
        for meal, slot in ((day or {}).get("meals") or {}).items():
            if not slot:
                continue
            meals[MEAL_NAMES.get(meal, meal)] = slot.get("name")
            recipe = BOOK.get(slot.get("id")) if slot.get("id") else None
            if recipe and slot.get("cook", True):
                for it in [i for i in PANTRY.uses(recipe, fresh_first) if i.get("frozen")]:
                    defrost.append({"product": it["name"], "dish": recipe["name"], "meal": MEAL_NAMES.get(meal, meal)})
        out[key] = meals
        out[f"defrost_{key}"] = defrost
    out["expiring"] = [{"product": i["name"], "days_left": i["days_left"]} for i in items
                       if not i.get("frozen") and i.get("days_left") is not None and i["days_left"] <= 1
                       and (i.get("amount") is None or i["amount"] > 0)]
    try:
        out["shopping_left"] = len([x for x in shopping_items() if x.get("status") != "completed"])
    except Exception:  # pylint: disable=broad-except
        out["shopping_left"] = None
    return out


def on_jarvis_event(data):
    time.sleep(0.15)  # let the calling script reach its wait_for_trigger
    request_id = data.get("request_id")
    try:
        result = jarvis_action(data.get("action"), data)
    except Exception as exc:  # pylint: disable=broad-except
        log.exception("jarvis action failed")
        result = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        HA.fire_event("jarvis_food_response", {"request_id": request_id, "result": result})
    except Exception:  # pylint: disable=broad-except
        log.exception("could not answer Jarvis")


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "JarvisFoodPrices/0.1"

    def log_message(self, fmt, *args):  # quieter logs
        log.debug(fmt, *args)

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, name, ctype):
        return self._send_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", name), ctype)

    def _send_path(self, path, ctype):
        with open(path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _raw(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 15_000_000:
            raise ValueError("слишком большой файл")
        return self.rfile.read(length) if length else b""

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                return self._send_file("index.html", "text/html; charset=utf-8")
            if url.path == "/api/status":
                return self._send(200, status())
            if url.path == "/api/find":
                return self._send(200, find(qs.get("q", ""), int(qs.get("limit", 20))))
            if url.path == "/api/settings":
                return self._send(200, get_settings())
            if url.path == "/api/recipes":
                return self._send(200, [BOOK.summary(r) for r in BOOK.all()])
            if url.path == "/api/recipe":
                recipe = BOOK.get(qs.get("id", ""))
                if not recipe:
                    return self._send(404, {"error": "рецепт не найден"})
                return self._send(200, recipe_full(recipe))
            if url.path == "/api/cook":
                have = qs.get("have", "")
                if have == "__pantry__":
                    have = PANTRY.text()
                return self._send(200, BOOK.suggest(have, get_settings().get("dislikes", []), int(qs.get("limit", 8))))
            if url.path == "/api/photo":
                path = BOOK.ensure_photo(qs.get("id", ""))
                if not path:
                    return self._send(404, {"error": "нет фото"})
                return self._send_path(path, "image/jpeg")
            if url.path == "/api/shopping":
                return self._send(200, enrich_items(shopping_items()))
            if url.path == "/api/chains":
                return self._send(200, chains_info())
            if url.path == "/api/pack":
                names = [n.strip() for n in qs.get("q", "").split(",") if n.strip()]
                return self._send(200, {n: pack_for_name(n) for n in names})
            if url.path == "/api/test_chain":
                chain = qs.get("chain", "")
                started = time.time()
                try:
                    src = sources.CHAINS[chain][2]()
                    files = src.list_files()
                    kinds = {}
                    for f in files:
                        info = file_info(f["name"])
                        kinds[info[0] if info else "?"] = kinds.get(info[0] if info else "?", 0) + 1
                    out = {"ok": True, "files": len(files), "kinds": kinds, "sample": [f["name"] for f in files[:5]]}
                except Exception as exc:  # pylint: disable=broad-except
                    out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                out["seconds"] = round(time.time() - started, 1)
                return self._send(200, out)
            if url.path == "/api/logo":
                chain = qs.get("chain", "")
                chain = CHAIN_BY_NAME.get(chain, chain)
                path = chain_logo(chain)
                if not path:
                    return self._send(404, {"error": "нет значка"})
                return self._send_path(path, "image/png")
            if url.path == "/api/vision_selftest":
                started = time.time()
                try:
                    src = BOOK.ensure_photo("borsch")
                    folder = os.path.join(MEDIA_DIR, "jarvis_food", "receipts")
                    os.makedirs(folder, exist_ok=True)
                    with open(src, "rb") as fh, open(os.path.join(folder, "selftest.jpg"), "wb") as out:
                        out.write(fh.read())
                    resp = HA.call_service("ai_task", "generate_data", {
                        "task_name": "vision selftest", "entity_id": ai_task_entity(),
                        "instructions": 'Что за блюдо на фото? Ответь JSON {"dish": "..."}',
                        "attachments": [{"media_content_id": "media-source://media_source/local/jarvis_food/receipts/selftest.jpg",
                                         "media_content_type": "image/jpeg"}]}, return_response=True, timeout=90)
                    out = {"ok": True, "answer": (resp or {}).get("data")}
                except Exception as exc:  # pylint: disable=broad-except
                    out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                out["seconds"] = round(time.time() - started, 1)
                return self._send(200, out)
            if url.path == "/api/stt_selftest":
                import struct  # pylint: disable=import-outside-toplevel
                pcm = b"".join(struct.pack("<h", 0) for _ in range(16000))
                wav = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
                       + b"data" + struct.pack("<I", len(pcm)) + pcm)
                started = time.time()
                try:
                    out = speech_to_text(wav)
                except Exception as exc:  # pylint: disable=broad-except
                    out = {"error": str(exc)}
                out["seconds"] = round(time.time() - started, 1)
                return self._send(200, out)
            if url.path == "/api/suggest":
                q = qs.get("q", "").strip()
                if not q:
                    return self._send(200, [])
                if re.search(r"[\u0590-\u05FF]", q):
                    with db() as conn:
                        rows = conn.execute(
                            "SELECT DISTINCT name FROM items WHERE name LIKE ? ORDER BY length(name) LIMIT 8", (q + "%",)
                        ).fetchall()
                    return self._send(200, [r["name"] for r in rows])
                extra = [h["summary"].split(" — ")[0] for h in shopping_history()[:200]]
                with db() as conn:
                    extra += [r["name"] for r in conn.execute("SELECT name FROM manual")]
                extra += [i["name"].split(" (")[0].lower() for r in BOOK.all() for i in r["ingredients"]]
                return self._send(200, vocab.suggest(q, extra))
            if url.path == "/api/shopping/history":
                return self._send(200, shopping_history())
            if url.path == "/api/pantry":
                return self._send(200, {"items": PANTRY.items(), "spending": spending()})
            if url.path == "/api/plan":
                return self._send(200, get_plan() or {})
            if url.path == "/api/plan/alternatives":
                plan = get_plan()
                return self._send(200, PLANNER.alternatives(plan, int(qs.get("n", 0)), qs.get("meal", "dinner"), get_settings(),
                                                            limit=300, any_meal=bool(qs.get("all"))))
            if url.path == "/api/search":
                return self._send(200, search(qs.get("q", ""), int(qs.get("limit", 15))))
            if url.path == "/api/stores":
                with db() as conn:
                    sql = "SELECT * FROM stores" + ("" if qs.get("all") else " WHERE selected=1")
                    return self._send(200, [dict(r) for r in conn.execute(sql + " ORDER BY chain, city, store_id")])
            if url.path == "/api/manual":
                with db() as conn:
                    rows = [dict(r) for r in conn.execute("SELECT * FROM manual ORDER BY store, name")]
                stores = list(dict.fromkeys((meta_get("own_stores", ["Мания"]) or []) + [r["store"] for r in rows]))
                return self._send(200, {"stores": stores, "items": rows})
            if url.path == "/api/files":
                names = meta_get("files_" + qs.get("chain", "osherad"), []) or []
                match = qs.get("match", "").lower()
                names = [n for n in names if match in n.lower()]
                return self._send(200, {"count": len(names), "names": names[: int(qs.get("limit", 60))],
                                        "parsed": [file_info(n) for n in names[:10]]})
            return self._send(404, {"error": "not found"})
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("GET %s", self.path)
            return self._send(500, {"error": str(exc)})

    def do_POST(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        ctype = self.headers.get("Content-Type", "")
        data = {} if ctype.startswith(("image/", "audio/", "application/pdf")) else self._body()
        try:
            if url.path == "/api/refresh":
                if _state["running"]:
                    return self._send(202, {"started": False, "message": "уже обновляется"})
                threading.Thread(target=refresh, daemon=True).start()
                return self._send(202, {"started": True})
            if url.path == "/api/settings":
                current = get_settings()
                for key, value in data.items():
                    if key in DEFAULT_SETTINGS:
                        current[key] = value
                meta_set("settings", current)
                return self._send(200, current)
            if url.path == "/api/own_stores":
                stores = meta_get("own_stores", ["Мания"]) or []
                name = (data.get("add") or "").strip()
                if name and name not in stores:
                    stores.append(name)
                if data.get("remove"):
                    stores = [x for x in stores if x != data["remove"]]
                    with _db_lock, db() as conn:
                        conn.execute("DELETE FROM manual WHERE store=?", (data["remove"],))
                meta_set("own_stores", stores)
                return self._send(200, {"stores": stores})
            if url.path == "/api/manual":
                try:
                    return self._send(200, manual_set(data.get("name") or "", data.get("price"),
                                                      data.get("unit") or "кг", data.get("store") or "Мания"))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
            if url.path == "/api/chains":
                chain = data.get("id")
                if chain not in sources.CHAINS:
                    return self._send(400, {"error": "нет такой сети"})
                set_chain(chain, bool(data.get("enabled")))
                return self._send(200, chains_info())
            if url.path == "/api/plan":
                act = data.get("action")
                try:
                    if act == "start":
                        return self._send(200, plan_start(send=bool(data.get("notify"))))
                    if act == "approve_pantry":
                        plan = get_plan()
                        plan["status"] = "menu"
                        PLANNER.price(plan, get_settings())
                        return self._send(200, save_plan(plan))
                    if act == "swap":
                        return self._send(200, plan_swap(int(data["n"]), data["meal"], data.get("id")))
                    if act == "custom":
                        name = (data.get("name") or "").strip()
                        if not name:
                            return self._send(400, {"error": "нужно название"})
                        return self._send(200, plan_custom(int(data["n"]), data["meal"], name))
                    if act == "clear":
                        plan = get_plan()
                        n, meal = PLANNER.source_slot(plan, int(data["n"]), data["meal"])
                        old = plan["days"][n]["meals"].get(meal)
                        plan["days"][n]["meals"][meal] = None
                        if old:  # leftovers of a removed dish go too
                            for d in plan["days"][n + 1:]:
                                for m2, s2 in d["meals"].items():
                                    if s2 and s2["id"] == old["id"] and not s2.get("cook"):
                                        d["meals"][m2] = None
                        PLANNER.price(plan, get_settings())
                        return self._send(200, save_plan(plan))
                    if act == "approve_menu":
                        return self._send(200, {**plan_approve_menu(), "plan": get_plan()})
                    if act == "rebuild_list":
                        return self._send(200, {**plan_rebuild_list(), "plan": get_plan()})
                    if act == "reset":
                        meta_set("plan", None)
                        return self._send(200, {})
                except Exception as exc:  # pylint: disable=broad-except
                    log.exception("plan action failed")
                    return self._send(500, {"error": str(exc)})
                return self._send(400, {"error": "неизвестное действие"})
            if url.path == "/api/receipt/url" and data.get("debug") == "pz":
                body, ctype, final = _http_get(data.get("url", ""))
                return self._send(200, {"text": _pairzon_text(final)})
            if url.path == "/api/receipt/url" and data.get("debug"):
                body, ctype, final = _http_get(data.get("url", ""))
                text = body.decode("utf-8", "replace")
                hits = [text[max(0, mm.start() - 300): mm.end() + 500] for mm in
                        re.finditer(r"API_VERSION\s*\+|ajax\(|getJSON|fetch\(|trigger\('foo'|\.trigger\(", text)]
                return self._send(200, {"ctype": ctype, "final": final, "len": len(body), "hits": hits[:8],
                                        "scripts": re.findall(r"<script[^>]+src=[\"']([^\"']+)", text)})
            if url.path == "/api/receipt/url":
                try:
                    return self._send(200, recognize_receipt_url(data.get("url", "")))
                except Exception as exc:  # pylint: disable=broad-except
                    log.exception("receipt link failed")
                    return self._send(502, {"error": str(exc)})
            if url.path == "/api/receipt":
                try:
                    return self._send(200, recognize_receipt(self._raw(), self.headers.get("Content-Type", "")))
                except Exception as exc:  # pylint: disable=broad-except
                    log.exception("receipt failed")
                    return self._send(502, {"error": str(exc)})
            if url.path == "/api/receipt/confirm":
                return self._send(200, confirm_receipt(data))
            if url.path == "/api/pantry":
                if data.get("add"):
                    for name in data["add"] if isinstance(data["add"], list) else [data["add"]]:
                        PANTRY.add(name, source="вручную")
                if data.get("remove"):
                    PANTRY.remove(data["remove"])
                if data.get("edit"):
                    PANTRY.edit(int(data["edit"]), data.get("name"), to_float(data.get("amount")), data.get("unit"),
                                data.get("expires"), data.get("frozen"))
                    if data.get("learn") and to_float(data.get("amount")):
                        row = next((i for i in PANTRY.items() if i["id"] == int(data["edit"])), None)
                        if row:
                            learn_pack(row["name"], to_float(data["amount"]), data.get("unit"))
                if data.get("set"):
                    PANTRY.set_amount(data["set"], to_float(data.get("amount")), data.get("unit"))
                    if data.get("learn") and to_float(data.get("amount")):
                        row = next((i for i in PANTRY.items() if i["id"] == int(data["set"])), None)
                        if row:
                            learn_pack(row["name"], to_float(data["amount"]), data.get("unit"))
                if data.get("used"):
                    PANTRY.remove_names(data["used"] if isinstance(data["used"], list) else [data["used"]])
                return self._send(200, {"items": PANTRY.items(), "spending": spending()})
            if url.path == "/api/cooked":
                recipe = BOOK.get(data.get("id", ""))
                if not recipe:
                    return self._send(404, {"error": "рецепт не найден"})
                return self._send(200, {"written_off": PANTRY.cooked(recipe)})
            if url.path == "/api/stt":
                try:
                    return self._send(200, speech_to_text(self._raw(), qs.get("lang", "ru")))
                except Exception as exc:  # pylint: disable=broad-except
                    return self._send(502, {"error": str(exc)})
            if url.path == "/api/photo":
                rid = qs.get("id", "")
                ctype = self.headers.get("Content-Type", "")
                if ctype.startswith("image/"):
                    BOOK.save_upload(rid, self._raw())
                else:
                    BOOK.next_photo(rid)
                return self._send(200, {"ok": True, "photo": BOOK.photo_info(rid)})
            if url.path == "/api/shopping":
                if data.get("add"):
                    text = data["add"].strip()
                    canon = vocab.canonical(text) if _CYR.search(text) else None
                    shopping_add(canon.capitalize() if canon else text, data.get("description"))
                if data.get("uid"):
                    HA.call_service("todo", "update_item", {"item": data["uid"], "status": data.get("status", "completed")},
                                    {"entity_id": SHOP_ENTITY})
                if data.get("remove"):
                    HA.call_service("todo", "remove_item", {"item": data["remove"]}, {"entity_id": SHOP_ENTITY})
                if data.get("repack"):
                    return self._send(200, {"repacked": shopping_repack()})
                if data.get("remove_all"):
                    uids = [i["uid"] for i in shopping_items()]
                    if uids:
                        HA.call_service("todo", "remove_item", {"item": uids}, {"entity_id": SHOP_ENTITY})
                if data.get("uid") and data.get("status") == "completed":
                    seen = meta_get("done_seen", {}) or {}
                    seen[data["uid"]] = now_iso()
                    meta_set("done_seen", seen)
                if data.get("uid"):
                    items_now = shopping_items()
                    pantry_from_list([i for i in items_now if i.get("status") == "completed"], items_now)
                if data.get("clear_completed"):
                    shopping_housekeeping(clear_all_done=True)
                return self._send(200, enrich_items(shopping_items()))
            if url.path == "/api/shopping/recipe":
                recipe = BOOK.get(data.get("id", ""))
                if not recipe:
                    return self._send(404, {"error": "рецепт не найден"})
                return self._send(200, {"added": shopping_recipe(recipe)})
            if url.path == "/api/recipes/generate":
                try:
                    return self._send(200, BOOK.summary(generate_recipe((data.get("name") or "").strip())))
                except Exception as exc:  # pylint: disable=broad-except
                    log.exception("recipe generation failed")
                    return self._send(502, {"error": str(exc)})
            if url.path == "/api/recipes":
                try:
                    return self._send(200, BOOK.summary(BOOK.save_user(data)))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
            return self._send(404, {"error": "not found"})
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("POST %s", self.path)
            return self._send(500, {"error": str(exc)})

    def do_DELETE(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/api/recipes" and qs.get("id"):
            BOOK.delete_user(qs["id"])
            return self._send(200, {"ok": True})
        if url.path == "/api/manual" and qs.get("id"):
            with _db_lock, db() as conn:
                conn.execute("DELETE FROM manual WHERE id=?", (qs["id"],))
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def main():
    global BOOK, HA, SUPERVISOR_TOKEN, PANTRY, PLANNER  # pylint: disable=global-statement
    init_db()
    BOOK = RecipeBook(DATA_DIR, db, meta_get, meta_set)
    PANTRY = Pantry(db, _db_lock)
    PLANNER = Planner(BOOK, search, PANTRY, lambda: [])
    PANTRY.pack_lookup = pack_for_name
    PLANNER.learned = lambda he: learned_packs().get("he:" + he)
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:  # s6-overlay keeps the container env here, not in our env
        try:
            with open("/run/s6/container_environment/SUPERVISOR_TOKEN", encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            token = None
    SUPERVISOR_TOKEN = token
    if token:
        HA = HAClient(token, on_event=on_jarvis_event, event_type="jarvis_food_request")
        threading.Thread(target=HA.run_forever, daemon=True).start()
        threading.Thread(target=shopping_janitor, daemon=True).start()
    else:
        log.warning("No SUPERVISOR_TOKEN: shopping list and Jarvis are off")
    threading.Thread(target=scheduler, daemon=True).start()
    log.info("Prices API on port %d", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
