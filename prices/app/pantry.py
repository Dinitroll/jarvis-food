"""Pantry ("Дома"): what is at home. Filled from ticked shopping-list items and
confirmed receipts; fresh food expires on its own; cooking writes food off."""

import datetime
import json
import re

import vocab
from recipes import parse_have, _norm

# Days food keeps, by aisle. Household and pharmacy goods are not food stock.
SHELF_DAYS = {
    "Овощи и фрукты": 7, "Хлеб": 4, "Молочное и яйца": 10, "Мясо и рыба": 3,
    "Крупы и бакалея": 120, "Сладкое и напитки": 60, "Другое": 14,
}
NOT_FOOD = {"Химия", "Уход", "Для дома", "Детское", "Для животных", "Аптека", "Химия и гигиена"}
LONGER = {"яйца": 21, "сыр": 21, "сливочное масло": 30, "картошка": 21, "лук": 30, "морковь": 21,
          "чеснок": 30, "свёкла": 21, "капуста": 14, "лимон": 21, "яблоки": 21}
FROZEN_WORDS = ("заморож", "морожен", "קפוא", "frozen")
FROZEN_DAYS = {"Мясо и рыба": 120}


UNIT_WORDS = [
    (r"килограмм\w*|кило\b|кг\b", "кг", 1.0), (r"грамм\w*|гр\b|г\b", "кг", 0.001),
    (r"литр\w*|л\b", "л", 1.0), (r"миллилитр\w*|мл\b", "л", 0.001),
    (r"бутыл\w*|банк\w*|пачк\w*|упаков\w*|упак\b|пакет\w*|штук\w*|шт\b|яиц|яйц\w*|буханк\w*|кочан\w*|пучк\w*|пучок", "шт", 1.0),
]
STEP = {"кг": 0.5, "л": 0.5, "шт": 1}


def parse_amount(text):
    """'Картошка 2 кг' -> ('Картошка', 2.0, 'кг'); 'пол литра молока' -> ('молока', 0.5, 'л')."""
    text = (text or "").strip()
    low = text.lower().replace(",", ".")
    for half, unit in (("полкило", "кг"), ("пол кило", "кг"), ("пол литра", "л"), ("пол-литра", "л"), ("полтора литра", "л")):
        if half in low:
            amount = 1.5 if "полтора" in half else 0.5
            name = re.sub(re.escape(half), "", low).strip(" ,.-—")
            return name or text, amount, unit
    multi = re.search(r"(\d+)\s*[×x\*]\s*(\d+(?:\.\d+)?)\s*(" + "|".join(p for p, _, _ in UNIT_WORDS) + r")", low)
    if multi:
        count, each = int(multi.group(1)), float(multi.group(2))
        for pattern, u, f in UNIT_WORDS:
            if re.fullmatch(pattern, multi.group(3)):
                name = (text[: multi.start()] + text[multi.end():]).strip(" ,.-—")
                return name or text, round(count * each * f, 3), u
    match = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)(?!\s*%|\d)\s*(" + "|".join(p for p, _, _ in UNIT_WORDS) + r")?", low)
    if not match:
        return text, None, None
    number = float(match.group(1))
    unit, factor = "шт", 1.0
    if match.group(2):
        for pattern, u, f in UNIT_WORDS:
            if re.fullmatch(pattern, match.group(2)):
                unit, factor = u, f
                break
    name = (text[: match.start()] + text[match.end():]).strip(" ,.-—×x")
    return name or text, round(number * factor, 3), unit


# average weight of one piece, to buy and count vegetables by the kilo
AVG_KG = {"картошка": 0.2, "лук": 0.15, "морковь": 0.15, "свёкла": 0.3, "помидоры": 0.15, "огурцы": 0.12,
          "перец": 0.2, "кабачок": 0.3, "капуста": 1.5, "фрукты": 0.2, "лимон": 0.12, "чеснок": 0.05}


# what one piece weighs counting the brine/liquid in the jar (net weight on the label)
PIECE_KG = {"солёные огурцы": 0.1, "оливки": 0.008, "маслины": 0.008}
JAR_KG = 0.8
NOT_WRITTEN_OFF = {"соль", "вода", "специи"}


