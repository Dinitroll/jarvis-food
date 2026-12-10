"""Weekly menu: build from recipes and settings, estimate cost with real prices,
fit the budget, and turn the approved menu into a shopping list minus the pantry."""

import datetime
import math
import re
import random

from pantry import to_unit, fmt_amount, AVG_KG
import re

import vocab
from recipes import parse_have, _norm


def product_name(name):
    """'Хлеб к подаче', 'Белый хлеб' -> 'Хлеб'; 'Сметана или варенье к подаче' -> 'Сметана'."""
    clean = re.sub(r"\(.*?\)", "", name or "")
    clean = re.sub(r"\b(к подаче|для подачи|по вкусу|для жарки|для смазки)\b", "", clean, flags=re.I)
    clean = re.split(r"\s+или\s+", clean, flags=re.I)[0]
    clean = re.sub(r"\bв собственном$", "в собственном соку", clean.strip())
    clean = re.sub(r"\s+", " ", clean).strip(" ,.")
    if re.search(r"соку|консерв|маринов|солён|солен|копч|заморож|сушён|сушен", clean, re.I):
        return clean[:1].upper() + clean[1:]  # a different product than the fresh one
    canon = vocab.canonical(clean)
    if not canon:
        best = vocab.best_name(clean)
        if best:
            stems = [vocab._stem(w) for w in _norm(best).split()]  # pylint: disable=protected-access
            extra = [w for w in _norm(clean).split() if not any(w.startswith(st) for st in stems)]
            # 'Рис арборио' stays itself; 'Лук репчатый', 'Хлеб белый' become the plain product
            if all(w in FILLERS or re.fullmatch(r"\d+%?", w) for w in extra):
                canon = best
    if canon:
        # synonyms (хлеб / батон, яйца / яйцо) -> one name
        he = vocab.PRODUCTS.get(canon)
        canon = next((k for k, v in vocab.PRODUCTS.items() if v == he), canon) if he else canon
        return canon.capitalize()
    return clean[:1].upper() + clean[1:]


FILLERS = {"к", "подаче", "репчатый", "репчатого", "белокочанная", "белокочанной", "болгарский", "болгарского",
           "свежий", "свежая", "свежие", "свежего", "свежей", "тонкая", "тонкой", "твёрдый", "твердый", "на", "кости",
           "без", "кости", "крупный", "крупная", "мелкий", "белый", "белая", "белого", "зелень", "длиннозёрный",
           "длиннозерный", "колотый", "красная", "красный", "сладкий", "лопатка", "(лопатка)", "кочан", "головка",
           "пучок", "свежей", "охлаждённое", "охлажденное", "домашний", "обычный", "простой"}

MEAL_NAMES = {"breakfast": "Завтрак", "lunch": "Обед", "dinner": "Ужин"}
DAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
STAPLE_GROUPS = {"соль", "масло", "специи", "сахар", "сода"}


def menu_start(settings, today=None):
    """First day of the menu: the shopping day (or the day after when shopping is in the evening)."""
    today = today or datetime.date.today()
    py_day = (int(settings.get("shopping_day", 5)) - 1) % 7
    ahead = (py_day - today.weekday()) % 7
    shop = today + datetime.timedelta(days=ahead)
    return shop, shop + datetime.timedelta(days=1 if settings.get("shopping_time") == "вечер" else 0)


def family_portions(settings):
    return max(1.0, float(settings.get("adults", 2)) + 0.6 * float(settings.get("kids", 0)))


def parse_pack(qty, unit_text, name=""):
    """Pack size of a shelf product from the chain's Quantity / UnitOfMeasure fields:
    ('1.00', 'ק"ג') -> (1, 'кг'); ('500', '100 גרם') -> (0.5, 'кг'); ('200', '100 מ"ל') -> (0.2, 'л');
    ('12', 'יחידה') -> (12, 'шт')."""
    try:
        q = float(str(qty or "").replace(",", "."))
    except ValueError:
        q = 0
    u = unit_text or ""
    if q > 0:
        if any(w in u for w in ('ק"ג', "קילו", "קג")):
            return (q, "кг") if q <= 25 else (q / 1000, "кг")
        if any(w in u for w in ("גרם", "גר", "ג'")):
            return (q / 1000, "кг") if q >= 5 else None
        if any(w in u for w in ('מ"ל', "מל", "מיליליטר")):
            return (q / 1000, "л") if q >= 5 else None
        if "ליטר" in u:
            return (q, "л") if q <= 20 else (q / 1000, "л")
        if "יח" in u and q > 1:
            return (q, "шт")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(ק\"ג|קילו|גרם|גר'?|ג'|ליטר|ל'|מ\"ל|מל|יח'?)", name or "")
    if m:
        v, w = float(m.group(1)), m.group(2)
        if w.startswith("ק"):
            return (v, "кг")
        if w.startswith("ג"):
            return (v / 1000, "кг")
        if w.startswith("מ"):
            return (v / 1000, "л")
        if w.startswith("ל"):
            return (v, "л")
        if w.startswith("י") and v > 1:
            return (v, "шт")
    return None


