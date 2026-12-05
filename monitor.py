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
DEAL_DROP = 0.20  # лот «выгодный», если дешевле рынка минимум на 20%
MIN_SAMPLE = 8  # минимум лотов в группе по рангу для своей рыночной цены
MARKET_DAYS = 14  # сколько дней проданных/снятых лотов учитывать в рынке
HISTORY_DAYS = 30  # сколько дней хранить исчезнувшие лоты
STATS_DAYS = 7  # период для /stats

# надёжность продавца
MIN_REVIEWS, MIN_STARS, MIN_AGE_M = 10, 4, 3  # отзывов, звёзд, месяцев на сайте

# учёт прибыли
FEE_PERCENT = 10  # комиссия FunPay, % (проверь актуальную и поправь)

CMDS_VERSION = "v5"
COMMANDS = [
    ("list", "Список лотов в диапазоне цен"),
    ("find", "Поиск: /find слово ранг"),
    ("best", "Лоты по цене за легендарку"),
    ("deals", "Оценка выгоды относительно рынка"),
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


def lot_block(lot, e=0, s=0, score=None, fair=None, head_extra=""):
    """Карточка лота: цена и оценка, строка характеристик, название-ссылка."""
    head = f"<code>{fmt_price(lot['price'])} ₽</code>"
    if score is not None:
        txt = fmt_score(score)
        if score <= -DEAL_DROP:
            txt = f"<b>{txt}</b>"
        head += f"  {txt} к рынку (≈{fmt_price(fair)} ₽)"
    if head_extra:
        head += f"  {head_extra}"
    meta = []
    ar = extract_ar(lot["desc"])
    if ar is not None:
        meta.append(f"<b>AR {ar}</b>")
    if e:
        meta.append(f"ивент {e}")
    if s:
        meta.append(f"станд {s}")
    flags = seller_flags(lot)
    if flags:
        meta.append("⚠ " + ", ".join(flags))
    lines = [head]
    if meta:
        lines.append(" · ".join(meta))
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
    """Разбирает число, диапазон (40-55), '40+', 'до N', 'от N'.
    Возвращает (lo, hi, одиночное_число, новый_индекс, что-то_разобрано)."""
    lo = hi = None
    bare = False
    start = i
    while i < len(toks):
        t = toks[i]
        m = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)", t)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
        elif re.fullmatch(r"\d+\+", t):
            lo = int(t[:-1])
        elif t in ("до", "от") and i + 1 < len(toks) and toks[i + 1].isdigit():
            if t == "до":
                hi = int(toks[i + 1])
            else:
                lo = int(toks[i + 1])
            i += 1
        elif t.isdigit() and lo is None and hi is None:
            lo = hi = int(t)
            bare = True
        else:
            break
        i += 1
    return lo, hi, bare, i, i > start


def parse_best_args(args):
    flt = {"region": None, "ar": (None, None), "price": (None, None), "trusted": False}
    unknown = []
    toks = [a.lower().replace("₽", "").replace("ё", "е") for a in args]
    i = 0
    while i < len(toks):
        t = toks[i]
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
            lo, hi, _, i, _ = parse_range(toks, i)
            flt["ar"] = (lo, hi)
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
    return " · ".join(parts) if parts else "без фильтров"


# ======================= ИСТОРИЯ ЛОТОВ И РЫНОК =======================
AR_BUCKETS = [(20, "1–20"), (35, "21–35"), (45, "36–45"), (55, "46–55"), (999, "56+")]
BUCKET_ORDER = [b for _, b in AR_BUCKETS] + ["?"]


def ar_bucket(ar):
    if ar is None:
        return "?"
    for top, label in AR_BUCKETS:
        if ar <= top:
            return label
    return "?"


def weight(e, s):
    return e * MID_E + s * MID_S


def track(state, items, now):
    """Ведёт историю: когда лот появился, какая цена, когда исчез (вероятно, продан)."""
    lots = state["lots"]
    baseline = not lots
    if not state.get("since"):
        state["since"] = int(now)
    present = {i["id"]: i for i in items}
    active = [k for k, r in lots.items() if not r.get("g")]
    glitch = bool(active) and len(present) < 0.6 * len(active)  # страница пришла неполной

    for lid, lot in present.items():
        rec = lots.get(lid)
        if rec is None:
            e, s = legend_counts(lot["desc"])
            lots[lid] = {
                "p": round(lot["price"], 2), "e": e, "s": s, "a": extract_ar(lot["desc"]),
                "f": int(now), "g": 0, "b": 1 if baseline else 0,
            }
        else:
            rec["p"] = round(lot["price"], 2)
            if rec.get("g") or rec.get("m"):
                rec["g"] = 0
                rec.pop("m", None)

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