def to_unit(amount, unit, target, group=None):
    """Convert a recipe amount to the pantry unit; None when not comparable."""
    if target == "кг" and group in PIECE_KG and (unit or "").strip().lower() == "шт":
        try:
            return float(amount) * PIECE_KG[group]
        except (TypeError, ValueError):
            return None
    if target == "кг" and group in AVG_KG and (unit or "").strip().lower() in ("шт", "кочан", "головка", "зубчика"):
        try:
            per = AVG_KG[group] if (unit or "").strip().lower() != "зубчика" else 0.005
            return float(amount) * per
        except (TypeError, ValueError):
            return None
    if amount is None:
        return None
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return None
    unit = (unit or "").strip().lower()
    table = {"кг": ("кг", 1), "г": ("кг", 0.001), "л": ("л", 1), "мл": ("л", 0.001), "шт": ("шт", 1),
             "зубчика": ("шт", 0.1), "головка": ("шт", 1), "пучок": ("шт", 1), "пучка": ("шт", 1),
             "кочан": ("шт", 1), "банка": ("шт", 1), "ломтика": ("шт", 0.1), "ломтиков": ("шт", 0.1),
             "ст. л.": ("кг", 0.015), "ч. л.": ("кг", 0.005), "стакан": ("кг", 0.2)}
    if unit in ("ст. л.", "ч. л.", "стакан") and target == "л":
        base = ("л", table[unit][1])
        return amount * base[1]
    base = table.get(unit)
    if not base or base[0] != target:
        return None
    return amount * base[1]


def fmt_amount(amount, unit):
    if amount is None:
        return ""
    if unit == "кг" and amount < 1:
        return f"{round(amount * 1000):g} г"
    if unit == "л" and amount < 1:
        return f"{round(amount * 1000):g} мл"
    return f"{round(amount, 2):g} {unit}"