# staples where the shelf has many odd packs (sachets, gift boxes)
PACK_OVERRIDES = {"סוכר": (1.0, "кг"), "מלח": (1.0, "кг"), "קמח": (1.0, "кг"), "כוסמת": (1.0, "кг"),
                  "שמן קנולה": (1.0, "л"), "שמן חמניות": (1.0, "л"), "שמן זית": (0.75, "л")}


def pack_label(size, unit):
    return fmt_amount(size, unit)


class Planner:
    def __init__(self, book, search, pantry, manual_prices):
        self.book = book
        self.search = search          # search(hebrew, limit) -> products
        self.pantry = pantry
        self.manual_prices = manual_prices  # () -> [{name, price, unit, store}]
        self._price_cache = {}
        self._pack_cache = {}

    # ---------------- packs: how a product is sold ----------------
    def pack_for(self, hebrew):
        """The usual pack of a product in the user's stores, from the price files:
        {'size', 'unit', 'label'}; None when it is sold by weight or unknown."""
        if not hebrew:
            return None
        mine = self.learned(hebrew) if getattr(self, "learned", None) else None
        if mine:
            return {"size": mine["size"], "unit": mine["unit"], "label": pack_label(mine["size"], mine["unit"])}
        if hebrew in PACK_OVERRIDES:
            size, unit = PACK_OVERRIDES[hebrew]
            return {"size": size, "unit": unit, "label": pack_label(size, unit)}
        # fresh vegetables and fruit are bought by weight
        ru = next((k for k, v in vocab.PRODUCTS.items() if v == hebrew), None)
        if ru and vocab.CATEGORY.get(ru) == "Овощи и фрукты":
            return None
        if hebrew in self._pack_cache:
            return self._pack_cache[hebrew]
        found = [p for p in self.search(hebrew, 60) if p.get("match", 2) >= 2 and p.get("starts", True) and not p.get("manual")]
        result = None
        if found:
            weighted = sum(1 for p in found if p.get("weighted"))
            if weighted * 2 < len(found):
                sizes = {}
                for p in found:
                    if p.get("weighted"):
                        continue
                    pk = parse_pack(p.get("quantity"), p.get("unit"), p.get("name"))
                    if pk:
                        key = (round(pk[0], 3), pk[1])
                        sizes[key] = sizes.get(key, 0) + 1
                if sizes:
                    (size, unit), _n = max(sizes.items(), key=lambda kv: (kv[1], -kv[0][0]))
                    result = {"size": size, "unit": unit, "label": pack_label(size, unit)}
        self._pack_cache[hebrew] = result
        return result

    def reset_caches(self):
        self._price_cache.clear()
        self._pack_cache.clear()

    def round_to_packs(self, amount, unit, hebrew):
        """1.3 кг of flour -> 2 packs of 1 кг. Units кг and л are treated as equal (water-like food)."""
        pack = self.pack_for(hebrew)
        if not pack or amount is None or unit is None:
            return None
        same = pack["unit"] == unit or {pack["unit"], unit} == {"кг", "л"}
        if not same:
            return None
        n = max(1, math.ceil(amount / pack["size"] - 0.05))
        text = pack["label"] if n == 1 else f"{n} × {pack['label']}"
        return {"packs": n, "amount": n * pack["size"], "unit": pack["unit"], "text": text}

    # ---------------- prices ----------------
    def unit_price(self, hebrew):
        """(price, base) where base is 'кг', 'л', 'шт' or 'pack' (price of the cheapest pack)."""
        if not hebrew:
            return None
        if hebrew in self._price_cache:
            return self._price_cache[hebrew]
        found = [p for p in self.search(hebrew, 30) if p.get("match", 2) >= 2 and not p.get("manual")]
        best = None
        for prod in found:
            offer = prod["offers"][0]
            unit = (prod.get("unit") or "")
            if prod.get("weighted"):
                cand = (offer["price"], "кг")
            elif offer.get("unit_price"):
                factor = 10 if "100" in unit else 1
                base = "л" if any(w in unit for w in ("ליטר", 'מ"ל', "מל")) else "кг" if any(
                    w in unit for w in ("גרם", "קילו", 'ק"ג', "גר")) else "шт"
                cand = (offer["unit_price"] * factor, base)
            else:
                cand = (offer["price"], "pack")
            if best is None or (cand[1] != "pack" and (best[1] == "pack" or cand[0] < best[0])):
                best = cand
        self._price_cache[hebrew] = best
        return best

    def ingredient_cost(self, ing, scale=1.0):
        if ing.get("group") in STAPLE_GROUPS:
            return 0.0
        price = self.unit_price(ing.get("he"))
        if not price:
            return 0.0
        value, base = price
        if base == "pack":
            return value
        amount = to_unit(ing.get("qty"), ing.get("unit"), base)
        if amount is None:
            return value if base == "шт" else value * 0.5
        return value * amount * scale

    def recipe_cost(self, recipe, scale=1.0):
        return round(sum(self.ingredient_cost(i, scale) for i in recipe.get("ingredients") or []), 1)

    # ---------------- building ----------------
    def _ok(self, recipe, settings):
        names = " ".join(_norm(i["name"]) for i in recipe.get("ingredients") or [])
        if any(_norm(d) and _norm(d) in names for d in settings.get("dislikes") or []):
            return False
        have = " ".join(_norm(e) for e in settings.get("equipment") or ["плита"])
        for eq in recipe.get("equipment") or []:
            word = _norm(eq).split()[0][:5]
            if word and word not in have and word not in ("плита", "казан"):
                return False
        return True

    def _pantry_score(self, recipe, pantry_groups, expiring):
        main = {i.get("group") for i in recipe.get("ingredients") or [] if i.get("main")}
        return 2 * len(main & expiring) + len(main & pantry_groups)

    def scale_for(self, recipe, settings, days_covered=1, double=False):
        portions = family_portions(settings) * days_covered
        return max(0.5, portions / max(1, recipe.get("servings") or 4))

    def build(self, settings, seed=None):
        rng = random.Random(seed)
        shop_day, start = menu_start(settings)
        recipes = [r for r in self.book.all() if self._ok(r, settings)]
        pantry_items = self.pantry.items()
        pantry_groups, expiring = set(), set()
        for it in pantry_items:
            groups, _ = parse_have(it["name"])
            pantry_groups |= groups
            if it.get("days_left") is not None and it["days_left"] <= 3:
                expiring |= groups
        max_min = int(settings.get("max_cook_minutes") or 60)

        def pool(meal, tags):
            out = [r for r in recipes if meal in (r.get("meals") or []) and set(r.get("tags") or []) & tags]
            quick = [r for r in out if (r.get("minutes") or 0) <= max_min * 1.5]
            return quick or out

        breakfasts = pool("breakfast", {"завтрак"})
        soups = pool("lunch", {"суп"})
        mains = pool("dinner", {"второе"})
        used = {}

        def pick(candidates, avoid=()):
            scored = []
            for r in candidates:
                if r["id"] in avoid:
                    continue
                score = self._pantry_score(r, pantry_groups, expiring) * 3 - used.get(r["id"], 0) * 5 + rng.random() * 2
                scored.append((score, r))
            if not scored:
                return None
            scored.sort(key=lambda x: -x[0])
            choice = scored[0][1]
            used[choice["id"]] = used.get(choice["id"], 0) + 1
            return choice

        days = []
        for n in range(7):
            date = start + datetime.timedelta(days=n)
            # settings keys: '0'=Sunday … '6'=Saturday
            key = str((date.weekday() + 1) % 7)
            days.append({"date": date.isoformat(), "label": f"{DAY_NAMES[date.weekday()]} {date.day}",
                         "meals": {m: None for m in (settings.get("meals") or {}).get(key, ["lunch", "dinner"])}})

        two_days = bool(settings.get("cook_for_two_days", True))
        leftovers = bool(settings.get("lunch_from_leftovers", True))
        prev_dinner = None
        carry_dinner = None
        carry_soup = None
        for n, day in enumerate(days):
            meals = day["meals"]
            if "breakfast" in meals:
                r = pick(breakfasts, avoid=[days[n - 1]["meals"].get("breakfast", {}) and days[n - 1]["meals"]["breakfast"]["id"]] if n else [])
                if r:
                    meals["breakfast"] = self._slot(r, cook=True)
            if "dinner" in meals:
                if carry_dinner:
                    meals["dinner"] = self._slot(carry_dinner, cook=False, note="вчерашнее")
                    carry_dinner = None
                else:
                    r = pick(mains, avoid=[prev_dinner["id"]] if prev_dinner else [])
                    if r:
                        meals["dinner"] = self._slot(r, cook=True)
                        if two_days and (r.get("days") or 1) >= 2 and n < len(days) - 1:
                            carry_dinner = r
                prev_dinner = meals["dinner"] and self.book.get(meals["dinner"]["id"])
            if "lunch" in meals:
                if leftovers and n > 0 and (days[n - 1]["meals"].get("dinner") or {}).get("cook"):
                    src = days[n - 1]["meals"]["dinner"]
                    meals["lunch"] = {**{k: v for k, v in src.items() if k not in ("cost",)}, "cook": False, "note": "остатки ужина"}
                else:
                    if carry_soup:
                        meals["lunch"] = self._slot(carry_soup, cook=False, note="суп на 2 дня")
                        carry_soup = None
                    else:
                        r = pick(soups or mains)
                        if r:
                            meals["lunch"] = self._slot(r, cook=True)
                            if (r.get("days") or 1) >= 2 and n < len(days) - 1:
                                carry_soup = r
        plan = {"shop_day": shop_day.isoformat(), "start": start.isoformat(), "days": days}
        self.price(plan, settings)
        self.fit_budget(plan, settings, rng)
        return plan

    @staticmethod
    def _slot(recipe, cook=True, note=None):
        return {"id": recipe["id"], "name": recipe["name"], "minutes": recipe.get("minutes"),
                "cook": cook, "note": note}

    # ---------------- cost and budget ----------------
    def cooking_events(self, plan):
        """Each time a dish is cooked: (day index, meal, recipe, meals it feeds).
        Later slots with the same dish and cook=False (leftovers, 2-day pots) eat from it."""
        events = []
        days = plan["days"]
        order = [(n, m) for n, d in enumerate(days) for m in ("breakfast", "lunch", "dinner") if d["meals"].get(m)]
        for i, (n, meal) in enumerate(order):
            slot = days[n]["meals"][meal]
            if not slot.get("cook"):
                continue
            recipe = self.book.get(slot["id"])
            if not recipe:
                continue
            feeds = 1
            for n2, m2 in order[i + 1:]:
                s2 = days[n2]["meals"][m2]
                if s2["id"] != slot["id"]:
                    continue
                if s2.get("cook"):
                    break
                feeds += 1
            events.append((n, meal, recipe, feeds, False))
        return events

    def price(self, plan, settings):
        total = 0.0
        for n, meal, recipe, covers, double in self.cooking_events(plan):
            cost = self.recipe_cost(recipe, self.scale_for(recipe, settings, covers, double))
            plan["days"][n]["meals"][meal]["cost"] = cost
            total += cost
        plan["total"] = round(total, 0)
        plan["budget"] = settings.get("budget")
        return plan["total"]

    def fit_budget(self, plan, settings, rng):
        budget = float(settings.get("budget") or 0)
        if not budget:
            return
        for _ in range(12):
            if plan["total"] <= budget:
                return
            events = sorted(self.cooking_events(plan), key=lambda e: -(plan["days"][e[0]]["meals"][e[1]].get("cost") or 0))
            if not events:
                return
            n, meal, recipe, _covers, _double = events[0]
            cheaper = self.alternatives(plan, n, meal, settings, cheaper_than=plan["days"][n]["meals"][meal].get("cost"))
            if not cheaper:
                return
            self.replace(plan, n, meal, cheaper[0]["id"], settings)

    def alternatives(self, plan, n, meal, settings, cheaper_than=None, limit=12, any_meal=False):
        n, meal = self.source_slot(plan, n, meal)
        current = plan["days"][n]["meals"].get(meal) or {}
        tags = {"breakfast": {"завтрак"}, "lunch": {"суп", "второе"}, "dinner": {"второе"}}[meal]
        out = []
        for r in self.book.all():
            if r["id"] == current.get("id"):
                continue
            if not any_meal and (meal not in (r.get("meals") or []) or not (set(r.get("tags") or []) & tags)):
                continue
            if not self._ok(r, settings):
                continue
            cost = self.recipe_cost(r, self.scale_for(r, settings))
            if cheaper_than is not None and cost >= cheaper_than:
                continue
            out.append({"id": r["id"], "name": r["name"], "minutes": r.get("minutes"), "cost": cost,
                        "fits": meal in (r.get("meals") or []) and bool(set(r.get("tags") or []) & tags)})
        out.sort(key=lambda x: (not x["fits"], x["cost"]))
        return out[:limit]

    def source_slot(self, plan, n, meal):
        """For a leftover slot, the (day, meal) where that dish was cooked."""
        days = plan["days"]
        slot = days[n]["meals"].get(meal)
        if not slot or slot.get("cook"):
            return n, meal
        order = [(i, m) for i, d in enumerate(days) for m in ("breakfast", "lunch", "dinner") if d["meals"].get(m)]
        pos = order.index((n, meal))
        for i, m in reversed(order[:pos]):
            s2 = days[i]["meals"][m]
            if s2["id"] == slot["id"] and s2.get("cook"):
                return i, m
        return n, meal

    def replace(self, plan, n, meal, recipe_id, settings):
        n, meal = self.source_slot(plan, n, meal)
        recipe = self.book.get(recipe_id)
        if not recipe:
            raise ValueError("рецепт не найден")
        days = plan["days"]
        old = days[n]["meals"].get(meal)
        # the slots that ate the old dish as leftovers follow the new one
        days[n]["meals"][meal] = self._slot(recipe, cook=True)
        if old:
            for later in days[n + 1:]:
                for m2, s2 in later["meals"].items():
                    if s2 and s2["id"] == old["id"] and not s2.get("cook"):
                        later["meals"][m2] = {**s2, "id": recipe["id"], "name": recipe["name"],
                                              "minutes": recipe.get("minutes")}
        self.price(plan, settings)
        return plan

    # ---------------- shopping list ----------------
    def shopping_list(self, plan, settings):
        need = {}
        for _n, _meal, recipe, covers, double in self.cooking_events(plan):
            scale = self.scale_for(recipe, settings, covers, double)
            for ing in recipe.get("ingredients") or []:
                if ing.get("group") in STAPLE_GROUPS:
                    continue
                title = product_name(ing["name"])
                key = _norm(title)
                base = None
                for b in ("кг", "л", "шт"):
                    amount = to_unit(ing.get("qty"), ing.get("unit"), b, ing.get("group"))
                    if amount is not None:
                        base = b
                        break
                entry = need.setdefault(key, {"name": title, "he": ing.get("he"),
                                              "group": ing.get("group"), "amount": 0.0, "unit": base,
                                              "dishes": [], "other_units": []})
                if base and entry["unit"] in (None, base):
                    entry["unit"] = base
                    entry["amount"] += amount * scale
                elif ing.get("qty"):
                    entry["other_units"].append(f"{ing['qty']} {ing.get('unit', '')}".strip())
                if recipe["name"] not in entry["dishes"]:
                    entry["dishes"].append(recipe["name"])
        # minus what is at home
        home = self.pantry.items()
        out = []
        for entry in need.values():
            groups = {entry["group"]} if entry["group"] else parse_have(entry["name"])[0]
            have = [h for h in home if groups & parse_have(h["name"])[0]]
            if have and any(h.get("amount") is None for h in have):
                continue  # at home, amount unknown -> assume enough
            for h in have:
                if h.get("unit") == entry["unit"] and h.get("amount"):
                    entry["amount"] -= h["amount"]
            if entry["unit"] and entry["amount"] <= 0.05 and not entry["other_units"]:
                continue
            packed = self.round_to_packs(entry["amount"], entry["unit"], entry.get("he")) if entry["unit"] else None
            if packed:
                entry["amount"], entry["unit"] = packed["amount"], packed["unit"]
                entry["amount_text"] = packed["text"]
                out.append(entry)
                continue
            if entry["unit"] == "шт":
                entry["amount"] = math.ceil(entry["amount"] - 0.05)
            elif entry["unit"]:
                entry["amount"] = math.ceil(entry["amount"] * 10) / 10
            entry["amount_text"] = fmt_amount(entry["amount"], entry["unit"]) if entry["unit"] else ", ".join(entry["other_units"])
            out.append(entry)
        return out
