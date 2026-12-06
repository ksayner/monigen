import html
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from statistics import median

import requests
from bs4 import BeautifulSoup

LEGENDS_ERROR = ""
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import legends
except Exception as e:  # файл отсутствует, повреждён или с ошибкой
    legends = None
    LEGENDS_ERROR = f"{type(e).__name__}: {e}"

# ======================= НАСТРОЙКИ =======================
URL = os.environ["FUNPAY_URL"]
MIN_P = float(os.environ.get("MIN_PRICE") or 0)
MAX_P = float(os.environ.get("MAX_PRICE") or 10**9)
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT"]

STATE_FILE = "seen.json"
CHECK_EVERY = 4 * 60  # как часто искать новые лоты (сек); запуски идут раз в 5 минут
ERR_EVERY = 6 * 3600  # как часто повторять предупреждение об ошибке
CHUNK = 3800  # лимит Telegram 4096 символов на сообщение
DESC_LEN = 70  # сколько символов названия лота показывать
MAX_FIND = 100  # максимум лотов в ответе на /find
BEST_SHOW = 20  # максимум лотов в ответе на /best
DEALS_SHOW = 15  # максимум лотов в ответе на /deals
NEW_SHOW = 30  # максимум лотов в одном уведомлении о новых

# /best: целевая цена за легендарку, ₽
EV_LO, EV_HI = 50, 75  # ивентовая
ST_LO, ST_HI = 10, 45  # стандартная
STEP, MAX_STEPS = 5, 30  # шаг расширения диапазона и максимум шагов
MID_E, MID_S = (EV_LO + EV_HI) / 2, (ST_LO + ST_HI) / 2

# оценка выгоды и история
DEAL_DROP = 0.20  # для /stats: «дешевле рынка» при скидке от 20%
MARKET_DAYS = 14  # сколько дней проданных/снятых лотов учитывать в аналогах
HISTORY_DAYS = 14  # сколько дней хранить исчезнувшие лоты
STATS_DAYS = 7  # период для /stats

# оценка по аналогам и прибыль
K_ANALOGS = 12  # сколько ближайших аналогов брать
MIN_ANALOGS = 5  # минимум аналогов для оценки
MAX_D2, MAX_D2_LOW = 9.0, 20.0  # «близость» аналога (квадрат расстояния), обычная и ослабленная
SELL_DISCOUNT = 0.95  # перепродаю на 5% ниже цены аналогов, чтобы продать быстрее
MIN_PROFIT = 150  # «выгодный» лот: прибыль от стольких ₽ ...
MIN_MARGIN = 0.20  # ... и маржа от 20% к цене покупки
DROP_MIN = 0.05  # падение цены от 5% считается заметным
STALE_DAYS = 14  # напоминать о непроданных аккаунтах из учёта через столько дней
STALE_EVERY = 3 * 86400  # и повторять не чаще раза в 3 дня
MAX_WATCHES = 20  # максимум наблюдений /watch
WATCH_SHOW = 10  # сколько лотов показывать при создании наблюдения

# надёжность продавца
MIN_REVIEWS, MIN_STARS, MIN_AGE_M = 10, 4, 3  # отзывов, звёзд, месяцев на сайте

# учёт прибыли
FEE_PERCENT = 10  # комиссия FunPay, % (проверь актуальную и поправь)

CMDS_VERSION = "v6"
COMMANDS = [
    ("list", "Список лотов в диапазоне цен"),
    ("find", "Поиск: /find слово ранг"),
    ("best", "Лоты по цене за легендарку"),
    ("deals", "Выгодные лоты с прогнозом прибыли"),
    ("watch", "Наблюдение: /watch слова ранг цена"),
    ("unwatch", "Удалить наблюдение: /unwatch 1"),
    ("price", "Оценка и цена продажи аккаунта"),
    ("stats", "Статистика спроса"),
    ("top", "Топ игр и сервисов для заработка"),
    ("profit", "Учёт прибыли"),
    ("buy", "Записать покупку: /buy 450 заметка"),
    ("sell", "Записать продажу: /sell 3 1900"),
    ("help", "Список команд"),
]

TG = requests.Session()  # одно соединение на все сообщения
API = f"https://api.telegram.org/bot{TG_TOKEN}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


# ======================= ЗАГРУЗКА И РАЗБОР ЛОТОВ =======================
def parse_age_months(text):
    t = text.lower()
    if re.search(r"на сайте\s+(менее|меньше)", t):
        return 0
    m = re.search(r"на сайте\s+(\d+)\s*([а-яё]+)", t)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    if unit.startswith(("лет", "год")):
        return n * 12
    if unit.startswith("мес"):
        return n
    if unit.startswith("недел"):
        return n / 4
    if unit.startswith(("дн", "ден")):
        return n / 30
    return None


def parse(page):
    return parse_soup(BeautifulSoup(page, "html.parser"))


def parse_soup(soup):
    items = []
    for a in soup.select("a.tc-item"):
        m = re.search(r"id=(\d+)", a.get("href", ""))
        price_el = a.select_one(".tc-price")
        if not m or not price_el:
            continue
        raw = price_el.get("data-s")
        if not raw:
            raw = re.sub(r"[^\d.]", "", price_el.get_text().replace(",", "."))
        try:
            price = float(raw)
        except ValueError:
            continue
        unit_el = price_el.select_one(".unit")
        unit_text = unit_el.get_text(strip=True) if unit_el else price_el.get_text()
        unit = next((u for u in ("₽", "$", "€") if u in unit_text), "?")
        desc = a.select_one(".tc-desc-text")
        seller = a.select_one(".media-user-name")
        server = a.select_one(".tc-server")

        blk = a.select_one(".tc-seller")
        reviews = stars = None
        age_m = None
        if blk:
            cnt = blk.select_one(".rating-mini-count")
            if cnt:
                digits = re.sub(r"\D", "", cnt.get_text())
                reviews = int(digits) if digits else None
            st = blk.select_one(".rating-mini-stars")
            if st:
                ms = re.search(r"rating-(\d)", " ".join(st.get("class", [])))
                stars = int(ms.group(1)) if ms else None
            age_m = parse_age_months(blk.get_text(" ", strip=True))

        items.append(
            {
                "id": m.group(1),
                "price": price,
                "unit": unit,
                "desc": desc.get_text(" ", strip=True) if desc else "",
                "seller": seller.get_text(" ", strip=True) if seller else "",
                "server": server.get_text(" ", strip=True) if server else "",
                "reviews": reviews,
                "stars": stars,
                "age_m": age_m,
                "url": a.get("href"),
            }
        )
    return items


def fetch_rub_items(url):
    """Загружает страницу и проверяет, что цены на ней именно в рублях."""
    seen_units = {}
    for cookies in ({"cy": "rub"}, {"cy": "RUB"}, {}):
        r = requests.get(url, headers=HEADERS, cookies=cookies, timeout=30)
        r.raise_for_status()
        items = parse(r.text)
        if not items:
            continue
        units = Counter(i["unit"] for i in items)
        seen_units = dict(units)
        if units.most_common(1)[0][0] == "₽":
            return [i for i in items if i["unit"] == "₽"]
    if not seen_units:
        raise RuntimeError("Лоты не найдены: возможно, блокировка или изменилась вёрстка")
    raise RuntimeError(f"Сайт отдаёт цены не в рублях: {seen_units}")


# ======================= TELEGRAM =======================
def send(text):
    """Отправляет сообщение; при сбоях повторяет, а при ошибке разметки шлёт простым текстом."""
    plain = False
    for _ in range(8):
        payload = {"chat_id": TG_CHAT, "disable_web_page_preview": "true"}
        if plain:
            payload["text"] = html.unescape(re.sub(r"<[^>]+>", "", text))
        else:
            payload["text"] = text
            payload["parse_mode"] = "HTML"
        try:
            r = TG.post(f"{API}/sendMessage", data=payload, timeout=30)
        except requests.RequestException as e:
            print(f"Сетевая ошибка Telegram: {e}")
            time.sleep(8)
            continue
        if r.status_code == 200:
            return True
        print(f"Telegram {r.status_code}: {r.text[:300]}")
        if r.status_code == 429:
            try:
                wait = r.json().get("parameters", {}).get("retry_after", 5)
            except ValueError:
                wait = 5
            time.sleep(wait + 1)
        elif r.status_code == 400 and not plain:
            plain = True
        else:
            time.sleep(3)
    return False


def set_commands(state):
    """Меню команд в Telegram (кнопка «/» у поля ввода)."""
    if state.get("cmds") == CMDS_VERSION:
        return
    ok = False
    try:
        r = TG.post(
            f"{API}/setMyCommands",
            json={"commands": [{"command": c, "description": d} for c, d in COMMANDS]},
            timeout=30,
        )
        print(f"setMyCommands: {r.status_code} {r.text[:200]}")
        ok = r.status_code == 200
        r2 = TG.post(
            f"{API}/setChatMenuButton",
            json={"chat_id": TG_CHAT, "menu_button": {"type": "commands"}},
            timeout=30,
        )
        print(f"setChatMenuButton: {r2.status_code} {r2.text[:200]}")
    except requests.RequestException as e:
        print(f"Меню команд: {e}")
    if ok:
        state["cmds"] = CMDS_VERSION


