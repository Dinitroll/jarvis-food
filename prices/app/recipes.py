"""Recipes: base + user recipes, photos from Wikimedia Commons or uploads,
and "I have X, Y, Z — what can I cook" matching."""

import json
import os
import re
import threading
import urllib.parse
import urllib.request

from recipes_data import RECIPES as BASE

UA = "JarvisFood/0.3 (Home Assistant app; https://github.com/Dinitroll/jarvis-food)"

# What people say they have -> ingredient group used in recipes.
GROUP_STEMS = {
    "говядина": ["говяд", "говяж", "телят", "мяс"],
    "курица": ["куриц", "курин", "курочк", "цыпл", "бедр", "бедрыш", "грудк", "окороч", "голен", "крыл", "пулк"],
    "фарш": ["фарш"],
    "рыба": ["рыб", "тилап", "мерлуз", "лосос", "амнон", "треск"],
    "сосиски": ["сосис", "сардел", "колбаск"],
    "колбаса": ["колбас"],
    "яйца": ["яйц", "яич"],
    "молоко": ["молок"],
    "творог": ["творог", "коттедж", "гвина"],
    "сыр": ["сыр"],
    "сметана": ["сметан"],
    "сливки": ["сливк"],
    "кефир": ["кефир", "лебен", "ряженк"],
    "рис": ["рис"],
    "гречка": ["греч"],
    "макароны": ["макарон", "спагет", "лапш", "вермиш", "паста", "пасту", "рожк"],
    "картошка": ["картош", "картоф"],
    "лук": ["лук"],
    "морковь": ["морков"],
    "свёкла": ["свекл", "буряк"],
    "капуста": ["капуст"],
    "помидоры": ["помидор", "томат", "черри"],
    "огурцы": ["огур"],
    "перец": ["перец", "перц", "болгар"],
    "чеснок": ["чеснок"],
    "горох": ["горох"],
    "горошек": ["горошек"],
    "чечевица": ["чечев"],
    "грибы": ["гриб", "шампин"],
    "мука": ["мук"],
    "овсянка": ["овсян", "геркулес"],
    "хлеб": ["хлеб", "батон", "булк", "лаваш", "пит"],
    "кабачок": ["кабач", "цукин"],
    "фрукты": ["банан", "яблок", "фрукт"],
    "лимон": ["лимон"],
    "майонез": ["майонез"],
    "сухари": ["сухар", "панировк"],
    "зелень": ["зелен", "укроп", "петруш", "кинз"],
    "баклажан": ["баклажан"], "тыква": ["тыкв"], "батат": ["батат"], "фасоль": ["фасол"], "нут": ["нут"],
    "кукуруза": ["кукуруз"], "шпинат": ["шпинат"], "брокколи": ["брокол"], "цветная капуста": ["цветн"],
    "индейка": ["индейк"], "свинина": ["свин", "шейк"], "авокадо": ["авокад"], "оливки": ["оливк", "маслин"],
}


MEAT_GROUPS = {"говядина", "курица", "фарш", "сосиски", "колбаса"}
ANIMAL_GROUPS = {"яйца", "молоко", "творог", "сыр", "сметана", "сливки", "кефир", "сливочное масло", "майонез"}
HEAVY_GROUPS = {"сливки", "майонез", "сосиски", "колбаса", "сливочное масло", "сухари"}
PRICEY_GROUPS = {"говядина", "рыба", "сливки"}


def _norm(text):
    return (text or "").lower().replace("ё", "е")