def market_model(lots, now):
    """Рыночная цена «за единицу легендарок» по группам ранга (медиана текущих и недавно исчезнувших лотов)."""
    per, allr = defaultdict(list), []
    for rec in lots.values():
        g = rec.get("g", 0)
        if g and now - g > MARKET_DAYS * 86400:
            continue
        w = weight(rec["e"], rec["s"])
        if w <= 0:
            continue
        r = rec["p"] / w
        per[ar_bucket(rec.get("a"))].append(r)
        allr.append(r)
    if not allr:
        return None
    base = (median(allr), len(allr), True)
    model = {"all": (base[0], base[1], False)}
    for b in BUCKET_ORDER:
        lst = per.get(b, [])
        model[b] = (median(lst), len(lst), False) if len(lst) >= MIN_SAMPLE else base
    return model


def snapshot_market(state, model, now):
    """Раз в сутки сохраняет рыночные цены, чтобы видеть тренд."""
    if not model:
        return
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    mk = state.setdefault("mk", {})
    if day not in mk:
        mk[day] = {b: [round(v[0], 3), v[1]] for b, v in model.items() if not v[2]}
        for d in sorted(mk)[:-60]:
            del mk[d]


def lot_eval(lot, model):
    if not model:
        return None
    e, s = legend_counts(lot["desc"])
    if not e + s:
        return None
    ratio = model[ar_bucket(extract_ar(lot["desc"]))][0]
    fair = ratio * weight(e, s)
    return {"e": e, "s": s, "fair": fair, "score": lot["price"] / fair - 1}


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
        lot_block(lot, e, s, head_extra=f"≈{fmt_price(lot['price'] / (e + s))} ₽/лега")
        for lot, e, s in hits[:BEST_SHOW]
    ]
    send_blocks(header, blocks)


# ======================= /deals =======================
def market_table(model):
    rows = []
    for b in BUCKET_ORDER:
        r, n, fallback = model[b]
        if fallback or n < MIN_SAMPLE:
            continue
        rows.append(f"AR {b:<6} {r * MID_E:>4.0f} / {r * MID_S:<4.0f} n={n}")
    r, n, _ = model["all"]
    rows.append(f"Все ранги {r * MID_E:>4.0f} / {r * MID_S:<4.0f} n={n}")
    return "<pre>" + "\n".join(rows) + "</pre>"


def handle_deals(args, items, state, now, model):
    if need_legends():
        return
    flt, unknown = parse_best_args(args)
    if unknown:
        return bad_args(unknown, "/deals европа 40+ цена до 3000 надёжные")
    desc_f = html.escape(describe_filters(flt))
    title = f"<b>Оценка выгоды</b> · {desc_f}"
    if not model:
        send(f"{title}\nПока мало данных о рынке: бот копит историю цен. Загляни через несколько проверок.")
        return
    cands = []
    for lot in items:
        if lot_passes(lot, flt):
            ev = lot_eval(lot, model)
            if ev:
                cands.append((lot, ev))
    if not cands:
        send(f"{title}\nНет лотов с названными легендарками под эти фильтры.")
        return

    trend = ""
    week_ago = time.strftime("%Y-%m-%d", time.gmtime(now - 7 * 86400))
    old = state.get("mk", {}).get(week_ago, {}).get("all")
    if old and old[0]:
        trend = f"\nРынок за неделю: {fmt_score(model['all'][0] / old[0] - 1)}"
    header = (
        f"{title}\nРынок, ₽ за легу (ивент / станд):\n{market_table(model)}"
        f"Оценено лотов: {len(cands)}{trend}"
    )
    cands.sort(key=lambda c: c[1]["score"])
    deals = [c for c in cands if c[1]["score"] <= -DEAL_DROP]
    if deals:
        shown = deals[:DEALS_SHOW]
        header += f"\n<b>Дешевле рынка на {round(DEAL_DROP * 100)}%+: {len(deals)}</b>"
        if len(deals) > DEALS_SHOW:
            header += f", показаны {DEALS_SHOW} лучших"
    else:
        shown = cands[:5]
        header += "\nЯвно выгодных нет, ближайшие к рынку:"
    blocks = [lot_block(lot, ev["e"], ev["s"], ev["score"], ev["fair"]) for lot, ev in shown]
    send_blocks(header, blocks)