def get_updates(offset):
    try:
        r = TG.get(
            f"{API}/getUpdates",
            params={"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message"])},
            timeout=30,
        )
        r.raise_for_status()
        return r.json().get("result", [])
    except (requests.RequestException, ValueError) as e:
        print(f"getUpdates: {e}")
        return []


def plain_len(text):
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def send_blocks(header, blocks):
    """blocks: готовые HTML-блоки. Режет на сообщения с отметкой страницы и шлёт."""
    header = header.rstrip("\n")
    chunks, cur, cur_len = [], header, plain_len(header)
    for block in blocks:
        n = plain_len(block)
        if cur and cur_len + n + 2 > CHUNK:
            chunks.append(cur)
            cur, cur_len = "", 0
        cur += ("\n\n" if cur else "") + block
        cur_len += n + 2
    chunks.append(cur)
    total = len(chunks)
    for i, c in enumerate(chunks, 1):
        if total > 1:
            c += f"\n\n<i>{i}/{total}</i>"
        if not send(c):
            print(f"Сообщение {i}/{total} не удалось отправить, иду дальше")
        time.sleep(2)


# ======================= ФОРМАТИРОВАНИЕ =======================
DECOR = re.compile(
    "[\U0001F000-\U0001FAFF\u2190-\u27BF\u2B00-\u2BFF\u3000-\u303F\uFE0F\u200d"
    "\u2500-\u25FF|~*_=\u2022\u00b7]+"
)


def clean_title(text):
    text = DECOR.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" -—,.")
    if len(text) > DESC_LEN:
        text = text[:DESC_LEN].rsplit(" ", 1)[0].rstrip(" -—,.") + "…"
    return text or "без названия"


def fmt_price(p):
    return f"{round(p):,}".replace(",", " ")


def fmt_signed(p):
    return ("+" if p >= 0 else "−") + fmt_price(abs(p))


def fmt_score(x):
    return ("−" if x < 0 else "+") + f"{abs(round(x * 100))}%"


def fmt_dur(sec):
    m = int(sec // 60)
    if m < 60:
        return f"{m} мин"
    h, mm = divmod(m, 60)
    if h < 48:
        return f"{h} ч {mm:02d} мин" if mm else f"{h} ч"
    return f"{h // 24} дн"


def fmt_date(ts):
    return time.strftime("%d.%m", time.gmtime(ts))


def price_range():
    lo = f"{MIN_P:g}" if MIN_P else "0"
    hi = f"{MAX_P:g}" if MAX_P < 10**9 else "∞"
    return f"{lo}–{hi} ₽"


AR_RE = re.compile(r"(?<![A-Za-zА-Яа-я])(?:AR|АР)\s*[:\-]?\s*(\d{1,2})(?!\d)", re.I)


def extract_ar(text):
    """Ранг приключений: берём последнее упоминание, оно идёт из характеристик лота."""
    found = AR_RE.findall(text)
    return int(found[-1]) if found else None


def norm(text):
    return text.lower().replace("ё", "е")


def seller_flags(lot):
    flags = []
    rv, st, ag = lot.get("reviews"), lot.get("stars"), lot.get("age_m")
    if rv is not None and rv < MIN_REVIEWS:
        flags.append(f"мало отзывов ({rv})")
    if st and st < MIN_STARS:
        flags.append(f"рейтинг {st}★")
    if ag is not None and ag < MIN_AGE_M:
        flags.append("новый продавец")
    return flags


def lot_block(lot, ev=None, head_extra="", counts=None):
    """Карточка лота: цена и оценка, характеристики, прогноз перепродажи, название-ссылка."""
    f = ev["f"] if ev else lot_features(lot)
    e, s = counts if counts else (f["e"], f["s"])
    head = f"<code>{fmt_price(lot['price'])} ₽</code>"
    if ev and ev["ok"]:
        txt = f"{fmt_score(ev['score'])} к рынку · прибыль ≈ {fmt_signed(ev['profit'])} ₽"
        head += "  " + (f"<b>{txt}</b>" if is_deal(ev) else txt)
    if head_extra:
        head += f"  {head_extra}"
    meta = []
    if f["a"] is not None:
        meta.append(f"<b>AR {f['a']}</b>")
    if e:
        meta.append(f"ивент {e}")
    if s:
        meta.append(f"станд {s}")
    if f["we"] or f["ws"]:
        meta.append(f"молитв {f['we']}+{f['ws']}")
    if f["pg"]:
        meta.append(f"примо {fmt_price(f['pg'])}")
    flags = seller_flags(lot)
    if flags:
        meta.append("⚠ " + ", ".join(flags))
    if f["h"]:
        meta.append("⚠ возможны неназванные леги")
    lines = [head]
    if meta:
        lines.append(" · ".join(meta))
    if ev and ev["ok"]:
        extra = f"перепродажа ≈ {fmt_price(ev['resale'])} ₽"
        if ev["life"]:
            extra += f" за ≈{fmt_dur(ev['life'])}"
        extra += f" · аналогов {ev['n']}" + (" (мало)" if ev["low"] else "")
        lines.append(f"<i>{extra}</i>")
    elif ev is not None:
        lines.append("<i>мало аналогов для оценки</i>")
    title = html.escape(clean_title(lot["desc"]), quote=False)
    if lot.get("url"):
        title = f'<a href="{html.escape(lot["url"], quote=True)}">{title}</a>'
    lines.append(title)
    return "\n".join(lines)


def send_list(header, items, with_link=True):
    """Компактный список: цена, ранг, название. Для /list и /find."""
    items = sorted(items, key=lambda x: x["price"])
    width = max((len(fmt_price(i["price"])) for i in items), default=1)
    chunks, cur, cur_len = [], header, plain_len(header)
    for i in items:
        price = fmt_price(i["price"]).rjust(width)
        title = clean_title(i["desc"])
        ar = extract_ar(i["desc"])
        ar_plain = f"AR {ar} · " if ar is not None else ""
        ar_html = f"<b>AR {ar}</b> · " if ar is not None else ""
        visible = len(price) + 4 + len(ar_plain) + len(title)
        title_html = html.escape(title, quote=False)
        if with_link and i.get("url"):
            title_html = f'<a href="{html.escape(i["url"], quote=True)}">{title_html}</a>'
        line = f"<code>{price} ₽</code>  {ar_html}{title_html}"
        if cur_len + visible + 1 > CHUNK:
            chunks.append(cur)
            cur, cur_len = "", 0
        cur += ("\n" if cur else "") + line
        cur_len += visible + 1
    chunks.append(cur)
    total = len(chunks)
    for n, c in enumerate(chunks, 1):
        if total > 1:
            c += f"\n\n<i>{n}/{total}</i>"
        if not send(c):
            print(f"Сообщение {n}/{total} не удалось отправить, иду дальше")
        time.sleep(2)


# ======================= ЛЕГЕНДАРКИ (из legends.py) =======================
REGIONS = {
    "европа": "европа", "eu": "европа", "ев": "европа",
    "азия": "азия", "asia": "азия",
    "америка": "америка", "na": "америка", "usa": "америка", "сша": "америка",
    "tw": "tw", "hk": "tw", "mo": "tw", "тв": "tw", "тайвань": "tw",
}
ENDINGS = r"(?:а|я|у|ю|ы|и|е|ой|ей|ою|ею|ом|ем)"


def norm_text(text):
    text = norm(text)
    text = re.sub(r"[^a-zа-я0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def make_regex(alias):
    a = norm_text(alias)
    cut = False
    if len(a) > 3 and a[-1] in "ая":
        a, cut = a[:-1], True
    body = r"\s*".join(re.escape(p) for p in a.split())
    tail = ENDINGS + ("" if cut else "?")
    return re.compile(rf"(?<![a-zа-я0-9]){body}{tail}(?![a-zа-я0-9])")


def compile_group(group):
    return [(entry[0], [make_regex(a) for a in entry]) for entry in group]


_GROUPS = None


def groups():
    global _GROUPS
    if _GROUPS is None:
        _GROUPS = {
            "ec": compile_group(getattr(legends, "EVENT_CHARS", [])),
            "sc": compile_group(getattr(legends, "STANDARD_CHARS", [])),
            "ew": compile_group(getattr(legends, "EVENT_WEAPONS", [])),
            "sw": compile_group(getattr(legends, "STANDARD_WEAPONS", [])),
        }
    return _GROUPS


def legend_counts(desc):
    """Сколько разных ивентовых и стандартных легендарок (персонажи + оружие) названо в описании."""
    text = norm_text(desc)
    found = {}
    for key, compiled in groups().items():
        found[key] = {name for name, rx in compiled if any(r.search(text) for r in rx)}
    return len(found["ec"]) + len(found["ew"]), len(found["sc"]) + len(found["sw"])


# ======================= ФИЛЬТРЫ КОМАНД =======================
def parse_range(toks, i):
    """Разбирает число, диапазон (40-55), '40+', 'до N', 'от N', 'от N до M'.
    Возвращает (lo, hi, одиночное_число, новый_индекс, что-то_разобрано)."""
    lo = hi = None
    bare = False
    last = None
    start = i
    while i < len(toks):
        t = toks[i]
        nothing = lo is None and hi is None
        m = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)", t)
        if m and nothing:
            lo, hi = int(m.group(1)), int(m.group(2))
        elif re.fullmatch(r"\d+\+", t) and nothing:
            lo = int(t[:-1])
        elif t == "от" and nothing and i + 1 < len(toks) and toks[i + 1].isdigit():
            lo, last = int(toks[i + 1]), "от"
            i += 1
        elif t == "до" and hi is None and (nothing or last == "от") and i + 1 < len(toks) and toks[i + 1].isdigit():
            hi = int(toks[i + 1])
            i += 1
        elif t.isdigit() and nothing:
            lo = hi = int(t)
            bare = True
        else:
            break
        i += 1
    return lo, hi, bare, i, i > start


def parse_best_args(args):
    flt = {"region": None, "ar": (None, None), "price": (None, None), "trusted": False, "min_profit": None}
    unknown = []
    toks = [a.lower().replace("₽", "").replace("ё", "е") for a in args]
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in ("прибыль", "profit") and i + 1 < len(toks) and re.fullmatch(r"\d+\+?", toks[i + 1]):
            flt["min_profit"] = int(toks[i + 1].rstrip("+"))
            i += 2
            continue
        if t in ("до", "от") and i + 1 < len(toks) and toks[i + 1].isdigit():
            plo, phi = flt["price"]  # «до 800» без слова = цена
            flt["price"] = (plo, int(toks[i + 1])) if t == "до" else (int(toks[i + 1]), phi)
            i += 2
            continue
        if t in ("ранг", "ar", "ар", "цена", "price"):
            lo, hi, bare, i, ok = parse_range(toks, i + 1)
            if not ok:
                unknown.append(t)
            elif t in ("цена", "price"):
                flt["price"] = (None, hi) if bare else (lo, hi)  # «цена 3000» = до 3000
            else:
                flt["ar"] = (lo, hi)  # «ранг 50» = ровно 50
            continue
        if re.fullmatch(r"\d+(?:\s*[-–—]\s*\d+|\+)?", t):
            # число без слова: считается рангом, например «40+», «50», «40-55»
            mm = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)", t)
            if mm:
                flt["ar"] = (int(mm.group(1)), int(mm.group(2)))
            elif t.endswith("+"):
                flt["ar"] = (int(t[:-1]), None)
            else:
                flt["ar"] = (int(t), int(t))
            i += 1
            continue
        if t in ("надежные", "надежный", "надежных", "trust", "trusted"):
            flt["trusted"] = True
        elif t in REGIONS:
            flt["region"] = REGIONS[t]
        else:
            unknown.append(args[i])
        i += 1
    return flt, unknown