def parse_have(text):
    """'курица, рис и морковка' -> {'курица', 'рис', 'морковь'}; plus unknown words."""
    text = _norm(text)
    groups, unknown = set(), []
    for chunk in re.split(r"[,;\n]+|\s+и\s+|\s+да\s+", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "томатн" in chunk:
            groups.add("томатная паста")
            continue
        if "огур" in chunk and ("солен" in chunk or "марин" in chunk or "квашен" in chunk):
            groups.add("солёные огурцы")
            continue
        if "сливочн" in chunk and "масл" in chunk:
            groups.add("сливочное масло")
            continue
        found = False
        for word in chunk.split():
            for group, stems in GROUP_STEMS.items():
                if any(word.startswith(s) for s in stems):
                    groups.add(group)
                    found = True
                    break
        if not found:
            unknown.append(chunk)
    return groups, unknown


class RecipeBook:
    def __init__(self, data_dir, db, meta_get, meta_set):
        self.photo_dir = os.path.join(data_dir, "photos")
        os.makedirs(self.photo_dir, exist_ok=True)
        self.db = db
        self.meta_get = meta_get
        self.meta_set = meta_set
        self.lock = threading.Lock()
        with db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS user_recipes (id TEXT PRIMARY KEY, data TEXT)")

    # ---------------- recipes ----------------
    def all(self):
        with self.db() as conn:
            user = [json.loads(r["data"]) for r in conn.execute("SELECT data FROM user_recipes")]
        ids = {r["id"] for r in user}
        return user + [r for r in BASE if r["id"] not in ids]

    def get(self, rid):
        return next((r for r in self.all() if r["id"] == rid), None)

    def find_by_name(self, name):
        name = _norm(name)
        recipes = self.all()
        exact = [r for r in recipes if _norm(r["name"]) == name]
        if exact:
            return exact[0]
        return next((r for r in recipes if name and (name in _norm(r["name"]) or _norm(r["name"]) in name)), None)

    def save_user(self, recipe):
        if not recipe.get("name") or not recipe.get("ingredients"):
            raise ValueError("нужны name и ingredients")
        rid = recipe.get("id") or re.sub(r"[^a-z0-9а-я]+", "_", _norm(recipe["name"])).strip("_")
        clean = {
            "id": rid,
            "name": recipe["name"],
            "photo_q": recipe.get("photo_q") or recipe["name"],
            "tags": recipe.get("tags") or ["второе"],
            "meals": recipe.get("meals") or ["lunch", "dinner"],
            "minutes": int(recipe.get("minutes") or 40),
            "servings": int(recipe.get("servings") or 4),
            "days": int(recipe.get("days") or 1),
            "equipment": recipe.get("equipment") or ["плита"],
            "ingredients": [self._ingredient(i) for i in recipe["ingredients"] if (i.get("name") or "").strip()],
            "steps": [self._step(st) for st in recipe.get("steps") or [] if st],
            "user": True,
        }
        with self.db() as conn:
            conn.execute("INSERT OR REPLACE INTO user_recipes(id, data) VALUES (?, ?)",
                         (rid, json.dumps(clean, ensure_ascii=False)))
        return clean

    @staticmethod
    def _ingredient(i):
        import vocab  # pylint: disable=import-outside-toplevel
        name = (i.get("name") or "").strip()
        group = i.get("group") or (sorted(parse_have(name)[0]) or [""])[0]
        staple = group in ("соль", "масло", "специи", "сахар", "сода") or any(
            w in _norm(name) for w in ("соль", "перец молот", "специ", "растительное масло", "по вкусу"))
        qty = i.get("qty", "")
        try:
            qty = float(str(qty).replace(",", ".")) if str(qty).strip() else ""
            qty = int(qty) if qty != "" and qty == int(qty) else qty
        except ValueError:
            pass
        return {"name": name[:1].upper() + name[1:], "qty": qty, "unit": i.get("unit", ""),
                "he": i.get("he") or vocab.lookup(name) or "",
                "group": "специи" if staple and not i.get("group") else group,
                "main": bool(i.get("main", not staple))}

    @staticmethod
    def _step(st):
        if isinstance(st, dict):
            return {"text": st.get("text", ""), "timer": int(st.get("timer") or 0)}
        text = str(st).strip()
        match = re.search(r"(\d+)\s*(?:мин|минут)", text)
        return {"text": text, "timer": int(match.group(1)) if match else 0}

    def delete_user(self, rid):
        with self.db() as conn:
            conn.execute("DELETE FROM user_recipes WHERE id=?", (rid,))

    @staticmethod
    def flags(recipe):
        """Diet and convenience labels worked out from the ingredients."""
        ings = recipe.get("ingredients") or []
        groups = {i.get("group") for i in ings}
        main = {i.get("group") for i in ings if i.get("main")}
        names = " ".join(_norm(i.get("name")) for i in ings)
        meat = bool(groups & MEAT_GROUPS) or any(w in names for w in ("мяс", "бекон", "ветчин", "свин", "индейк"))
        fish = "рыба" in groups or any(w in names for w in ("рыб", "лосос", "тунец", "тунц", "сельд", "креветк"))
        animal = bool(groups & ANIMAL_GROUPS) or any(w in names for w in ("сыр", "сливочн", "мёд", "мед ", "сметан", "яйц"))
        heavy = bool(groups & HEAVY_GROUPS) or any(w in names for w in ("майонез", "сливк", "бекон", "сухар"))
        steps = " ".join(_norm(s.get("text")) for s in recipe.get("steps") or [])
        fried = any(w in steps for w in ("обжарь в масле", "во фритюре", "панир"))
        equipment = {_norm(e) for e in recipe.get("equipment") or []}
        out = []
        if (recipe.get("minutes") or 999) <= 30:
            out.append("быстрые")
        if meat:
            out.append("мясные")
        if "курица" in groups:
            out.append("с курицей")
        if groups & {"говядина", "фарш"}:
            out.append("говядина и фарш")
        if fish:
            out.append("рыба")
        if not meat and not fish:
            out.append("вегетарианские")
        if not meat and not fish and not animal:
            out.append("веганские")
        if not heavy and not fried and not (main & {"макароны", "мука", "хлеб", "колбаса", "сосиски"}):
            out.append("лёгкие")
        if not (groups & PRICEY_GROUPS):
            out.append("бюджетные")
        if (recipe.get("days") or 1) >= 2:
            out.append("на 2 дня")
        if any("духов" in e for e in equipment):
            out.append("в духовке")
        else:
            out.append("без духовки")
        if any("мультивар" in e or "аэрогрил" in e for e in equipment):
            out.append("мультиварка / аэрогриль")
        return out

    @classmethod
    def summary(cls, recipe):
        out = {k: recipe.get(k) for k in ("id", "name", "tags", "meals", "minutes", "servings", "days", "user")}
        out["flags"] = cls.flags(recipe)
        out["n_ingredients"] = len([i for i in recipe.get("ingredients") or [] if i.get("main")])
        return out

    # ---------------- what can I cook ----------------
    def suggest(self, have_text, dislikes=(), limit=6):
        have, unknown = parse_have(have_text)
        dislikes = [_norm(d) for d in dislikes if d]
        out = []
        for recipe in self.all():
            names = " ".join(_norm(i["name"]) for i in recipe["ingredients"])
            if any(d and d in names for d in dislikes):
                continue
            main = {i["group"] for i in recipe["ingredients"] if i.get("main")}
            if not main:
                continue
            got = main & have
            if not got:
                continue
            missing = [i["name"] for i in recipe["ingredients"] if i.get("main") and i["group"] not in have]
            out.append({**self.summary(recipe), "have": sorted(got), "missing": missing,
                        "score": len(got) / len(main)})
        out.sort(key=lambda r: (len(r["missing"]), -r["score"], r["minutes"]))
        return {"have": sorted(have), "unknown": unknown, "recipes": out[:limit]}

    # ---------------- photos ----------------
    def photo_path(self, rid):
        return os.path.join(self.photo_dir, re.sub(r"[^\w-]", "_", rid) + ".jpg")

    def photo_info(self, rid):
        return (self.meta_get("photos", {}) or {}).get(rid)

    def _set_info(self, rid, info):
        with self.lock:
            photos = self.meta_get("photos", {}) or {}
            if info is None:
                photos.pop(rid, None)
            else:
                photos[rid] = info
            self.meta_set("photos", photos)

    def save_upload(self, rid, data):
        with open(self.photo_path(rid), "wb") as fh:
            fh.write(data)
        self._set_info(rid, {"source": "upload", "author": "свои фото", "index": -1})

    def ensure_photo(self, rid, index=None):
        """Return the local photo path, downloading from Wikimedia Commons if needed."""
        path = self.photo_path(rid)
        if index is None:
            if os.path.exists(path):
                return path
            index = 0
        recipe = self.get(rid)
        if not recipe:
            return None
        query = recipe.get("photo_q") or recipe["name"]
        candidates = self._commons_search(query)
        if not candidates:
            return path if os.path.exists(path) else None
        cand = candidates[index % len(candidates)]
        req = urllib.request.Request(cand["url"], headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        with open(path, "wb") as fh:
            fh.write(data)
        self._set_info(rid, {**cand, "index": index % len(candidates), "source": "wikimedia"})
        return path

    def next_photo(self, rid):
        info = self.photo_info(rid) or {}
        return self.ensure_photo(rid, max(info.get("index", -1), -1) + 1)

    @staticmethod
    def _commons_search(query):
        params = urllib.parse.urlencode({
            "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6,
            "gsrsearch": f"{query} filetype:bitmap", "gsrlimit": 10, "prop": "imageinfo",
            "iiprop": "url|extmetadata|mime", "iiurlwidth": 800,
        })
        req = urllib.request.Request("https://commons.wikimedia.org/w/api.php?" + params,
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        pages = sorted((data.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
        out = []
        for page in pages:
            info = (page.get("imageinfo") or [{}])[0]
            if info.get("mime") not in ("image/jpeg", "image/png"):
                continue
            meta = info.get("extmetadata") or {}
            author = re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value", "")).strip()
            out.append({
                "url": info.get("thumburl") or info.get("url"),
                "page": info.get("descriptionurl"),
                "author": author[:80],
                "license": (meta.get("LicenseShortName") or {}).get("value", ""),
            })
        return out
