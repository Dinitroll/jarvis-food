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
NOT_FOOD = {"Химия и гигиена", "Аптека"}
LONGER = {"яйца": 21, "сыр": 21, "сливочное масло": 30, "картошка": 21, "лук": 30, "морковь": 21,
          "чеснок": 30, "свёкла": 21, "капуста": 14, "лимон": 21, "яблоки": 21}
FROZEN_WORDS = ("заморож", "קפוא", "frozen")


class Pantry:
    def __init__(self, db, lock):
        self.db = db
        self.lock = lock
        with db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pantry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, qty TEXT, category TEXT,
                    source TEXT, price REAL, added_at TEXT, expires_at TEXT);
                CREATE TABLE IF NOT EXISTS receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, store TEXT, bought_at TEXT, total REAL,
                    items TEXT, created_at TEXT);
                """
            )

    @staticmethod
    def _shelf(name, category):
        low = _norm(name)
        if any(w in low for w in FROZEN_WORDS):
            return 60
        canon = vocab.canonical(name) or vocab.best_name(name)
        if canon and _norm(canon) in {_norm(k) for k in LONGER}:
            return next(v for k, v in LONGER.items() if _norm(k) == _norm(canon))
        return SHELF_DAYS.get(category, 14)

    def add(self, name, qty="", source="manual", price=None, when=None):
        name = re.sub(r"\s+", " ", (name or "").split(" — ")[0]).strip()
        if not name:
            return None
        category = vocab.category_of(name)
        if category in NOT_FOOD:
            return None
        canon = vocab.canonical(name)
        if canon:
            name = canon.capitalize()
        when = when or datetime.datetime.now()
        expires = when + datetime.timedelta(days=self._shelf(name, category))
        with self.lock, self.db() as conn:
            # same product already at home: refresh it instead of a duplicate row
            row = conn.execute("SELECT id FROM pantry WHERE lower(name)=lower(?)", (name,)).fetchone()
            if row:
                conn.execute("UPDATE pantry SET qty=?, source=?, price=COALESCE(?, price), added_at=?, expires_at=? WHERE id=?",
                             (qty, source, price, when.isoformat(timespec="seconds"),
                              expires.isoformat(timespec="seconds"), row["id"]))
                return row["id"]
            cur = conn.execute(
                "INSERT INTO pantry(name, qty, category, source, price, added_at, expires_at) VALUES (?,?,?,?,?,?,?)",
                (name, qty, category, source, price, when.isoformat(timespec="seconds"),
                 expires.isoformat(timespec="seconds")))
            return cur.lastrowid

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
        return rows

    def expire(self):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        with self.lock, self.db() as conn:
            return conn.execute("DELETE FROM pantry WHERE expires_at < ?", (now,)).rowcount

    def text(self):
        return ", ".join(i["name"] for i in self.items())

    def cooked(self, recipe):
        """Write off the main fresh ingredients of a cooked recipe."""
        main = {i.get("group") for i in recipe.get("ingredients") or [] if i.get("main")}
        gone = []
        for it in self.items():
            groups, _ = parse_have(it["name"])
            if groups & main and it["category"] not in ("Крупы и бакалея",):
                self.remove(it["id"])
                gone.append(it["name"])
        return gone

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