def lot_passes(lot, flt):
    p_lo, p_hi = flt["price"]
    if p_lo is not None and lot["price"] < p_lo:
        return False
    if p_hi is not None and lot["price"] > p_hi:
        return False
    a_lo, a_hi = flt["ar"]
    if a_lo is not None or a_hi is not None:
        ar = extract_ar(lot["desc"])
        if ar is None or (a_lo is not None and ar < a_lo) or (a_hi is not None and ar > a_hi):
            return False
    if flt["region"]:
        place = norm_text(lot.get("server") or "") or norm_text(lot["desc"])
        if flt["region"] not in place:
            return False
    if flt.get("trusted") and seller_flags(lot):
        return False
    return True


def describe_filters(flt):
    parts = []
    if flt["region"]:
        parts.append({"европа": "Европа", "азия": "Азия", "америка": "Америка", "tw": "TW/HK/MO"}[flt["region"]])
    lo, hi = flt["ar"]
    if lo is not None or hi is not None:
        if lo is not None and hi is not None:
            parts.append(f"AR {lo}" if lo == hi else f"AR {lo}–{hi}")
        elif lo is not None:
            parts.append(f"AR от {lo}")
        else:
            parts.append(f"AR до {hi}")
    lo, hi = flt["price"]
    if lo is not None or hi is not None:
        if lo is not None and hi is not None:
            parts.append(f"{lo}–{hi} ₽")
        elif lo is not None:
            parts.append(f"от {lo} ₽")
        else:
            parts.append(f"до {hi} ₽")
    if flt.get("trusted"):
        parts.append("надёжные продавцы")
    if flt.get("min_profit"):
        parts.append(f"прибыль от {flt['min_profit']} ₽")
    return " · ".join(parts) if parts else "без фильтров"


# ======================= ПРИЗНАКИ ЛОТА, ИСТОРИЯ, ОЦЕНКА ПО АНАЛОГАМ =======================
AR_BUCKETS = [(20, "1–20"), (35, "21–35"), (45, "36–45"), (55, "46–55"), (999, "56+")]
BUCKET_ORDER = [b for _, b in AR_BUCKETS] + ["?"]


def ar_bucket(ar):
    if ar is None:
        return "?"
    for top, label in AR_BUCKETS:
        if ar <= top:
            return label
    return "?"


SIG_RE = re.compile(r"(?<![a-zа-я0-9])сигна(?!л)[а-я]*")  # «сигна» = сигнатурное оружие
EXTRA_RE = re.compile(r"(?<![a-zа-я0-9])(\d{1,3})\s*(станд[а-я]*|ивент[а-я]*)\s+лег[а-я]*")  # «3 стандарт леги»
ALL_STD_RE = re.compile(r"(?<![a-zа-я0-9])все\s+станд")
HIDDEN_RE = re.compile(
    r"(?<![a-zа-я0-9])(?:и\s+друг[а-я]*|на\s+выбор|\d{1,3}\s*(?:лег[а-я]*|пятизвезд[а-я]*|5\s*звезд[а-я]*))"
)


def region_code(lot):
    for place in (lot.get("server") or "", lot["desc"]):
        t = norm_text(place)
        if "европа" in t:
            return "e"
        if "азия" in t:
            return "a"
        if "америка" in t:
            return "m"
        if re.search(r"(?<![a-z])(?:tw|hk|mo)(?![a-z])", t):
            return "t"
    return "?"


def attr_num(t, word):
    found = re.findall(rf"(?<![a-zа-я0-9]){word}\s+(\d{{1,7}})(?!\d)", t)
    return int(found[-1]) if found else 0


def parse_attrs(desc):
    """Молитвы (ивент, стандарт) и примогемы из характеристик лота: «Ивент 59, Стандарт 130, Примогемы 21000»."""
    t = norm_text(desc)
    return attr_num(t, "ивент"), attr_num(t, "стандарт"), attr_num(t, "примогемы")


def lot_features(lot):
    """Всё, по чему сравниваем лоты: регион, ранг, легендарки, молитвы, примогемы, подозрение на неназванное."""
    desc = lot["desc"]
    e, s = legend_counts(desc)
    t = norm_text(desc)
    e += min(len(SIG_RE.findall(t)), e)  # сигнатурка к каждому ивентовому персонажу максимум
    for n, kind in EXTRA_RE.findall(t):
        if kind.startswith("станд"):
            s += int(n)
        else:
            e += int(n)
    if ALL_STD_RE.search(t):
        s = max(s, len(getattr(legends, "STANDARD_CHARS", None) or ()) or 7)
    we, ws, pg = parse_attrs(desc)
    return {
        "r": region_code(lot), "a": extract_ar(desc), "e": e, "s": s,
        "we": we, "ws": ws, "pg": pg, "h": 1 if HIDDEN_RE.search(t) else 0,
    }


def recognized(f):
    return bool(f["e"] or f["s"] or f["we"] or f["ws"] or f["pg"] or f["a"] is not None)


def pack_features(f):
    d = {"a": f["a"], "r": f["r"], "e": f["e"], "s": f["s"]}
    for k in ("we", "ws", "pg", "h"):
        if f[k]:
            d[k] = f[k]
    return d


def rec_features(rec):
    return {
        "r": rec.get("r", "?"), "a": rec.get("a"), "e": rec.get("e", 0), "s": rec.get("s", 0),
        "we": rec.get("we", 0), "ws": rec.get("ws", 0), "pg": rec.get("pg", 0), "h": rec.get("h", 0),
    }


REC_V = 2  # версия записи о лоте (с молитвами, примогемами и регионом)


def track(state, items, now):
    """Ведёт историю: появление, цена, исчезновение (вероятно, продан). Возвращает {id: (было, стало)} для упавших цен."""
    lots = state["lots"]
    baseline = not lots
    if not state.get("since"):
        state["since"] = int(now)
    present = {i["id"]: i for i in items}
    active = [k for k, r in lots.items() if not r.get("g")]
    glitch = bool(active) and len(present) < 0.6 * len(active)  # страница пришла неполной
    drops = {}

    for lid, lot in present.items():
        price = round(lot["price"], 2)
        rec = lots.get(lid)
        if rec is None:
            rec = {"p": price, "f": int(now), "g": 0, "b": 1 if baseline else 0, "v": REC_V}
            rec.update(pack_features(lot_features(lot)))
            lots[lid] = rec
            continue
        old = rec.get("p", 0)
        if not rec.get("g") and old and price < old * (1 - DROP_MIN):
            drops[lid] = (old, price)
        rec["p"] = price
        if rec.get("g") or rec.get("m"):
            rec["g"] = 0
            rec.pop("m", None)
        if rec.get("v") != REC_V:  # запись старого формата: дополняем признаками
            for k in ("we", "ws", "pg", "h"):
                rec.pop(k, None)
            rec.update(pack_features(lot_features(lot)))
            rec["v"] = REC_V

    if glitch:
        print(f"Страница неполная ({len(present)} из ~{len(active)}), исчезновения не учитываю")
    else:
        for lid, rec in lots.items():
            if not rec.get("g") and lid not in present:
                rec["m"] = rec.get("m", 0) + 1
                if rec["m"] >= 2:  # не видно две проверки подряд
                    rec["g"] = int(now)
                    rec.pop("m", None)

    old = [k for k, r in lots.items() if r.get("g") and now - r["g"] > HISTORY_DAYS * 86400]
    for k in old:
        del lots[k]
    return drops


