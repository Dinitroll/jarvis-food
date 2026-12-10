"""Where each Israeli chain publishes its price files (price-transparency law)
and how to list and download them. Standard library only.

A source has list_files() -> [{"name", "url"}] and fetch(entry) -> bytes.
Sources that can list one store directly also have files_for_store(store_id).
"""

import datetime
import ftplib
import html
import http.cookiejar
import io
import json
import re
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (X11; Linux aarch64) JarvisFood/0.8"


class Http:
    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def get(self, url, timeout=120):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with self.opener.open(req, timeout=timeout) as resp:
            return resp.read()

    def text(self, url, timeout=60):
        return self.get(url, timeout).decode("utf-8", errors="replace")


def _strip(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def _rows(page):
    for row in re.findall(r"(?is)<tr[^>]*>(.*?)</tr>", page):
        yield re.findall(r"(?is)<td[^>]*>(.*?)</td>", row)


def _href(cell):
    match = re.search(r'(?i)href="([^"]+)"', cell or "")
    return html.unescape(match.group(1)) if match else None


# --------------------------------------------------------------------------
class Cerberus:
    """url.retail.publishedprices.co.il FTP."""

    host = "url.retail.publishedprices.co.il"

    def __init__(self, username, password=""):
        self.username, self.password = username, password

    def _connect(self):
        ftp = ftplib.FTP_TLS(self.host, timeout=180)
        ftp.trust_server_pasv_ipv4_address = True
        ftp.login(self.username, self.password)
        return ftp

    @staticmethod
    def _close(ftp):
        try:
            ftp.quit()
        except Exception:  # pylint: disable=broad-except
            ftp.close()

    def list_files(self):
        ftp = self._connect()
        try:
            return [{"name": n, "url": None} for n in ftp.nlst()]
        finally:
            self._close(ftp)

    def fetch(self, entry):
        ftp = self._connect()
        buf = io.BytesIO()
        try:
            ftp.retrbinary("RETR " + entry["name"], buf.write)
        finally:
            self._close(ftp)
        return buf.getvalue()


class HaziHinam:
    base = "https://shop.hazi-hinam.co.il/Prices"

    def __init__(self):
        self.http = Http()

    def _list_type(self, ftype):
        out = []
        today = datetime.date.today()
        for day in (today, today - datetime.timedelta(days=1)):
            first = f"{self.base}?" + urllib.parse.urlencode({"d": day.isoformat(), "t": ftype, "f": "null"})
            page = self.http.text(first)
            total = max([int(p) for p in re.findall(r"[?&]p=(\d+)", page)] or [1])
            for number in range(1, total + 1):
                if number > 1:
                    page = self.http.text(f"{first}&p={number}")
                for cells in _rows(page):
                    if len(cells) < 6:
                        continue
                    name, href = _strip(cells[2]), _href(cells[5])
                    if name and href:
                        out.append({"name": name, "url": urllib.parse.urljoin(first, href)})
            if out:
                break
        return out

    def list_files(self):
        return self._list_type("3") + self._list_type("1")

    def fetch(self, entry):
        return self.http.get(entry["url"], 300)


class Shufersal:
    """prices.shufersal.co.il — can list per store."""

    base = "https://prices.shufersal.co.il/"

    def __init__(self):
        self.http = Http()

    def _list(self, cat, store=None):
        params = {"catID": cat}
        if store is not None:
            params["storeId"] = store
        url = self.base + "FileObject/UpdateCategory?" + urllib.parse.urlencode(params)
        out = []
        for cells in _rows(self.http.text(url)):
            href = _href(cells[0]) if cells else None
            if href:
                name = urllib.parse.urlsplit(href).path.rsplit("/", 1)[-1]
                out.append({"name": name, "url": href})
        return out

    def list_files(self):
        return self._list(5)

    def files_for_store(self, store_id):
        return self._list(2, store_id)

    def fetch(self, entry):
        return self.http.get(entry["url"], 300)


class SuperPharm:
    base = "http://prices.super-pharm.co.il/"

    def __init__(self):
        self.http = Http()

    def _list(self, category, max_pages=40):
        out = []
        first = self.base + "?" + urllib.parse.urlencode({"Category-equals": category})
        page = self.http.text(first)
        total = max([int(p) for p in re.findall(r'data-page="(\d+)"', page)] or [1])
        for number in range(1, min(total, max_pages) + 1):
            if number > 1:
                page = self.http.text(f"{first}&page={number}")
            for cells in _rows(page):
                if len(cells) < 6:
                    continue
                name, href = _strip(cells[1]), _href(cells[5])
                if name and href:
                    out.append({"name": name, "url": urllib.parse.urljoin(self.base, href)})
        return out

    def list_files(self):
        return self._list("Stores", 2) + self._list("PriceFull")

    def fetch(self, entry):
        return self.http.get(entry["url"], 300)


class PublishPrice:
    """prices.<infix>.co.il (Carrefour / Yeinot Bitan, Quik, Mega)."""

    def __init__(self, infix):
        self.base = f"https://prices.{infix}.co.il/"
        self.http = Http()

    def list_files(self):
        page = self.http.text(self.base)
        path = re.search(r"const path = ['\"]?([^'\";\n]*)", page)
        files = re.search(r"const files = (\[.*?\]);?\s*\n", page, re.S)
        if not files:
            return []
        base = self.base.rstrip("/") + ("/" + path.group(1).strip("/") if path and path.group(1).strip("/.") else "")
        return [{"name": f["name"], "url": f"{base}/{f['name']}"} for f in json.loads(files.group(1)) if f.get("name")]

    def fetch(self, entry):
        return self.http.get(entry["url"], 300)


class Laibcatalog:
    """laibcatalog.co.il web API (Victory, H. Cohen, Mahsanei HaShuk)."""

    base = "https://laibcatalog.co.il"

    def __init__(self, chain_ids):
        self.chain_ids = chain_ids
        self.http = Http()

    def list_files(self):
        out = []
        for cid in self.chain_ids:
            try:
                data = json.loads(self.http.text(f"{self.base}/webapi/api/getfiles?edi={cid}", 90))
            except Exception:  # pylint: disable=broad-except
                continue
            for entry in data or []:
                name = entry.get("fileName")
                if name:
                    out.append({"name": name, "url": f"{self.base}/webapi/{cid}/{name}"})
        return out

    def fetch(self, entry):
        return self.http.get(entry["url"], 300)


class Bina:
    """<prefix>.binaprojects.com (King Store, Zol veBegadol, Shuk HaIr, ...)."""

    def __init__(self, prefix, chain_id):
        self.base = f"http://{prefix}.binaprojects.com/"
        self.chain_id = chain_id
        self.http = Http()

    def _list(self, ftype, store=""):
        params = {"_": self.chain_id, "wReshet": "הכל", "WFileType": ftype, "WDate": "", "WStore": store}
        url = self.base + "MainIO_Hok.aspx?" + urllib.parse.urlencode(params)
        try:
            data = json.loads(self.http.text(url))
        except ValueError:
            return []
        return [{"name": e["FileNm"], "url": self.base + "Download.aspx?FileNm=" + urllib.parse.quote(e["FileNm"])}
                for e in data if e.get("FileNm")]

    def list_files(self):
        self.http.text(self.base + "Main.aspx")  # session cookie
        return self._list(1)

    def files_for_store(self, store_id):
        return self._list(4, store_id)

    def fetch(self, entry):
        answer = self.http.get(entry["url"])
        try:
            target = json.loads(answer)[0]["SPath"]
        except (ValueError, KeyError, IndexError, TypeError):
            return answer
        return self.http.get(target, 300)


# --------------------------------------------------------------------------
# id: (Russian name, icon site, factory)
CHAINS = {
    "osherad": ("Ошер Ад", "osherad.co.il", lambda: Cerberus("osherad")),
    "hazihinam": ("Хаци Хинам", "hazi-hinam.co.il", HaziHinam),
    "ramilevy": ("Рами Леви", "rami-levy.co.il", lambda: Cerberus("RamiLevi")),
    "shufersal": ("Шуферсаль", "shufersal.co.il", Shufersal),
    "yohananof": ("Йохананоф", "yochananof.co.il", lambda: Cerberus("yohananof")),
    "tivtaam": ("Тив Таам", "tivtaam.co.il", lambda: Cerberus("TivTaam")),
    "victory": ("Виктори", "victoryonline.co.il", lambda: Laibcatalog(["7290696200003", "7290058103393"])),
    "carrefour": ("Карфур", "carrefour.co.il", lambda: PublishPrice("carrefour")),
    "keshet": ("Кешет Теамим", "keshet-teamim.co.il", lambda: Cerberus("Keshet")),
    "freshmarket": ("Фрешмаркет", "freshmarket.co.il", lambda: Cerberus("freshmarket")),
    "stopmarket": ("Стоп Маркет", "stopmarket.co.il", lambda: Cerberus("Stop_Market")),
    "mahsaniashuk": ("Махсаней ха-Шук", "mck.co.il", lambda: Laibcatalog(["7290661400001", "7290633800006"])),
    "hetcohen": ("Х. Коэн", "", lambda: Laibcatalog(["7290455000004"])),
    "quik": ("Квик", "quik.co.il", lambda: PublishPrice("quik")),
    "cofix": ("Супер Кофикс", "cofix.co.il", lambda: Cerberus("SuperCofixApp")),
    "politzer": ("Полицер", "", lambda: Cerberus("politzer")),
    "doralon": ("Дор Алон (Алонит)", "alonit.co.il", lambda: Cerberus("doralon")),
    "yellow": ("Йелоу", "yellow.co.il", lambda: Cerberus("Paz_bo", "paz468")),
    "superyuda": ("Супер Йуда", "", lambda: Cerberus("yuda_ho", "Yud@147")),
    "superpharm": ("Супер-Фарм", "super-pharm.co.il", SuperPharm),
    "goodpharm": ("Гуд Фарм", "good-pharm.co.il", lambda: Bina("goodpharm", "7290058197699")),
    "kingstore": ("Кинг Стор", "", lambda: Bina("kingstore", "7290058108879")),
    "zolvebegadol": ("Золь ве-Бегадоль", "", lambda: Bina("zolvebegadol", "7290058173198")),
    "shukhayir": ("Шук ха-Ир", "", lambda: Bina("shuk-hayir", "7290058148776")),
    "supersapir": ("Супер Сапир", "", lambda: Bina("supersapir", "7290058156016")),
    "bareket": ("Баркет", "", lambda: Bina("superbareket", "7290875100001")),
    "maayan2000": ("Маян 2000", "", lambda: Bina("maayan2000", "7290058159628")),
    "shefa": ("Шефа Биркат ха-Шем", "", lambda: Bina("shefabirkathashem", "7290058134977")),
    "citymarket_givatayim": ("Сити Маркет Гиватаим", "", lambda: Bina("citymarketgivatayim", "5359000000000")),
    "citymarket_kiryatono": ("Сити Маркет Кирьят-Оно", "", lambda: Bina("citymarketkiryatono", "5359000000000")),
    "salach": ("Салах Дабах", "", lambda: Cerberus("SalachD", "12345")),
}

DEFAULT_ENABLED = ["osherad", "hazihinam"]