# ======================= /stats =======================
def handle_stats(state, now):
    lots = state["lots"]
    since = state.get("since") or now
    gone = [r for r in lots.values() if r.get("g") and now - r["g"] <= STATS_DAYS * 86400]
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

    model = market_model(lots, now)
    bands = {"дешевле −20%": [], "около рынка": [], "дороже +20%": []}
    if model:
        for r in gone:
            w = weight(r["e"], r["s"])
            if w <= 0:
                continue
            score = r["p"] / (model[ar_bucket(r.get("a"))][0] * w) - 1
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
        for r in stock[-10:]:
            days = int((now - r["ts"]) // 86400)
            note = html.escape(r["note"]) if r["note"] else "без заметки"
            lines.append(f"#{r['id']} · {fmt_price(r['cost'])} ₽ · {note} · {days} дн")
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
    "/deals — оценка выгоды относительно рынка\n"
    "/stats — статистика спроса\n"
    "/top — топ игр и сервисов для заработка (/top 20, /top слово, /top категории)\n"
    "/profit — учёт прибыли\n"
    "/buy 450 заметка — записать покупку\n"
    "/sell 3 1900 — записать продажу записи №3\n"
    "/del 3 — удалить запись\n\n"
    "<b>Фильтры для /best и /deals</b>\n"
    "регион (европа, азия, америка, tw), ранг (40+, 50, 40-55), "
    "цена (цена до 3000, цена 500-3000), надёжные — в любом порядке.\n"
    "Пример: /deals европа 40+ цена до 3000 надёжные"
)

REMOTE = {"/list", "/find", "/best", "/deals"}  # этим командам нужна свежая страница FunPay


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
    else:
        send(HELP)


def handle_remote(text, matching, items, state, now, model):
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
        handle_deals(args, items, state, now, model)


# ======================= СОСТОЯНИЕ =======================
def default_state():
    return {
        "seen": [], "offset": 0, "last_check": 0, "err_sent": 0,
        "lots": {}, "ledger": [], "mk": {}, "since": 0, "cmds": "",
        "mkt": {"ts": 0, "cats": {}, "pause": 0},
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


def send_new_lots(new, model):
    evals = {i["id"]: lot_eval(i, model) for i in new}

    def is_deal(i):
        ev = evals[i["id"]]
        return bool(ev) and ev["score"] <= -DEAL_DROP

    deals = sorted((i for i in new if is_deal(i)), key=lambda i: evals[i["id"]]["score"])
    rest = sorted((i for i in new if not is_deal(i)), key=lambda i: i["price"])
    ordered = deals + rest
    header = f"<b>Новые лоты: {len(new)}</b>"
    if deals:
        header += f" · выгодных: {len(deals)}"
    if len(ordered) > NEW_SHOW:
        header += f"\nпоказаны {NEW_SHOW} из {len(ordered)}"
    blocks = []
    for i in ordered[:NEW_SHOW]:
        ev = evals[i["id"]]
        if ev:
            blocks.append(lot_block(i, ev["e"], ev["s"], ev["score"], ev["fair"]))
        else:
            blocks.append(lot_block(i))
    send_blocks(header, blocks)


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

        track(state, items, now)
        model = market_model(state["lots"], now)
        snapshot_market(state, model, now)
        matching = [i for i in items if MIN_P <= i["price"] <= MAX_P]

        for text in remote:
            handle_remote(text, matching, items, state, now, model)

        if due:
            seen_set = set(state["seen"])
            new = [i for i in matching if i["id"] not in seen_set]
            if first_run:
                send_list(
                    f"<b>Мониторинг запущен</b>\n{len(matching)} лотов · {price_range()}\nпо возрастанию цены\n",
                    matching,
                )
            elif new:
                send_new_lots(new, model)
            state["seen"] = (state["seen"] + [i["id"] for i in new])[-5000:]
            state["last_check"] = now
            print(f"Всего на странице: {len(items)}, подходит: {len(matching)}, новых: {len(new)}")
            try:
                crawl_market(state, now)
            except Exception as e:  # обход рынка не должен ломать основную работу
                print(f"Обход рынка: {type(e).__name__}: {e}")
    finally:
        if not first_run or state["last_check"]:
            save_state(state)


if __name__ == "__main__":
    main()