def wquant(pairs, q):
    """Взвешенный квантиль: pairs = [(значение, вес)]."""
    pairs = sorted(pairs)
    total = sum(w for _, w in pairs)
    acc = 0.0
    for v, w in pairs:
        acc += w
        if acc >= q * total - 1e-9:
            return v
    return pairs[-1][0]


class Valuer:
    """Оценка лота по ближайшим аналогам: тот же регион, похожие ранг, легендарки, молитвы, примогемы."""

    def __init__(self, lots, now):
        self.by_e = defaultdict(list)
        self.size = 0
        for lid, rec in lots.items():
            if rec.get("v") != REC_V or rec.get("h") or rec.get("p", 0) <= 0:
                continue
            g = rec.get("g", 0)
            if g and now - g > MARKET_DAYS * 86400:
                continue
            life = rec["g"] - rec["f"] if g and not rec.get("b") and rec["g"] >= rec["f"] else None
            eq = rec.get("we", 0) + rec.get("pg", 0) / 160  # 160 примогемов = 1 молитва
            self.by_e[rec.get("e", 0)].append(
                (rec.get("r", "?"), rec.get("a"), rec.get("s", 0), eq, rec.get("ws", 0), rec["p"], bool(g), life, lid)
            )
            self.size += 1

    def value(self, f, exclude=None):
        fe, fs, fa, fr = f["e"], f["s"], f["a"], f["r"]
        feq, fws = f["we"] + f["pg"] / 160, f["ws"]
        cand = []
        for e in range(max(0, fe - 2), fe + 3):
            for r, a, s, eq, ws, price, gone, life, lid in self.by_e.get(e, ()):
                if lid == exclude:
                    continue
                d2 = (e - fe) ** 2 + ((s - fs) / 2) ** 2 + ((eq - feq) / 30) ** 2 + ((ws - fws) / 80) ** 2
                if fa is None and a is None:
                    pass
                elif fa is None or a is None:
                    d2 += 6.25
                else:
                    d2 += ((fa - a) / 8) ** 2
                if fr != "?" and r != "?" and r != fr:
                    d2 += 6.25
                cand.append((d2, price, gone, life, lid, a, e, s, r))
        if not cand:
            return None
        cand.sort(key=lambda x: x[0])
        top = cand[:K_ANALOGS]
        close, low = [c for c in top if c[0] <= MAX_D2], False
        if len(close) < MIN_ANALOGS:
            close, low = [c for c in top if c[0] <= MAX_D2_LOW], True
            if len(close) < MIN_ANALOGS:
                return None
        pairs = [(c[1], 1 / (1 + c[0]) * (1.5 if c[2] else 1.0)) for c in close]  # проданные весят больше
        lives = [c[3] for c in close if c[3] is not None]
        return {
            "fair": wquant(pairs, 0.5), "q25": wquant(pairs, 0.25), "q75": wquant(pairs, 0.75),
            "n": len(close), "low": low, "life": median(lives) if len(lives) >= 3 else None,
            "analogs": close,
        }


def evaluate(lot, val, f=None):
    """Оценка лота: рыночная цена по аналогам, прогноз прибыли после комиссии, время продажи."""
    f = f or lot_features(lot)
    ev = {"f": f, "ok": False, "hidden": bool(f["h"])}
    res = val.value(f, exclude=lot["id"])
    if not res or res["fair"] <= 0 or lot["price"] <= 0:
        return ev
    resale = res["fair"] * SELL_DISCOUNT
    profit = resale * (1 - FEE_PERCENT / 100) - lot["price"]
    ev.update(
        ok=True, fair=res["fair"], resale=resale, profit=profit, margin=profit / lot["price"],
        score=lot["price"] / res["fair"] - 1, n=res["n"], low=res["low"], life=res["life"],
    )
    return ev


def is_deal(ev, min_profit=MIN_PROFIT):
    return bool(ev) and ev["ok"] and not ev["hidden"] and not ev["low"] and ev["profit"] >= min_profit and ev["margin"] >= MIN_MARGIN


# ======================= /best =======================
def find_best(items, flt):
    """Возвращает (номер шага, список (лот, ивент., станд.), сколько лотов с названными легендарками)."""
    cands = []
    for lot in items:
        if not lot_passes(lot, flt):
            continue
        e, s = legend_counts(lot["desc"])
        if e + s:
            cands.append((lot, e, s))
    for k in range(MAX_STEPS + 1):
        ev_hi, st_hi = EV_HI + STEP * k, ST_HI + STEP * k
        hits = [c for c in cands if c[0]["price"] <= c[1] * ev_hi + c[2] * st_hi]
        if hits:
            hits.sort(key=lambda c: c[0]["price"] / (c[1] * MID_E + c[2] * MID_S))
            return k, hits, len(cands)
    return None, [], len(cands)


def need_legends():
    if legends is not None:
        return False
    folder = os.path.dirname(os.path.abspath(__file__))
    send(
        "Не удалось загрузить legends.py.\n"
        f"Ошибка: {html.escape(LEGENDS_ERROR)}\n"
        f"Файлы рядом с monitor.py: {html.escape(', '.join(sorted(os.listdir(folder))))}"
    )
    return True


def bad_args(unknown, example):
    send("Не понял: " + html.escape(", ".join(unknown)) + f"\nФормат: {example}")


def handle_best(args, items):
    if need_legends():
        return
    flt, unknown = parse_best_args(args)
    if unknown:
        return bad_args(unknown, "/best европа 40+ цена 100-800")
    k, hits, n_cands = find_best(items, flt)
    desc_f = html.escape(describe_filters(flt))
    title = f"<b>Цена за легендарку</b> · {desc_f}"
    if not n_cands:
        send(
            f"{title}\nНе нашёл лотов, где названы легендарки (под такие фильтры). "
            "Считаю только по именам в описании."
        )
        return
    best_txt = f"ивент {EV_LO}–{EV_HI} ₽, станд {ST_LO}–{ST_HI} ₽"
    if k is None:
        send(
            f"{title}\nЛотов с легендарками: {n_cands}. В лучшем диапазоне ({best_txt}) лотов нет, "
            f"и даже при повышении на {STEP * MAX_STEPS} ₽ ничего не нашлось."
        )
        return
    header = title + "\n"
    if k == 0:
        header += f"Лучший диапазон ({best_txt}) — есть лоты:\n"
    else:
        cur = f"ивент {EV_LO + STEP * k}–{EV_HI + STEP * k} ₽, станд {ST_LO + STEP * k}–{ST_HI + STEP * k} ₽"
        header += (
            f"В лучшем диапазоне ({best_txt}) лотов нет.\n"
            f"Первый уровень с лотами: {cur} (+{STEP * k} ₽).\n"
        )
    header += f"Найдено: {len(hits)}" + (f", показаны {BEST_SHOW} лучших" if len(hits) > BEST_SHOW else "")
    blocks = [
        lot_block(lot, counts=(e, s), head_extra=f"≈{fmt_price(lot['price'] / (e + s))} ₽/лега")
        for lot, e, s in hits[:BEST_SHOW]
    ]
    send_blocks(header, blocks)


# ======================= /deals =======================
def handle_deals(args, items, state, now, val):
    if need_legends():
        return
    flt, unknown = parse_best_args(args)
    if unknown:
        return bad_args(unknown, "/deals европа 40+ до 3000 надёжные прибыль 300")
    thr = flt["min_profit"] or MIN_PROFIT
    title = f"<b>Выгодные лоты</b> · {html.escape(describe_filters(flt))}"
    if val.size < 30:
        send(f"{title}\nПока мало данных: в базе {val.size} лотов для сравнения. Бот копит историю, загляни позже.")
        return
    rows, unrated = [], 0
    for lot in items:
        if lot_passes(lot, flt):
            ev = evaluate(lot, val)
            if ev["ok"]:
                rows.append((lot, ev))
            else:
                unrated += 1
    if not rows:
        send(f"{title}\nНет лотов с оценкой под эти фильтры (без оценки: {unrated}).")
        return
    rows.sort(key=lambda r: r[1]["profit"], reverse=True)
    deals = [r for r in rows if is_deal(r[1], thr)]
    header = (
        f"{title}\nОценено по аналогам: {len(rows)} · без оценки: {unrated}\n"
        f"Перепродажа по цене аналогов −{round((1 - SELL_DISCOUNT) * 100)}%, комиссия {FEE_PERCENT}%"
    )
    if deals:
        shown = deals[:DEALS_SHOW]
        header += f"\n<b>Выгодных: {len(deals)}</b>"
        if len(deals) > DEALS_SHOW:
            header += f", показаны {DEALS_SHOW} лучших по прибыли"
    else:
        shown = rows[:5]
        header += "\nЯвно выгодных нет, лучшие по прибыли:"
    send_blocks(header, [lot_block(lot, ev) for lot, ev in shown])


