import html
import json
import os
import re
import sys
import time
from collections import Counter

import requests
from bs4 import BeautifulSoup

LEGENDS_ERROR = ""
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import legends
except Exception as e:  # файл отсутствует, повреждён или с ошибкой
    legends = None
    LEGENDS_ERROR = f"{type(e).__name__}: {e}"

URL = os.environ["FUNPAY_URL"]
MIN_P = float(os.environ.get("MIN_PRICE") or 0)
MAX_P = float(os.environ.get("MAX_PRICE") or 10**9)
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT"]
STATE_FILE = "seen.json"
CHECK_EVERY = 27 * 60  # как часто искать новые лоты (сек)
ERR_EVERY = 6 * 3600  # как часто повторять предупреждение об ошибке
MAX_FIND = 100  # максимум лотов в ответе на /find
CHUNK = 3800  # лимит Telegram 4096 символов на сообщение
DESC_LEN = 70  # сколько символов названия лота показывать

TG = requests.Session()  # одно соединение на все сообщения
API = f"https://api.telegram.org/bot{TG_TOKEN}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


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


def parse(html):
    soup = BeautifulSoup(html, "html.parser")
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
        items.append(
            {
                "id": m.group(1),
                "price": price,
                "unit": unit,
                "desc": desc.get_text(" ", strip=True) if desc else "",
                "seller": seller.get_text(" ", strip=True) if seller else "",
                "server": server.get_text(" ", strip=True) if server else "",
                "url": a.get("href"),
            }
        )
    return items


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
            r = TG.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data=payload,
                timeout=30,
            )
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


AR_RE = re.compile(r"(?<![A-Za-zА-Яа-я])(?:AR|АР)\s*[:\-]?\s*(\d{1,2})(?!\d)", re.I)


def extract_ar(text):
    """Ранг приключений: берём последнее упоминание, оно идёт из характеристик лота."""
    found = AR_RE.findall(text)
    return int(found[-1]) if found else None


def norm(text):
    return text.lower().replace("ё", "е")


def send_list(header, items, with_link=True):
    items = sorted(items, key=lambda x: x["price"])
    width = max(len(fmt_price(i["price"])) for i in items) if items else 1
    head_len = len(re.sub(r"<[^>]+>", "", header))
    chunks, cur, cur_len = [], header, head_len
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


def price_range():
    lo = f"{MIN_P:g}" if MIN_P else "0"
    hi = f"{MAX_P:g}" if MAX_P < 10**9 else "∞"
    return f"{lo}–{hi} ₽"


# ---------- /best: поиск выгодных лотов по цене за легендарку ----------

EV_LO, EV_HI = 50, 75  # лучший диапазон цены за ивентовую легендарку, ₽
ST_LO, ST_HI = 10, 45  # лучший диапазон цены за стандартную легендарку, ₽
STEP, MAX_STEPS = 5, 30  # шаг расширения диапазона и максимум шагов
BEST_SHOW = 20  # сколько лотов показывать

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
    flt = {"region": None, "ar": (None, None), "price": (None, None)}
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
        if t in REGIONS:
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
    return True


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
            mid_e, mid_s = (EV_LO + EV_HI) / 2, (ST_LO + ST_HI) / 2
            hits.sort(key=lambda c: c[0]["price"] / (c[1] * mid_e + c[2] * mid_s))
            return k, hits, len(cands)
    return None, [], len(cands)


def send_blocks(header, blocks):
    """blocks: список (html, длина_видимого_текста). Режет на сообщения и шлёт."""
    header = header.rstrip("\n")
    chunks, cur, cur_len = [], header, len(re.sub(r"<[^>]+>", "", header))
    for block_html, visible in blocks:
        if cur_len + visible + 2 > CHUNK:
            chunks.append(cur)
            cur, cur_len = "", 0
        cur += ("\n\n" if cur else "") + block_html
        cur_len += visible + 2
    chunks.append(cur)
    total = len(chunks)
    for n, c in enumerate(chunks, 1):
        if total > 1:
            c += f"\n\n<i>{n}/{total}</i>"
        if not send(c):
            print(f"Сообщение {n}/{total} не удалось отправить, иду дальше")
        time.sleep(2)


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
    return " · ".join(parts) if parts else "без фильтров"


