import json
import os
import re
import sys
import time

import requests
from bs4 import BeautifulSoup

URL = os.environ["FUNPAY_URL"]
MIN_P = float(os.environ.get("MIN_PRICE") or 0)
MAX_P = float(os.environ.get("MAX_PRICE") or 10**9)
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT = os.environ["TG_CHAT"]
SEEN_FILE = "seen.json"
CHUNK = 3800  # лимит Telegram 4096 символов на сообщение
DESC_LEN = 120  # сколько символов названия лота показывать

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def fetch(url):
    r = requests.get(url, headers=HEADERS, cookies={"cy": "RUB"}, timeout=30)
    r.raise_for_status()
    return r.text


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
        desc = a.select_one(".tc-desc-text")
        seller = a.select_one(".media-user-name")
        items.append(
            {
                "id": m.group(1),
                "price": price,
                "desc": desc.get_text(" ", strip=True) if desc else "",
                "seller": seller.get_text(" ", strip=True) if seller else "",
                "url": a.get("href"),
            }
        )
    return items


def send(text):
    for _ in range(6):
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data={"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": "true"},
            timeout=30,
        )
        if r.status_code == 429:
            wait = r.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(wait + 1)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Telegram не принял сообщение после нескольких попыток")


def fmt_price(p):
    return f"{p:.2f}".rstrip("0").rstrip(".")


def send_list(header, items, with_link):
    items = sorted(items, key=lambda x: x["price"])
    chunks, cur = [], header
    for n, i in enumerate(items, 1):
        line = f"{n}. {fmt_price(i['price'])} ₽ — {i['desc'][:DESC_LEN]}"
        if with_link:
            line += f"\n{i['url']}"
        if len(cur) + len(line) + 1 > CHUNK:
            chunks.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    chunks.append(cur)
    for c in chunks:
        send(c)
        time.sleep(1.2)


def main():
    items = parse(fetch(URL))
    if not items:
        print("Лоты не найдены: возможно, блокировка или изменилась вёрстка")
        sys.exit(1)

    matching = [i for i in items if MIN_P <= i["price"] <= MAX_P]

    first_run = not os.path.exists(SEEN_FILE)
    seen = [] if first_run else json.load(open(SEEN_FILE))
    seen_set = set(seen)
    new = [i for i in matching if i["id"] not in seen_set]

    if first_run:
        send_list(
            f"Мониторинг запущен. Подходящих лотов: {len(matching)} (по возрастанию цены):",
            matching,
            with_link=False,
        )
    elif new:
        send_list(f"Новых лотов: {len(new)}", new, with_link=True)

    seen = (seen + [i["id"] for i in new])[-5000:]
    json.dump(seen, open(SEEN_FILE, "w"))
    print(f"Всего на странице: {len(items)}, подходит: {len(matching)}, новых: {len(new)}")


if __name__ == "__main__":
    main()