# ======================= /watch =======================
def watch_match(lot, w):
    if not lot_passes(lot, w["flt"]):
        return False
    text = norm(lot["desc"])
    return all(x in text for x in w["words"])


def watch_title(w):
    return f"<b>Наблюдение #{w['id']}</b> · {html.escape(w['label'])}"


def handle_watch(args, items, state, now, val):
    watches = state["watches"]
    if not args:
        if not watches:
            send(
                "Наблюдений нет.\nСоздать: /watch Арлекино 50 до 800\n"
                "Бот пришлёт подходящие лоты, как только они появятся, и сообщит, если цена упадёт."
            )
            return
        lines = ["<b>Наблюдения</b>"] + [f"#{w['id']} · {html.escape(w['label'])}" for w in watches]
        send("\n".join(lines + ["", "Удалить: /unwatch номер"]))
        return
    if len(watches) >= MAX_WATCHES:
        send(f"Максимум {MAX_WATCHES} наблюдений. Удали лишнее: /unwatch номер")
        return
    flt, unknown = parse_best_args(args)
    words = [norm(w) for w in unknown]
    base = describe_filters(flt)
    if not words and base == "без фильтров":
        send("Формат: /watch слова ранг цена\nНапример: /watch Арлекино 50 до 800")
        return
    label = " · ".join(x for x in (" ".join(unknown), "" if base == "без фильтров" else base) if x)
    wid = max((w["id"] for w in watches), default=0) + 1
    w = {"id": wid, "words": words, "flt": flt, "label": label, "seen": []}
    hits = sorted((lot for lot in items if watch_match(lot, w)), key=lambda lot: lot["price"])
    w["seen"] = [lot["id"] for lot in hits][:500]
    watches.append(w)
    header = f"{watch_title(w)}\nСоздано. Сейчас подходит лотов: {len(hits)}\nДальше пришлю только новые и подешевевшие."
    if not hits:
        send(header)
        return
    shown = hits[:WATCH_SHOW]
    header += f"\nПоказаны {len(shown)} самых дешёвых:"
    send_blocks(header, [lot_block(lot, evaluate(lot, val)) for lot in shown])


def handle_unwatch(args, state):
    wid = entry_id(args[0]) if args else None
    w = next((x for x in state["watches"] if x["id"] == wid), None) if wid else None
    if not w:
        send("Формат: /unwatch номер\nНомера смотри в /watch.")
        return
    state["watches"].remove(w)
    send(f"Наблюдение #{wid} удалено.")


def notify_watches(state, items, val, drops):
    """Новые и подешевевшие лоты по наблюдениям. Возвращает id лотов, о которых уже сообщили."""
    announced = set()
    for w in state["watches"]:
        seen = set(w["seen"])
        hits, dropped = [], []
        for lot in items:
            if not watch_match(lot, w):
                continue
            if lot["id"] not in seen:
                hits.append(lot)
            elif lot["id"] in drops:
                dropped.append(lot)
        if hits:
            hits.sort(key=lambda lot: lot["price"])
            send_blocks(
                f"{watch_title(w)}\nНовых лотов: {len(hits)}",
                [lot_block(lot, evaluate(lot, val)) for lot in hits[:WATCH_SHOW]],
            )
            announced.update(lot["id"] for lot in hits)
        if dropped:
            dropped.sort(key=lambda lot: lot["price"])
            blocks = []
            for lot in dropped[:WATCH_SHOW]:
                old, new = drops[lot["id"]]
                blocks.append(
                    lot_block(lot, evaluate(lot, val), head_extra=f"было {fmt_price(old)} ₽ ({fmt_score(new / old - 1)})")
                )
                announced.add(lot["id"])
            send_blocks(f"{watch_title(w)}\nЦена упала: {len(dropped)}", blocks)
        w["seen"] = (w["seen"] + [lot["id"] for lot in hits])[-500:]
    return announced


def notify_drops(drops, items, matching_ids, val, announced):
    """Лоты в твоём диапазоне цен, которые подешевели и стали выгодными."""
    rows = []
    for lot in items:
        d = drops.get(lot["id"])
        if not d or lot["id"] in announced or lot["id"] not in matching_ids:
            continue
        ev = evaluate(lot, val)
        if is_deal(ev):
            rows.append((ev["profit"], lot, ev, d))
    if not rows:
        return
    rows.sort(key=lambda r: r[0], reverse=True)
    blocks = [
        lot_block(lot, ev, head_extra=f"было {fmt_price(d[0])} ₽ ({fmt_score(d[1] / d[0] - 1)})")
        for _, lot, ev, d in rows[:10]
    ]
    send_blocks(f"<b>Цена упала и стало выгодно: {len(rows)}</b>", blocks)


def remind_stale(state, val, now):
    """Напоминает о непроданных аккаунтах из учёта, которые лежат давно."""
    sent = 0
    for r in state["ledger"]:
        if sent >= 3:
            break
        if r["sold"] is not None:
            continue
        days = (now - r["ts"]) / 86400
        if days < STALE_DAYS or now - r.get("rem", 0) < STALE_EVERY:
            continue
        note = html.escape(r["note"]) if r["note"] else "без заметки"
        msg = f"<b>Залежался #{r['id']}</b> · куплен за {fmt_price(r['cost'])} ₽ · {int(days)} дн\n{note}"
        f = lot_features({"desc": r["note"], "server": ""}) if r["note"] else None
        res = val.value(f) if f and recognized(f) else None
        if res:
            resale = res["fair"] * SELL_DISCOUNT
            net = resale * (1 - FEE_PERCENT / 100)
            msg += f"\nСейчас по рынку ≈ {fmt_price(res['fair'])} ₽ (аналогов {res['n']})"
            if net < r["cost"]:
                msg += "\nПосле комиссии выходит ниже цены покупки. Подумай о снижении цены."
            else:
                msg += f"\nПродажа за ≈ {fmt_price(resale)} ₽ даст ≈ {fmt_signed(net - r['cost'])} ₽ прибыли."
        else:
            msg += "\nПересмотри цену и проверь, что лот ещё выставлен."
        send(msg)
        r["rem"] = int(now)
        sent += 1


# ======================= /price =======================
REGION_NAMES = {"e": "Европа", "a": "Азия", "m": "Америка", "t": "TW/HK/MO"}
NUM_KEYWORDS = {"ивент", "стандарт", "примогемы", "примо", "молитвы", "молитв", "ранг", "ar", "ар"}
PRICE_HELP = (
    "Формат: /price ранг 50 европа Арлекино Нахида ивент 59 стандарт 130 примо 21000\n"
    "Перечисли ранг, регион, персонажей и оружие, молитвы и примогемы. Что не знаешь, можно пропустить."
)


def handle_price(args, state, now):
    if need_legends():
        return
    if not args:
        send(PRICE_HELP)
        return
    text = " ".join(args)
    text = re.sub(r"(?i)(?<![а-яa-z0-9])ранг(?![а-яa-z0-9])", "AR", text)
    text = re.sub(r"(?i)молитв\w*\s+(\d+)\s+(\d+)", r"Ивент \1 Стандарт \2", text)
    text = re.sub(r"(?i)(?<![а-яa-z0-9])примо(?![а-яa-z0-9])", "Примогемы", text)
    if extract_ar(text) is None:  # число без слов считается рангом
        toks = text.split()
        for i, t in enumerate(toks):
            prev = norm(toks[i - 1]) if i else ""
            nxt = norm(toks[i + 1]) if i + 1 < len(toks) else ""
            if t.isdigit() and len(t) <= 2 and prev not in NUM_KEYWORDS and not nxt.startswith(("молит", "примо")):
                text += f" AR {t}"
                break
    f = lot_features({"desc": text, "server": ""})
    if not recognized(f):
        send("Не распознал аккаунт.\n" + PRICE_HELP)
        return
    parts = []
    if f["a"] is not None:
        parts.append(f"<b>AR {f['a']}</b>")
    if f["r"] != "?":
        parts.append(REGION_NAMES[f["r"]])
    if f["e"]:
        parts.append(f"ивент {f['e']}")
    if f["s"]:
        parts.append(f"станд {f['s']}")
    if f["we"] or f["ws"]:
        parts.append(f"молитв {f['we']}+{f['ws']}")
    if f["pg"]:
        parts.append(f"примо {fmt_price(f['pg'])}")
    head = "<b>Оценка аккаунта</b>\n" + " · ".join(parts)
    val = Valuer(state["lots"], now)
    res = val.value(f)
    if not res:
        send(
            f"{head}\nМало похожих лотов для оценки (в базе {val.size}). "
            "Добавь больше деталей или попробуй позже, когда накопится история."
        )
        return
    fair = res["fair"]
    lives_all = [c[3] for c in res["analogs"] if c[3] is not None]
    lives_cheap = [c[3] for c in res["analogs"] if c[3] is not None and c[1] <= fair]
    lives_dear = [c[3] for c in res["analogs"] if c[3] is not None and c[1] > fair]

    def when(lst):
        return f"за ≈{fmt_dur(median(lst))}" if len(lst) >= 2 else "—"

    rows = [("Быстро", res["q25"], when(lives_cheap)), ("Рыночно", fair, when(lives_all)), ("Дорого", res["q75"], when(lives_dear))]
    table = "\n".join(
        f"{name:<8}{fmt_price(p):>6} ₽ → {fmt_price(net_of_fee(p)):>6} ₽  {tm}" for name, p, tm in rows
    )
    lines = [
        head,
        f"Рынок ≈ {fmt_price(fair)} ₽ по {res['n']} аналогам" + (" (приблизительно, близких мало)" if res["low"] else ""),
        f"<pre>цена → после комиссии {FEE_PERCENT}%\n{table}</pre>",
    ]
    active = sorted((c for c in res["analogs"] if not c[2]), key=lambda c: c[1])[:5]
    if active:
        lines.append("<b>Похожие лоты сейчас</b>")
        for c in active:
            ar = f"AR {c[5]} · " if c[5] is not None else ""
            lines.append(
                f'<a href="https://funpay.com/lots/offer?id={c[4]}">{fmt_price(c[1])} ₽</a> · {ar}ивент {c[6]} · станд {c[7]}'
            )
    send("\n".join(lines))