def handle_best(args, items):
    if legends is None:
        folder = os.path.dirname(os.path.abspath(__file__))
        send(
            "Не удалось загрузить legends.py.\n"
            f"Ошибка: {html.escape(LEGENDS_ERROR)}\n"
            f"Файлы рядом с monitor.py: {html.escape(', '.join(sorted(os.listdir(folder))))}"
        )
        return
    flt, unknown = parse_best_args(args)
    if unknown:
        send(
            "Не понял: " + html.escape(", ".join(unknown))
            + "\nФормат: /best европа 40+ цена 100-800"
        )
        return
    k, hits, n_cands = find_best(items, flt)
    desc_f = html.escape(describe_filters(flt))
    if not n_cands:
        send(
            f"<b>Выгодные лоты</b> · {desc_f}\n"
            "Не нашёл лотов, где названы легендарки (под такие фильтры). "
            "Считаю только по именам в описании."
        )
        return
    best_txt = f"ивент. {EV_LO}–{EV_HI} ₽, станд. {ST_LO}–{ST_HI} ₽"
    if k is None:
        send(
            f"<b>Выгодные лоты</b> · {desc_f}\n"
            f"Лотов с легендарками: {n_cands}. В лучшем диапазоне ({best_txt}) лотов нет, "
            f"и даже при повышении на {STEP * MAX_STEPS} ₽ ничего не нашлось."
        )
        return
    header = f"<b>Выгодные лоты</b> · {desc_f}\n"
    if k == 0:
        header += f"Лучший диапазон ({best_txt}) — есть лоты:\n"
    else:
        cur = f"ивент. {EV_LO + STEP * k}–{EV_HI + STEP * k} ₽, станд. {ST_LO + STEP * k}–{ST_HI + STEP * k} ₽"
        header += (
            f"В лучшем диапазоне ({best_txt}) лотов нет.\n"
            f"Первый уровень с лотами: {cur} (+{STEP * k} ₽).\n"
        )
    header += f"Найдено: {len(hits)}" + (f", показаны {BEST_SHOW} лучших" if len(hits) > BEST_SHOW else "") + "\n"
    blocks = []
    for lot, e, s in hits[:BEST_SHOW]:
        ar = extract_ar(lot["desc"])
        ar_plain = f"AR {ar} · " if ar is not None else ""
        ar_html = f"<b>AR {ar}</b> · " if ar is not None else ""
        per = lot["price"] / (e + s)
        meta = f"ивент {e} · станд {s} · ≈{fmt_price(per)} ₽/лега"
        title = clean_title(lot["desc"])
        url = html.escape(lot["url"], quote=True)
        line1 = f"<code>{fmt_price(lot['price'])} ₽</code>  {ar_html}{meta}"
        line2 = f'<a href="{url}">{html.escape(title, quote=False)}</a>'
        visible = len(fmt_price(lot["price"])) + 3 + len(ar_plain) + len(meta) + 1 + len(title)
        blocks.append((line1 + "\n" + line2, visible))
    send_blocks(header, blocks)


HELP = (
    "Команды:\n"
    "/list — актуальный список лотов\n"
    "/find слово ранг — поиск, например: /find Арлекино 50\n"
    "Слов может быть несколько, ранг можно не указывать.\n"
    "/best — самые выгодные лоты по цене за легендарку, например:\n"
    "/best европа 40+ цена 100-800\n"
    "(регион, ранг и цена — по желанию, в любом порядке; число без слов — это ранг)"
)


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    data = json.load(open(STATE_FILE))
    if isinstance(data, list):  # старый формат: только список просмотренных лотов
        data = {"seen": data}
    for key, default in (("seen", []), ("offset", 0), ("last_check", 0), ("err_sent", 0)):
        data.setdefault(key, default)
    return data


def save_state(state):
    json.dump(state, open(STATE_FILE, "w"))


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


def handle_command(text, matching, items):
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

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
    else:
        send(HELP)


def main():
    state = load_state()
    first_run = state is None
    if first_run:
        state = {"seen": [], "offset": 0, "last_check": 0, "err_sent": 0}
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

        due = first_run or now - state["last_check"] >= CHECK_EVERY
        if not commands and not due:
            print("Команд нет, проверка лотов ещё не нужна")
            return

        try:
            items = fetch_rub_items(URL)
        except RuntimeError as e:
            print(e)
            if commands:
                send("Не удалось загрузить лоты с FunPay, попробуй чуть позже")
            if now - state["err_sent"] >= ERR_EVERY:
                send(f"⚠️ {html.escape(str(e))}")
                state["err_sent"] = now
            return
        state["err_sent"] = 0

        matching = [i for i in items if MIN_P <= i["price"] <= MAX_P]

        for text in commands:
            handle_command(text, matching, items)

        if due:
            seen_set = set(state["seen"])
            new = [i for i in matching if i["id"] not in seen_set]
            if first_run:
                send_list(
                    f"<b>Мониторинг запущен</b>\n{len(matching)} лотов · {price_range()}\nпо возрастанию цены\n",
                    matching,
                )
            elif new:
                send_list(f"<b>Новые лоты: {len(new)}</b>\n", new)
            state["seen"] = (state["seen"] + [i["id"] for i in new])[-5000:]
            state["last_check"] = now
            print(f"Всего на странице: {len(items)}, подходит: {len(matching)}, новых: {len(new)}")
    finally:
        if not first_run or state["last_check"]:
            save_state(state)


if __name__ == "__main__":
    main()
