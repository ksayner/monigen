import html
import json
import os
import re
import sys
import time
from collections import Counter

import requests
from bs4 import BeautifulSoup

URL = os.environ["FUNPAY_URL"]
MIN_P = float(os.environ.get("MIN_PRICE") or 0)
MAX_P = float(os.environ.get("MAX_PRICE") or 10**9)
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT"]
SEEN_FILE = "seen.json"
CHUNK = 3800  # лимит Telegram 4096 символов на сообщение
DESC_LEN = 70  # сколько символов названия лота показывать

TG = requests.Session()  # одно соединение на все сообщения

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
        items.append(
            {
                "id": m.group(1),
                "price": price,
                "unit": unit,
                "desc": desc.get_text(" ", strip=True) if desc else "",
                "seller": seller.get_text(" ", strip=True) if seller else "",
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


def send_list(header, items, with_link=True):
    items = sorted(items, key=lambda x: x["price"])
    width = max(len(fmt_price(i["price"])) for i in items) if items else 1
    head_len = len(re.sub(r"<[^>]+>", "", header))
    chunks, cur, cur_len = [], header, head_len
    for i in items:
        price = fmt_price(i["price"]).rjust(width)
        title = clean_title(i["desc"])
        visible = len(price) + 4 + len(title)
        line = f"<code>{price} ₽</code>  " + (
            f'<a href="{html.escape(i["url"], quote=True)}">{html.escape(title, quote=False)}</a>'
            if with_link and i.get("url")
            else html.escape(title, quote=False)
        )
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


def main():
    try:
        items = fetch_rub_items(URL)
    except RuntimeError as e:
        print(e)
        send(f"⚠️ {html.escape(str(e))}")
        sys.exit(1)

    matching = [i for i in items if MIN_P <= i["price"] <= MAX_P]

    first_run = not os.path.exists(SEEN_FILE)
    seen = [] if first_run else json.load(open(SEEN_FILE))
    seen_set = set(seen)
    new = [i for i in matching if i["id"] not in seen_set]

    if first_run:
        send_list(
            f"<b>Мониторинг запущен</b>\n{len(matching)} лотов · {price_range()}\nпо возрастанию цены\n",
            matching,
        )
    elif new:
        send_list(f"<b>Новые лоты: {len(new)}</b>\n", new)

    seen = (seen + [i["id"] for i in new])[-5000:]
    json.dump(seen, open(SEEN_FILE, "w"))
    print(f"Всего на странице: {len(items)}, подходит: {len(matching)}, новых: {len(new)}")


if __name__ == "__main__":
    main()