# ======================= /stats =======================
def handle_stats(state, now):
    lots = state["lots"]
    since = state.get("since") or now
    gone_items = [(k, r) for k, r in lots.items() if r.get("g") and now - r["g"] <= STATS_DAYS * 86400]
    gone = [r for _, r in gone_items]
    active = sum(1 for r in lots.values() if not r.get("g"))
    head = f"<b>Статистика спроса</b>\nСлежу с {fmt_date(since)}, на странице сейчас: {active}"
    if not gone:
        send(head + "\nИсчезнувших лотов пока нет. Данные копятся, статистика появится позже.")
        return
    life_all = [r["g"] - r["f"] for r in gone if not r.get("b") and r["g"] >= r["f"]]
    head += f"\nУшло за {STATS_DAYS} дн: {len(gone)} (вероятно, проданы или сняты)"
    if life_all:
        head += f"\nТипичная «жизнь» лота: {fmt_dur(median(life_all))}"
    else:
        head += "\nВремя жизни пока не считается: лоты стоят с момента запуска бота"

    def row(label, recs, width=14):
        life = [r["g"] - r["f"] for r in recs if not r.get("b") and r["g"] >= r["f"]]
        life_s = fmt_dur(median(life)) if life else "—"
        price_s = f"{fmt_price(median([r['p'] for r in recs]))} ₽"
        return f"{label:<{width}}{len(recs):>4}  {life_s:<9}{price_s:>8}"

    by_ar = defaultdict(list)
    for r in gone:
        by_ar[ar_bucket(r.get("a"))].append(r)
    rows = [f"{'По рангу':<14}{'шт':>4}  {'жизнь':<9}{'цена':>8}"]
    for b in BUCKET_ORDER:
        if by_ar.get(b):
            rows.append(row(f"AR {b}", by_ar[b]))

    val = Valuer(lots, now)
    bands = {"дешевле −20%": [], "около рынка": [], "дороже +20%": []}
    for lid, r in gone_items[-400:]:
        if r.get("v") != REC_V or r.get("h"):
            continue
        res = val.value(rec_features(r), exclude=lid)
        if not res or res["low"]:
            continue
        score = r["p"] / res["fair"] - 1
        key = "дешевле −20%" if score <= -DEAL_DROP else "дороже +20%" if score >= DEAL_DROP else "около рынка"
        bands[key].append(r)
    body = "<pre>" + "\n".join(rows) + "</pre>"
    if any(bands.values()):
        rows2 = [f"{'Цена к рынку':<14}{'шт':>4}  {'жизнь':<9}{'цена':>8}"]
        for label, recs in bands.items():
            if recs:
                rows2.append(row(label, recs))
        body += "<pre>" + "\n".join(rows2) + "</pre>"
    body += "<i>Лот пропал со страницы = продан или снят. Чем короче жизнь, тем больше спрос.</i>"
    send(head + "\n" + body)


# ======================= УЧЁТ ПРИБЫЛИ =======================
def money(tok):
    m = re.match(r"(\d+(?:[.,]\d+)?)", tok.replace(" ", ""))
    return float(m.group(1).replace(",", ".")) if m else None


def take_money(tokens):
    """Сумма из начала списка слов: '1200', '1 200', '450₽'. Возвращает (сумма, остальные слова)."""
    if not tokens:
        return None, []
    if re.fullmatch(r"\d{1,3}", tokens[0]) and len(tokens) > 1 and re.fullmatch(r"\d{3}", tokens[1]):
        return float(tokens[0] + tokens[1]), tokens[2:]
    return money(tokens[0]), tokens[1:]


def entry_id(tok):
    tok = tok.lstrip("#")
    return int(tok) if tok.isdigit() else None


def net_of_fee(price):
    return price * (1 - FEE_PERCENT / 100)


def stock_summary(ledger):
    stock = [r for r in ledger if r["sold"] is None]
    return len(stock), sum(r["cost"] for r in stock)


def cmd_buy(args, state, now):
    cost, rest = take_money(args)
    if cost is None:
        send("Формат: /buy цена заметка\nНапример: /buy 450 Арлекино AR50 Европа")
        return
    ledger = state["ledger"]
    nid = max((r["id"] for r in ledger), default=0) + 1
    note = " ".join(rest)[:100]
    ledger.append({"id": nid, "cost": cost, "note": note, "ts": int(now), "sold": None})
    n, total = stock_summary(ledger)
    send(
        f"<b>Куплено #{nid}</b> · {fmt_price(cost)} ₽\n"
        + (f"{html.escape(note)}\n" if note else "")
        + f"В наличии: {n} шт на {fmt_price(total)} ₽"
    )


def cmd_sell(args, state, now):
    rid = entry_id(args[0]) if len(args) >= 2 else None
    price, _ = take_money(args[1:])
    if rid is None or price is None:
        send("Формат: /sell номер цена\nНапример: /sell 3 1900")
        return
    entry = next((r for r in state["ledger"] if r["id"] == rid), None)
    if not entry:
        send(f"Записи #{rid} нет. Номера смотри в /profit.")
        return
    if entry["sold"] is not None:
        send(f"#{rid} уже продан за {fmt_price(entry['sold'])} ₽. Чтобы исправить: /del {rid} и запиши заново.")
        return
    entry["sold"], entry["sold_ts"] = price, int(now)
    net = net_of_fee(price)
    profit = net - entry["cost"]
    roi = profit / entry["cost"] * 100 if entry["cost"] else 0
    note = f"\n{html.escape(entry['note'])}" if entry["note"] else ""
    send(
        f"<b>Продано #{rid}</b> · {fmt_price(price)} ₽{note}\n"
        f"После комиссии {FEE_PERCENT}%: {fmt_price(net)} ₽\n"
        f"Прибыль: <b>{fmt_signed(profit)} ₽</b> (ROI {fmt_signed(roi)}%)"
    )


def cmd_del(args, state):
    rid = entry_id(args[0]) if args else None
    entry = next((r for r in state["ledger"] if r["id"] == rid), None) if rid else None
    if not entry:
        send("Формат: /del номер\nНомера смотри в /profit.")
        return
    state["ledger"].remove(entry)
    send(f"Запись #{rid} удалена.")