class Pantry:
    pack_lookup = None  # name -> {'size', 'unit'} from the stores' price files

    def __init__(self, db, lock):
        self.db = db
        self.lock = lock
        with db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pantry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, qty TEXT, category TEXT,
                    source TEXT, price REAL, added_at TEXT, expires_at TEXT);
                CREATE TABLE IF NOT EXISTS receipts_dummy (x INTEGER);
                CREATE TABLE IF NOT EXISTS receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, store TEXT, bought_at TEXT, total REAL,
                    items TEXT, created_at TEXT);
                """
            )
            for col in ("amount REAL", "unit TEXT", "size TEXT", "estimated INTEGER DEFAULT 0", "frozen INTEGER DEFAULT 0"):
                try:
                    conn.execute(f"ALTER TABLE pantry ADD COLUMN {col}")
                except Exception:  # pylint: disable=broad-except
                    pass

    @staticmethod
    def _shelf(name, category):
        low = _norm(name)
        if any(w in low for w in FROZEN_WORDS):
            return FROZEN_DAYS.get(category, 60)
        canon = vocab.canonical(name) or vocab.best_name(name)
        if canon and _norm(canon) in {_norm(k) for k in LONGER}:
            return next(v for k, v in LONGER.items() if _norm(k) == _norm(canon))
        return SHELF_DAYS.get(category, 14)

    def add(self, name, qty="", source="manual", price=None, when=None, amount=None, unit=None, size=None):
        """Add food. Amount comes from explicit amount/unit, or from 'qty' / the name ('картошка 2 кг').
        If the product is already at home, the amounts add up."""
        name = re.sub(r"\s+", " ", (name or "")).strip()
        if " — " in name:
            name, qty = name.split(" — ", 1)
        if amount is None:
            parsed_name, amount, unit = parse_amount(f"{name} {qty or ''}")
            if amount is not None:
                name = parsed_name
        name = name.strip()
        if not name:
            return None
        estimated = 0
        if amount is None and self.pack_lookup:
            pack = self.pack_lookup(name)
            if pack:
                amount, unit, estimated = pack["size"], pack["unit"], 1  # one usual pack
        category = vocab.category_of(name)
        if category in NOT_FOOD:
            return None
        canon = vocab.canonical(name)
        if canon:
            name = canon.capitalize()
        else:
            name = name[:1].upper() + name[1:]
        when = when or datetime.datetime.now()
        expires = when + datetime.timedelta(days=self._shelf(name, category))
        with self.lock, self.db() as conn:
            row = conn.execute("SELECT id, amount, unit FROM pantry WHERE lower(name)=lower(?)", (name,)).fetchone()
            if row:
                new_amount, new_unit = amount, unit
                if amount is not None and row["amount"] is not None and row["unit"] == unit:
                    new_amount = row["amount"] + amount
                elif amount is None:
                    new_amount, new_unit = row["amount"], row["unit"]
                conn.execute("UPDATE pantry SET amount=?, unit=?, size=COALESCE(?, size), source=?, price=COALESCE(?, price),"
                             " added_at=?, expires_at=?, estimated=? WHERE id=?",
                             (new_amount, new_unit, size, source, price, when.isoformat(timespec="seconds"),
                              expires.isoformat(timespec="seconds"), estimated, row["id"]))
                return row["id"]
            cur = conn.execute(
                "INSERT INTO pantry(name, qty, category, source, price, added_at, expires_at, amount, unit, size, estimated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (name, "", category, source, price, when.isoformat(timespec="seconds"),
                 expires.isoformat(timespec="seconds"), amount, unit, size, estimated))
            return cur.lastrowid

    def set_amount(self, item_id, amount, unit=None):
        with self.lock, self.db() as conn:
            if amount is not None and float(amount) <= 0:
                conn.execute("DELETE FROM pantry WHERE id=?", (item_id,))
                return
            if unit:
                conn.execute("UPDATE pantry SET amount=?, unit=?, estimated=0 WHERE id=?", (amount, unit, item_id))
            else:
                conn.execute("UPDATE pantry SET amount=?, estimated=0 WHERE id=?", (amount, item_id))

    def update_by_text(self, text, source="Джарвис"):
        """'молоко 0.5 л' -> set if at home, add otherwise."""
        name, amount, unit = parse_amount(text)
        target = _norm(vocab.canonical(name) or name)
        for it in self.items():
            if _norm(it["name"]).startswith(target[:5]) or target.startswith(_norm(it["name"])[:5]):
                if amount is not None:
                    self.set_amount(it["id"], amount, unit)
                return it["name"]
        self.add(name, source=source, amount=amount, unit=unit)
        return name

    def remove(self, item_id):
        with self.lock, self.db() as conn:
            conn.execute("DELETE FROM pantry WHERE id=?", (item_id,))

    def remove_names(self, names):
        """'молоко закончилось' -> remove by name (stem match)."""
        gone = []
        items = self.items()
        for name in names:
            groups, _ = parse_have(name)
            target = _norm(name)
            for it in items:
                it_groups, _ = parse_have(it["name"])
                if _norm(it["name"]).startswith(target[:5]) or (groups and groups & it_groups):
                    self.remove(it["id"])
                    gone.append(it["name"])
        return sorted(set(gone))

    def edit(self, item_id, name=None, amount=None, unit=None, expires=None, frozen=None):
        """Change a stocked product in place: rename, amount, best-before date, in the freezer or not."""
        with self.lock, self.db() as conn:
            row = conn.execute("SELECT * FROM pantry WHERE id=?", (item_id,)).fetchone()
            if not row:
                return
            row = dict(row)
            fields = {}
            if name and name.strip() and name.strip() != row["name"]:
                fields["name"] = name.strip()
                fields["category"] = vocab.category_of(name.strip())
            if amount is not None:
                fields["amount"], fields["estimated"] = amount, 0
                if unit:
                    fields["unit"] = unit
            category = fields.get("category", row["category"])
            now = datetime.datetime.now()
            if frozen is not None and bool(frozen) != bool(row.get("frozen")):
                fields["frozen"] = 1 if frozen else 0
                days = FROZEN_DAYS.get(category, 60) if frozen else self._shelf(fields.get("name", row["name"]), category)
                fields["expires_at"] = (now + datetime.timedelta(days=days)).isoformat(timespec="seconds")
            if expires:
                fields["expires_at"] = datetime.datetime.fromisoformat(str(expires)[:10] + "T23:59:00").isoformat(timespec="seconds")
            if fields:
                conn.execute(f"UPDATE pantry SET {', '.join(k + '=?' for k in fields)} WHERE id=?", list(fields.values()) + [item_id])

    def items(self):
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM pantry ORDER BY category, name")]
        now = datetime.datetime.now()
        for r in rows:
            try:
                left = (datetime.datetime.fromisoformat(r["expires_at"]) - now).days
            except (TypeError, ValueError):
                left = None
            r["days_left"] = left
            r["expires_date"] = (r.get("expires_at") or "")[:10]
            if not r.get("frozen") and any(w in _norm(r["name"]) for w in FROZEN_WORDS):
                r["frozen"] = 1
            r["amount_text"] = fmt_amount(r.get("amount"), r.get("unit")) + (f" × {r['size']}" if r.get("size") else "")
            r["step"] = STEP.get(r.get("unit"), 1)
            # needs a look: amount unknown, or guessed from a typical pack
            r["check"] = r.get("amount") is None or r.get("estimated") == 2
            per = PIECE_KG.get(next(iter(parse_have(r["name"])[0]), None))
            if per and r.get("unit") == "кг" and r.get("amount"):
                r["amount_text"] += f" (≈{max(1, round(r['amount'] / per))} шт)"
        return rows

    def expire(self):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        with self.lock, self.db() as conn:
            return conn.execute("DELETE FROM pantry WHERE expires_at < ?", (now,)).rowcount

    def text(self):
        return ", ".join(i["name"] for i in self.items() if i.get("amount") is None or i["amount"] > 0)

    def cooked(self, recipe, portions_factor=1.0):
        """Write off what the recipe used from every stocked product with a known amount
        (flour, sugar and oil too). A product with an unknown amount stays and is flagged for a check."""
        log = []
        items = self.items()
        for ing in recipe.get("ingredients") or []:
            name = ing.get("name") or ""
            if ing.get("group") in NOT_WRITTEN_OFF or re.search(r"\bсоль\b|перец молот|специ|приправ|\bвода\b|лавров", name.lower()):
                continue
            ing_he = vocab.lookup(name)
            ing_groups, _ = parse_have(name)
            if ing.get("group"):
                ing_groups.add(ing["group"])
            for it in items:
                groups, _ = parse_have(it["name"])
                same = (ing_groups & groups) or (ing_he and vocab.lookup(it["name"]) == ing_he) \
                    or (vocab.canonical(it["name"]) or it["name"]).lower() == (vocab.canonical(name) or name).lower()
                if not same:
                    continue
                if it.get("amount") is None:
                    self.flag_check(it["id"])
                    log.append(f"{it['name']} — укажи, сколько осталось")
                else:
                    used = to_unit(ing.get("qty"), ing.get("unit"), it.get("unit"), ing.get("group"))
                    if used is None and it.get("unit") == "шт" and ing.get("group") in PIECE_KG:
                        # a jar counted in pieces of jars: 3 pickles out of a jar of ~8
                        try:
                            used = float(ing.get("qty")) * PIECE_KG[ing["group"]] / JAR_KG
                        except (TypeError, ValueError):
                            used = None
                    if used is None:
                        self.flag_check(it["id"])
                        log.append(f"{it['name']} — укажи, сколько осталось")
                        break
                    left = round(it["amount"] - used * portions_factor, 3)
                    self.set_amount(it["id"], left)
                    log.append(f"{it['name']} −{fmt_amount(used * portions_factor, it['unit'])}" + ("" if left > 0 else " (закончилось)"))
                    it["amount"] = left
                break
        return log

    def uses(self, recipe, items=None):
        """Stock items the recipe would take (same matching as write-off)."""
        items = self.items() if items is None else items
        found = []
        for ing in recipe.get("ingredients") or []:
            name = ing.get("name") or ""
            if ing.get("group") in NOT_WRITTEN_OFF or re.search(r"\bсоль\b|перец молот|специ|приправ|\bвода\b|лавров", name.lower()):
                continue
            ing_he = vocab.lookup(name)
            ing_groups, _ = parse_have(name)
            if ing.get("group"):
                ing_groups.add(ing["group"])
            for it in items:
                groups, _ = parse_have(it["name"])
                if (ing_groups & groups) or (ing_he and vocab.lookup(it["name"]) == ing_he) \
                        or (vocab.canonical(it["name"]) or it["name"]).lower() == (vocab.canonical(name) or name).lower():
                    if it not in found:
                        found.append(it)
                    break
        return found

    def flag_check(self, item_id):
        with self.lock, self.db() as conn:
            conn.execute("UPDATE pantry SET estimated=2 WHERE id=?", (item_id,))

    # ---------------- receipts ----------------
    def save_receipt(self, store, bought_at, total, items):
        with self.lock, self.db() as conn:
            conn.execute("INSERT INTO receipts(store, bought_at, total, items, created_at) VALUES (?,?,?,?,?)",
                         (store, bought_at, total, json.dumps(items, ensure_ascii=False),
                          datetime.datetime.now().isoformat(timespec="seconds")))

    def spent_since(self, since):
        with self.db() as conn:
            rows = conn.execute("SELECT store, total, bought_at FROM receipts WHERE bought_at >= ?",
                                (since.isoformat(timespec="seconds"),)).fetchall()
        return [dict(r) for r in rows]