def cmd_profit(state, now):
    ledger = state["ledger"]
    if not ledger:
        send("Записей пока нет.\nДобавь покупку: /buy 450 заметка\nКогда продашь: /sell номер цена")
        return
    sold = [r for r in ledger if r["sold"] is not None]
    n_stock, cost_stock = stock_summary(ledger)
    revenue = sum(r["sold"] for r in sold)
    net = sum(net_of_fee(r["sold"]) for r in sold)
    cost_sold = sum(r["cost"] for r in sold)
    profit = net - cost_sold
    roi = profit / cost_sold * 100 if cost_sold else 0
    lines = [
        "<b>Учёт прибыли</b>",
        f"Продано: {len(sold)} шт на {fmt_price(revenue)} ₽",
        f"После комиссии {FEE_PERCENT}%: {fmt_price(net)} ₽, закупка {fmt_price(cost_sold)} ₽",
        f"Прибыль: <b>{fmt_signed(profit)} ₽</b>" + (f" · ROI {fmt_signed(roi)}%" if sold else ""),
    ]
    if sold:
        lines.append(f"В среднем с продажи: {fmt_signed(profit / len(sold))} ₽")
    lines.append(f"В наличии: {n_stock} шт на {fmt_price(cost_stock)} ₽")
    stock = [r for r in ledger if r["sold"] is None]
    if stock:
        lines.append("")
        lines.append("<b>В наличии</b>")
        val = Valuer(state["lots"], now)
        for r in stock[-10:]:
            days = int((now - r["ts"]) // 86400)
            note = html.escape(r["note"]) if r["note"] else "без заметки"
            mkt = ""
            if r["note"]:
                f = lot_features({"desc": r["note"], "server": ""})
                res = val.value(f) if recognized(f) else None
                if res:
                    mkt = f" · рынок ≈ {fmt_price(res['fair'])} ₽"
            lines.append(f"#{r['id']} · {fmt_price(r['cost'])} ₽ · {note} · {days} дн{mkt}")
    if sold:
        lines.append("")
        lines.append("<b>Последние продажи</b>")
        for r in sorted(sold, key=lambda x: x.get("sold_ts", 0))[-5:]:
            p = net_of_fee(r["sold"]) - r["cost"]
            note = html.escape(r["note"]) if r["note"] else "без заметки"
            lines.append(f"#{r['id']} · {fmt_signed(p)} ₽ · {note}")
    send("\n".join(lines))


# ======================= РЫНОК FUNPAY: /top =======================
HOME_URL = "https://funpay.com/"
CAT_REFRESH = 7 * 86400  # как часто обновлять список категорий
CRAWL_NEW = 8  # сколько новых категорий открывать за запуск
CRAWL_PAGES = 12  # всего страниц за запуск
CRAWL_TIME = 100  # максимум секунд на обход за запуск
CRAWL_PAUSE = 1.5  # пауза между страницами, сек
BIG_LOTS = 30  # категории от этого размера обновляются чаще
TRACK_EVERY = 3 * 3600  # частота обновления крупных категорий
SMALL_EVERY = 24 * 3600  # частота обновления мелких категорий
MIN_DT = 1800  # минимальный интервал между снимками категории
MIN_SPAN = 6 * 3600  # сколько часов наблюдений нужно для оценки оборота
RANK_MIN_LOTS = 20  # минимум лотов в категории для рейтинга
RANK_MIN_SELLERS = 5  # минимум продавцов для рейтинга
MIN_TURN = 500  # минимум оборота (₽ в сутки), чтобы попасть в рейтинг
TOP_N = 10


def fetch_categories():
    """Список категорий лотов с главной страницы FunPay: {id: {'gm': игра, 'nm': категория}}."""
    r = requests.get(HOME_URL, headers=HEADERS, cookies={"cy": "rub"}, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    cats, title_links = {}, {}
    for a in soup.select('a[href*="/lots/"]'):
        m = re.search(r"/lots/(\d+)(?:/|$|\?|#)", a.get("href", ""))
        if not m:
            continue
        cid = m.group(1)
        text = a.get_text(" ", strip=True)
        if a.find_parent(class_="game-title"):
            title_links.setdefault(cid, text)
            continue
        item = a.find_parent(class_="promo-game-item")
        game_el = item.select_one(".game-title") if item else None
        game = game_el.get_text(" ", strip=True) if game_el else ""
        cats.setdefault(cid, {"gm": game, "nm": text})
    for cid, text in title_links.items():
        cats.setdefault(cid, {"gm": "", "nm": text})
    return cats


def fetch_category(cid):
    """Загружает страницу категории. Возвращает (лоты в рублях или None, заголовок страницы)."""
    r = requests.get(f"https://funpay.com/lots/{cid}/", headers=HEADERS, cookies={"cy": "rub"}, timeout=25)
    if r.status_code == 404:
        return [], ""
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    items = parse_soup(soup)
    if not items:
        return [], title
    units = Counter(i["unit"] for i in items)
    if units.most_common(1)[0][0] != "₽":
        return None, title
    return [i for i in items if i["unit"] == "₽"], title


def update_category(rec, lots, title, now):
    """Обновляет снимок категории и считает, сколько лотов ушло с прошлой проверки."""
    ids = [int(i["id"]) for i in lots]
    n = len(lots)
    prices = sorted(i["price"] for i in lots)
    if title and not rec.get("gm"):
        rec["tt"] = title[:40]
    if rec.get("t"):
        dt = now - rec["t"]
        if dt < MIN_DT:
            return False
        if rec.get("n", 0) >= 20 and n < 0.5 * rec["n"]:
            print(f"Категория {title}: страница пришла неполной, пропускаю")
            return False
        if rec.get("mx"):
            new = sum(1 for x in ids if x > rec["mx"])  # новые лоты имеют бо́льшие номера
            gone = max(0, rec["n"] + new - n)  # было + пришло - осталось = ушло
            decay = 0.5 ** (dt / (3 * 86400))  # старые данные постепенно «забываются»
            rec["g"] = rec.get("g", 0) * decay + gone
            rec["s"] = rec.get("s", 0) * decay + dt
    rec["n"] = n
    rec["mx"] = max([rec.get("mx", 0)] + ids)
    rec["t"] = int(now)
    rec["p"] = round(median(prices), 1) if prices else 0
    rec["sl"] = len({i["seller"] for i in lots if i["seller"]})
    return True


def pick_categories(cats, now):
    """Сначала новые категории, затем те, что давно не обновлялись."""
    fresh = [c for c, r in cats.items() if not r.get("t") and now - r.get("bad", 0) > 7 * 86400]
    due = []
    for c, r in cats.items():
        if not r.get("t"):
            continue
        every = TRACK_EVERY if r.get("n", 0) >= BIG_LOTS else SMALL_EVERY
        if now - r["t"] >= every:
            due.append((r["t"], c))
    due.sort()
    picked = fresh[:CRAWL_NEW]
    picked += [c for _, c in due][: CRAWL_PAGES - len(picked)]
    if len(picked) < CRAWL_PAGES:
        picked += [c for c in fresh[CRAWL_NEW:]][: CRAWL_PAGES - len(picked)]
    return picked


def crawl_market(state, now):
    """Обходит часть категорий FunPay за запуск. Ничего не ломает в основной работе при ошибках."""
    mk = state["mkt"]
    if now < mk.get("pause", 0):
        return
    t0 = time.monotonic()
    if now - mk["ts"] > (CAT_REFRESH if mk["cats"] else 3600):
        try:
            found = fetch_categories()
            mk["ts"] = int(now)
            if found:
                mk.pop("fail", None)
                for cid, v in found.items():
                    rec = mk["cats"].setdefault(cid, {})
                    rec["gm"], rec["nm"] = v["gm"][:40], v["nm"][:40]
            else:
                mk["fail"] = int(now)
                print("На главной странице не найдено категорий (возможно, изменилась вёрстка)")
        except (requests.RequestException, ValueError) as e:
            print(f"Список категорий не загрузился: {e}")
    if not mk["cats"]:
        return
    fails = done = 0
    for cid in pick_categories(mk["cats"], now):
        if time.monotonic() - t0 > CRAWL_TIME:
            break
        rec = mk["cats"][cid]
        try:
            lots, title = fetch_category(cid)
        except requests.RequestException as e:
            fails += 1
            print(f"Категория {cid}: {e}")
            if fails >= 3:
                mk["pause"] = int(now + 1800)  # похоже на блокировку: пауза на полчаса
                print("Несколько ошибок подряд, обход рынка приостановлен на 30 минут")
                break
            continue
        if lots is None:
            rec["bad"] = int(now)  # цены не в рублях
        else:
            update_category(rec, lots, title, now)
            done += 1
        time.sleep(CRAWL_PAUSE)
    print(f"Обход рынка: страниц {done}, всего категорий {len(mk['cats'])}")


def cat_label(rec, cid):
    gm, nm = rec.get("gm", ""), rec.get("nm", "")
    if gm and nm:
        return f"{gm} — {nm}"
    return gm or rec.get("tt") or nm or f"категория {cid}"


def eligible(rec):
    return (
        rec.get("s", 0) >= MIN_SPAN
        and rec.get("n", 0) >= RANK_MIN_LOTS
        and rec.get("sl", 0) >= RANK_MIN_SELLERS
        and rec.get("p", 0) > 0
    )


def handle_top(args, state):
    cats = state["mkt"]["cats"]
    n_top, by_cat, words = TOP_N, False, []
    for a in args:
        if a.isdigit():
            n_top = max(1, min(30, int(a)))
        elif norm(a) in ("категории", "категория", "cat"):
            by_cat = True
        else:
            words.append(norm(a))
    visited = sum(1 for r in cats.values() if r.get("t"))
    ready = sum(1 for r in cats.values() if eligible(r))
    progress = f"Охвачено категорий: {visited} из {len(cats)} · с данными для оценки: {ready}"
    if not cats:
        if state["mkt"].get("fail"):
            send(
                "<b>Топ игр и сервисов</b>\nНа главной странице FunPay бот не нашёл список категорий, "
                "возможно, изменилась вёрстка. Напиши мне, и я поправлю разбор."
            )
        else:
            send("<b>Топ игр и сервисов</b>\nБот ещё не собрал список категорий FunPay. Он начнёт при ближайших проверках.")
        return

    rows = {}
    for cid, rec in cats.items():
        label = cat_label(rec, cid)
        if words and not all(w in norm(label) for w in words):
            continue
        if not eligible(rec):
            continue
        per_day = rec["g"] / (rec["s"] / 86400)
        turn = per_day * rec["p"]
        key = cid if by_cat else (rec.get("gm") or label)
        d = rows.setdefault(
            key, {"name": label if by_cat else (rec.get("gm") or label),
                  "turn": 0.0, "sales": 0.0, "sellers": 0, "best": (0.0, "")}
        )
        d["turn"] += turn
        d["sales"] += per_day
        d["sellers"] += rec["sl"]
        if turn > d["best"][0]:
            d["best"] = (turn, rec.get("nm") or label)
    ranked = [d for d in rows.values() if d["turn"] >= MIN_TURN and d["sellers"] >= RANK_MIN_SELLERS and d["sales"] > 0]
    for d in ranked:
        d["score"] = d["turn"] / math.sqrt(d["sellers"])
    ranked.sort(key=lambda d: d["score"], reverse=True)

    what = "категорий" if by_cat else "игр и сервисов"
    flt = f" · «{html.escape(' '.join(words))}»" if words else ""
    if not ranked:
        send(
            f"<b>Топ {what}</b>{flt}\n{progress}\n"
            f"Для оценки нужно минимум {MIN_SPAN // 3600} часов наблюдений по категории, "
            "данные копятся. Загляни позже."
        )
        return
    blocks = []
    for i, d in enumerate(ranked[:n_top], 1):
        sales = f"{d['sales']:.0f}" if d["sales"] >= 10 else f"{d['sales']:.1f}"
        lines = [
            f"<b>{i}. {html.escape(d['name'])}</b>",
            f"≈ {fmt_price(d['turn'])} ₽/сутки · продаж {sales} · ср. чек {fmt_price(d['turn'] / d['sales'])} ₽",
            f"Продавцов: {d['sellers']} · на продавца ≈ {fmt_price(d['turn'] / d['sellers'])} ₽/сутки",
        ]
        if not by_cat and d["best"][1]:
            lines.append(f"Лучше всего: {html.escape(d['best'][1])} ({d['best'][0] / d['turn'] * 100:.0f}%)")
        blocks.append("\n".join(lines))
    header = f"<b>Топ-{min(n_top, len(ranked))} {what}</b>{flt}\nпо обороту с учётом конкуренции\n{progress}"
    blocks.append(
        "<i>Продажа = лот пропал со страницы (продан или снят). Рейтинг = оборот ÷ √продавцов: "
        "учитывает и размер рынка, и конкуренцию. Закупочную цену бот не знает.</i>"
    )
    send_blocks(header, blocks)


# ======================= КОМАНДЫ =======================
HELP = (
    "<b>Команды</b>\n"
    "/list — список лотов в диапазоне цен\n"
    "/find слово ранг — поиск по названию, например: /find Арлекино 50\n"
    "/best — лоты по цене за легендарку\n"
    "/deals — выгодные лоты с прогнозом прибыли\n"
    "/watch слова ранг цена — наблюдение, например: /watch Арлекино 50 до 800\n"
    "/unwatch 1 — удалить наблюдение\n"
    "/price ранг 50 европа Арлекино … — оценка и цена продажи аккаунта\n"
    "/stats — статистика спроса\n"
    "/top — топ игр и сервисов для заработка (/top 20, /top слово, /top категории)\n"
    "/profit — учёт прибыли\n"
    "/buy 450 заметка — записать покупку\n"
    "/sell 3 1900 — записать продажу записи №3\n"
    "/del 3 — удалить запись\n\n"
    "<b>Фильтры для /best и /deals</b>\n"
    "регион (европа, азия, америка, tw), ранг (40+, 50, 40-55), "
    "цена (до 3000, от 500, цена 500-3000), надёжные, прибыль 300 — в любом порядке.\n"
    "Пример: /deals европа 40+ до 3000 надёжные прибыль 300"
)

REMOTE = {"/list", "/find", "/best", "/deals", "/watch"}  # этим командам нужна свежая страница FunPay


def cmd_name(text):
    return text.split()[0].split("@")[0].lower()


def handle_local(text, state, now, model_cache):
    cmd, args = cmd_name(text), text.split()[1:]
    if cmd == "/buy":
        cmd_buy(args, state, now)
    elif cmd == "/sell":
        cmd_sell(args, state, now)
    elif cmd == "/del":
        cmd_del(args, state)
    elif cmd == "/profit":
        cmd_profit(state, now)
    elif cmd == "/stats":
        handle_stats(state, now)
    elif cmd == "/top":
        handle_top(args, state)
    elif cmd == "/price":
        handle_price(args, state, now)
    elif cmd == "/unwatch":
        handle_unwatch(args, state)
    else:
        send(HELP)


def handle_remote(text, matching, items, state, now, val):
    cmd, args = cmd_name(text), text.split()[1:]
    if cmd == "/list":
        if not matching:
            send(f"Подходящих лотов сейчас нет ({price_range()})")
            return
        send_list(
            f"<b>Актуальный список</b>\n{len(matching)} лотов · {price_range()}\nпо возрастанию цены\n",
            matching,
        )
    elif cmd == "/find":
        if not args:
            send("Формат: /find слово ранг\nНапример: /find Арлекино 50")
            return
        ar, words = None, args
        if args[-1].isdigit():
            ar, words = int(args[-1]), args[:-1]
        found = [
            i
            for i in matching
            if (ar is None or extract_ar(i["desc"]) == ar)
            and all(norm(w) in norm(i["desc"]) for w in words)
        ]
        label = " ".join(words) + (f" · AR {ar}" if ar is not None else "")
        label = html.escape(label.strip(" ·"), quote=False)
        if not found:
            send(f"По запросу «{label}» ничего не найдено ({price_range()})")
            return
        found.sort(key=lambda x: x["price"])
        header = f"<b>Найдено: {len(found)}</b> · {label}\n"
        if len(found) > MAX_FIND:
            header += f"показаны {MAX_FIND} самых дешёвых\n"
        send_list(header, found[:MAX_FIND])
    elif cmd == "/best":
        handle_best(args, items)
    elif cmd == "/deals":
        handle_deals(args, items, state, now, val)
    elif cmd == "/watch":
        handle_watch(args, items, state, now, val)


# ======================= СОСТОЯНИЕ =======================
def default_state():
    return {
        "seen": [], "offset": 0, "last_check": 0, "err_sent": 0,
        "lots": {}, "ledger": [], "mk": {}, "since": 0, "cmds": "",
        "mkt": {"ts": 0, "cats": {}, "pause": 0}, "watches": [],
    }


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    data = json.load(open(STATE_FILE))
    if isinstance(data, list):  # старый формат: только список просмотренных лотов
        data = {"seen": data}
    for key, default in default_state().items():
        data.setdefault(key, default)
    for key, default in default_state()["mkt"].items():
        data["mkt"].setdefault(key, default)
    return data


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))


def send_new_lots(new, val):
    evs = {i["id"]: evaluate(i, val) for i in new}
    deals = sorted((i for i in new if is_deal(evs[i["id"]])), key=lambda i: evs[i["id"]]["profit"], reverse=True)
    rest = sorted((i for i in new if not is_deal(evs[i["id"]])), key=lambda i: i["price"])
    ordered = deals + rest
    header = f"<b>Новые лоты: {len(new)}</b>"
    if deals:
        header += f" · выгодных: {len(deals)}"
    if len(ordered) > NEW_SHOW:
        header += f"\nпоказаны {NEW_SHOW} из {len(ordered)}"
    send_blocks(header, [lot_block(i, evs[i["id"]]) for i in ordered[:NEW_SHOW]])


def main():
    state = load_state()
    first_run = state is None
    if first_run:
        state = default_state()
    now = time.time()

    try:
        commands = []
        for u in get_updates(state["offset"]):
            state["offset"] = max(state["offset"], u["update_id"] + 1)
            msg = u.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != str(TG_CHAT):
                continue  # команды принимаются только из твоего чата
            text = (msg.get("text") or "").strip()
            if text.startswith("/"):
                commands.append(text)
        if first_run:
            commands = []

        set_commands(state)

        local = [t for t in commands if cmd_name(t) not in REMOTE]
        remote = [t for t in commands if cmd_name(t) in REMOTE]
        for text in local:  # этим командам страница FunPay не нужна
            handle_local(text, state, now, None)

        due = first_run or now - state["last_check"] >= CHECK_EVERY
        if not remote and not due:
            print("Проверка лотов пока не нужна")
            return

        try:
            items = fetch_rub_items(URL)
        except RuntimeError as e:
            print(e)
            if remote:
                send("Не удалось загрузить лоты с FunPay, попробуй чуть позже")
            if now - state["err_sent"] >= ERR_EVERY:
                send(f"⚠️ {html.escape(str(e))}")
                state["err_sent"] = now
            return
        state["err_sent"] = 0

        drops = track(state, items, now)
        val = Valuer(state["lots"], now)
        matching = [i for i in items if MIN_P <= i["price"] <= MAX_P]

        for text in remote:
            handle_remote(text, matching, items, state, now, val)

        if due:
            seen_set = set(state["seen"])
            new = [i for i in matching if i["id"] not in seen_set]
            announced = set()
            if not first_run:
                try:  # наблюдения /watch: новые и подешевевшие лоты
                    announced = notify_watches(state, items, val, drops)
                except Exception as e:
                    print(f"Наблюдения: {type(e).__name__}: {e}")
            if first_run:
                send_list(
                    f"<b>Мониторинг запущен</b>\n{len(matching)} лотов · {price_range()}\nпо возрастанию цены\n",
                    matching,
                )
            elif new:
                fresh = [i for i in new if i["id"] not in announced]  # о лотах из наблюдений уже написали
                if fresh:
                    send_new_lots(fresh, val)
            state["seen"] = (state["seen"] + [i["id"] for i in new])[-5000:]
            state["last_check"] = now
            print(f"Всего на странице: {len(items)}, подходит: {len(matching)}, новых: {len(new)}")
            if not first_run:
                try:  # подешевевшие лоты и напоминания о залежавшихся
                    notify_drops(drops, items, {i["id"] for i in matching}, val, announced)
                    remind_stale(state, val, now)
                except Exception as e:
                    print(f"Уведомления: {type(e).__name__}: {e}")
            try:
                crawl_market(state, now)
            except Exception as e:  # обход рынка не должен ломать основную работу
                print(f"Обход рынка: {type(e).__name__}: {e}")
    finally:
        if not first_run or state["last_check"]:
            save_state(state)


if __name__ == "__main__":
    main()
