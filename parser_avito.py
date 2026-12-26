#!/usr/bin/env python3
"""Парсер Авито → data/companies.json + data/report.json + data/debug.json"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlencode

import requests

ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "data" / "companies.json"
REPORT_FILE = ROOT / "data" / "report.json"
DEBUG_FILE = ROOT / "data" / "debug.json"

UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.6 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36",
]

CITY_SLUGS = {
    "москва": "moskva",
    "санкт-петербург": "sankt-peterburg",
    "екатеринбург": "ekaterinburg",
    "челябинск": "chelyabinsk",
    "новосибирск": "novosibirsk",
    "казань": "kazan",
    "нижний новгород": "nizhniy_novgorod",
    "самара": "samara",
    "ростов-на-дону": "rostov-na-donu",
    "уфа": "ufa",
    "красноярск": "krasnoyarsk",
    "пермь": "perm",
    "воронеж": "voronezh",
    "волгоград": "volgograd",
    "омск": "omsk",
    "тюмень": "tyumen",
    "сочи": "sochi",
    "калининград": "kaliningrad",
    "краснодар": "krasnodar",
    "саратов": "saratov",
}

BLOCK_MARKERS = [
    "доступ ограничен",
    "подтвердите, что вы не робот",
    "captcha",
    "too many requests",
    "запросы с вашего ip",
]

PHONE_RE = re.compile(r"\+?\d[\d\s\-\(\)]{8,18}\d")
DOMAIN_RE = re.compile(
    r"\b((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:ru|com|net|org|su|by|kz|pro|shop|site|online|store))\b",
    re.I,
)
IGNORE_DOMAINS = {
    "avito.ru", "avito.com", "t.me", "vk.com", "wa.me",
    "instagram.com", "youtube.com", "telegram.org",
}

# у объявления Авито ссылка всегда кончается на -1234567890 или _1234567890
LISTING_TAIL_RE = re.compile(r"[-_](\d{6,})$")

DEFAULT_CONFIG = {
    "cities": ["Екатеринбург"],
    "queries": ["натяжные потолки", "автосервис"],
    "pages": 1,
    "delay": [3, 8],
    "max_requests": 6,
    "only_no_site": True,
    "debug": True,
}

# сюда складываем образец объявления для разбора
_DEBUG = {
    "raw_item": None,
    "links_found": 0,
    "links_sample": [],
    "items_total": 0,
}


class Blocked(Exception):
    """Авито вернул капчу / 403 — дальше идти смысла нет."""


# ============================ URL / запросы ============================


def city_slug(city: str) -> str:
    return CITY_SLUGS.get(city.strip().lower(), "all")


def build_url(city: str, query: str, page: int) -> str:
    base = f"https://www.avito.ru/{city_slug(city)}"
    return f"{base}?{urlencode({'q': query, 'p': page})}"


def is_blocked(html: str) -> bool:
    low = html.lower()
    return any(m in low for m in BLOCK_MARKERS)


class AvitoClient:
    def __init__(self, delay=(3, 8), proxy=None, timeout=30):
        self.session = requests.Session()
        self.delay = delay
        self.proxy = proxy
        self.timeout = timeout

    def _headers(self):
        return {
            "User-Agent": random.choice(UA_POOL),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                      "image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }

    def get(self, url: str, retries: int = 2) -> str:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        last_err = None

        for attempt in range(retries + 1):
            try:
                r = self.session.get(
                    url, headers=self._headers(),
                    timeout=self.timeout, proxies=proxies,
                )
            except requests.RequestException as e:
                last_err = e
                wait = 5 * (attempt + 1)
                print(f"  [~] сеть: {e}; пауза {wait}s")
                time.sleep(wait)
                continue

            if r.status_code in (429, 503):
                wait = 20 * (attempt + 1)
                print(f"  [~] HTTP {r.status_code}; пауза {wait}s")
                time.sleep(wait)
                continue

            if r.status_code in (401, 403, 451):
                raise Blocked(f"HTTP {r.status_code}")

            r.raise_for_status()

            if is_blocked(r.text):
                raise Blocked("капча или заглушка в HTML")

            return r.text

        raise Blocked(f"не достучались: {last_err}")


# ============================ Разбор разметки ============================


def extract_initial_data(html: str):
    patterns = [
        r'window\.__initialData__\s*=\s*"([^"]*)"',
        r"window\.__initialData__\s*=\s*'([^']*)'",
    ]
    for pat in patterns:
        m = re.search(pat, html, re.S)
        if not m:
            continue
        raw = m.group(1)
        for candidate in (unquote(raw), raw):
            try:
                return json.loads(candidate)
            except Exception:
                continue

    m = re.search(r"window\.__initialData__\s*=\s*(\{.*?\})\s*;", html, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass
    return None


def normalize_item(it):
    """Иногда Авито заворачивает объявление в {'type':..,'value':{...}}."""
    if not isinstance(it, dict):
        return None
    if "title" not in it and isinstance(it.get("value"), dict):
        v = it["value"]
        if any(k in v for k in ("title", "url", "urlPath", "id")):
            merged = dict(v)
            for k in ("id", "category", "location", "sellerInfo"):
                if k in it and k not in merged:
                    merged[k] = it[k]
            return merged
    return it


def items_from(data) -> list:
    cat = (data or {}).get("catalog") or {}
    items = cat.get("items") or []
    if isinstance(items, dict):
        items = list(items.values())
    out = []
    for x in items:
        n = normalize_item(x)
        if isinstance(n, dict):
            out.append(n)
    return out


def find_phones(obj, acc=None):
    if acc is None:
        acc = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and "phone" in k.lower():
                for m in PHONE_RE.findall(v):
                    digits = re.sub(r"\D", "", m)
                    if 10 <= len(digits) <= 15:
                        acc.append(m.strip())
            find_phones(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            find_phones(v, acc)
    return acc


def detect_site(text: str) -> str:
    if not text:
        return ""
    for d in DOMAIN_RE.findall(text.lower()):
        if d in IGNORE_DOMAINS or d.endswith("avito.ru"):
            continue
        return d
    return ""


def abs_url(v) -> str:
    if not isinstance(v, str):
        return ""
    s = v.strip().replace("\\/", "/")
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("/"):
        return "https://www.avito.ru" + s
    if s.startswith("www.avito.ru"):
        return "https://" + s
    if s.startswith("http"):
        return s
    return ""


def listing_id_from_url(u: str) -> str:
    """Возвращает числовой ID объявления, если ссылка ведёт на объявление."""
    if not u:
        return ""
    path = u.split("?")[0].split("#")[0].rstrip("/")
    m = LISTING_TAIL_RE.search(path)
    return m.group(1) if m else ""


def collect_listing_links(html: str) -> dict:
    """Ищет по всему HTML пары urlPath/url → ID объявления."""
    links = {}
    for m in re.finditer(r'"(?:urlPath|url|href)"\s*:\s*"((?:\\.|[^"\\])*)"', html):
        u = abs_url(m.group(1))
        if not u or "avito.ru" not in u:
            continue
        low = u.lower()
        if "/all" in low:
            continue
        if "?" in low and ("q=" in low or "p=" in low):
            continue
        lid = listing_id_from_url(u)
        if lid:
            links.setdefault(lid, u)
    return links


def resolve_url(it: dict, links: dict | None = None) -> str:
    cands = []

    def push(v):
        u = abs_url(v)
        if u:
            cands.append(u)

    for k in ("url", "urlPath", "href", "link"):
        push(it.get(k))

    for k in ("iva", "links", "link", "share"):
        sub = it.get(k)
        if isinstance(sub, dict):
            for kk in ("url", "urlPath", "href", "link"):
                push(sub.get(kk))

    def walk(o, depth=0):
        if depth > 3:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("url", "urlPath", "href"):
                    push(v)
                else:
                    walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o[:10]:
                walk(v, depth + 1)

    walk(it)

    for u in cands:
        if listing_id_from_url(u):
            return u

    if links:
        iid = str(it.get("id") or "")
        if iid and iid in links:
            return links[iid]

    return ""


def score_company(c: dict):
    s = 40
    why = []
    if not c.get("site"):
        s += 22
        why.append("сайта нет")
    if c.get("phone"):
        s += 18
        why.append("телефон есть")
    if c.get("address"):
        s += 8
        why.append("адрес есть")
    if c.get("url"):
        s += 4
        why.append("ссылка на объявление")
    if int(c.get("images") or 0) >= 3:
        s += 4
        why.append("фото есть")
    if c.get("description"):
        s += 4
    return min(100, s), why


def stable_id(url: str) -> str:
    return "avito-" + hashlib.md5(url.encode("utf-8")).hexdigest()[:10]


def item_to_company(it: dict, city: str, query: str, links=None):
    it = normalize_item(it) or it
    url = resolve_url(it, links)

    title = (it.get("title") or "").strip()
    seller = it.get("sellerInfo") if isinstance(it.get("sellerInfo"), dict) else {}
    name = (seller.get("name") or title or "").strip()[:120]
    if not name:
        return None

    loc = it.get("location") if isinstance(it.get("location"), dict) else {}
    address = (loc.get("name") or it.get("address") or "").strip()

    cat = it.get("category")
    niche = (cat.get("name") if isinstance(cat, dict) else str(cat or "")).strip() or query

    phones = find_phones(it)
    phone = phones[0] if phones else ""

    desc = it.get("description") if isinstance(it.get("description"), str) else ""
    site = detect_site(desc + " " + title)

    images = it.get("images")
    img_count = len(images) if isinstance(images, list) else 0

    price = ""
    pd = it.get("priceDetailed")
    if isinstance(pd, dict) and pd.get("value"):
        price = str(pd["value"])
    elif it.get("price"):
        price = str(it.get("price"))

    posted = ""
    ts = it.get("sortTimeStamp")
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            posted = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        except Exception:
            posted = ""

    c = {
        "id": stable_id(url or f"{name}|{city}|{phone}"),
        "name": name,
        "city": city,
        "address": address,
        "phone": phone,
        "niche": niche,
        "source": "avito",
        "site": site,
        "url": url,
        "price": price,
        "posted": posted,
        "images": img_count,
        "description": desc[:300],
    }
    c["score"], c["why"] = score_company(c)
    return c


def parse_listing(html: str, city: str, query: str):
    data = extract_initial_data(html)
    if not data:
        return [], 0

    links = collect_listing_links(html)
    _DEBUG["links_found"] += len(links)
    if links and not _DEBUG["links_sample"]:
        _DEBUG["links_sample"] = list(links.values())[:5]

    raw = items_from(data)
    _DEBUG["items_total"] += len(raw)
    if raw and _DEBUG["raw_item"] is None:
        _DEBUG["raw_item"] = raw[0]

    out, skipped = [], 0
    for it in raw:
        c = item_to_company(it, city, query, links)
        if not c:
            skipped += 1
            continue
        if not (c.get("url") or c.get("phone")):
            skipped += 1
            continue
        out.append(c)
    return out, skipped


# ============================ Сохранение / склейка ============================


def norm_key(c: dict) -> str:
    if c.get("phone"):
        return "ph:" + re.sub(r"\D", "", c["phone"])
    name = re.sub(r"\s+", " ", str(c.get("name", ""))).strip().lower()
    return "nm:" + name + "|" + str(c.get("city", "")).strip().lower()


def load_existing() -> list:
    if DATA_FILE.exists():
        try:
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def merge_save(new_items: list):
    old = load_existing()
    by_id = {c["id"]: c for c in old if isinstance(c, dict) and c.get("id")}
    by_key = {}
    for c in old:
        if isinstance(c, dict):
            by_key.setdefault(norm_key(c), c)

    added = 0
    for c in new_items:
        k = norm_key(c)
        existing = by_id.get(c["id"]) or by_key.get(k)
        if existing:
            c["id"] = existing.get("id", c["id"])
        else:
            added += 1
        by_id[c["id"]] = c
        by_key[k] = c

    result = list(by_id.values())
    result.sort(key=lambda x: (
        -int(x.get("score") or 0),
        str(x.get("city", "")),
        str(x.get("name", "")),
    ))

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result, added


# ============================ Основной цикл ============================


def run(cfg: dict, proxy=None):
    cities = cfg.get("cities") or []
    queries = cfg.get("queries") or []
    pages = int(cfg.get("pages", 1))
    delay = cfg.get("delay") or [3, 8]
    max_requests = int(cfg.get("max_requests", 20))
    only_no_site = bool(cfg.get("only_no_site", False))

    if len(delay) != 2:
        delay = [3, 8]

    client = AvitoClient(
        delay=(float(delay[0]), float(delay[1])),
        proxy=proxy or os.getenv("AVITO_PROXY") or None,
    )

    collected = []
    skipped_total = 0
    requests_done = 0
    blocked = False
    reason = ""

    targets = [(c, q, p) for c in cities for q in queries for p in range(1, pages + 1)]
    print(f"[i] задач: {len(targets)}, лимит: {max_requests}, only_no_site={only_no_site}")

    for city, query, page in targets:
        if blocked:
            break
        if requests_done >= max_requests:
            reason = f"достигнут max_requests={max_requests}"
            print(f"[i] {reason}")
            break

        url = build_url(city, query, page)
        print(f"[+] {city} · {query} · стр.{page}")

        try:
            html = client.get(url)
        except Blocked as e:
            blocked = True
            reason = str(e)
            print(f"[!] БЛОК: {e}")
            break

        requests_done += 1
        items, skipped = parse_listing(html, city, query)
        skipped_total += skipped

        if only_no_site:
            items = [c for c in items if not c.get("site")]

        print(f"    +{len(items)} объявлений (пропущено {skipped})")
        collected.extend(items)

        time.sleep(random.uniform(float(delay[0]), float(delay[1])))

    result, added = merge_save(collected)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "requests": requests_done,
        "collected": len(collected),
        "skipped": skipped_total,
        "added": added,
        "total": len(result),
        "blocked": blocked,
        "stopped_reason": reason,
        "only_no_site": only_no_site,
        "links_found": _DEBUG["links_found"],
        "by_city": dict(Counter(str(x.get("city", "?")) for x in result)),
        "by_niche": dict(Counter(str(x.get("niche", "?")) for x in result).most_common(15)),
        "hot": sum(1 for x in result if int(x.get("score") or 0) >= 80),
    }
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if cfg.get("debug", True):
        try:
            DEBUG_FILE.parent.mkdir(parents=True, exist_ok=True)
            DEBUG_FILE.write_text(
                json.dumps(_DEBUG, ensure_ascii=False, indent=2)[:200000],
                encoding="utf-8",
            )
            print(f"[d] отладка → {DEBUG_FILE} (ссылок найдено: {_DEBUG['links_found']})")
        except Exception as e:
            print(f"[d] не смог записать debug: {e}")

    print("\n===== ИТОГ =====")
    print(f"запросов: {requests_done}")
    print(f"собрано: {len(collected)}, пропущено: {skipped_total}, новых: {added}, всего: {len(result)}")
    print(f"горячих (80+): {report['hot']}")
    print(f"ссылок-объявлений найдено в разметке: {_DEBUG['links_found']}")
    print(f"блокировка: {blocked}" + (f" — {reason}" if reason else ""))


def main():
    ap = argparse.ArgumentParser(description="Парсер Авито для лидов")
    ap.add_argument("query", nargs="?", help="одиночный запрос (нужен --city)")
    ap.add_argument("--city", help="город для одиночного режима")
    ap.add_argument("--pages", type=int, help="страниц выдачи")
    ap.add_argument("--config", default="queries.json", help="путь к конфигу")
    ap.add_argument("--proxy", default=None, help="http://user:pass@ip:port")
    args = ap.parse_args()

    if args.query and args.city:
        cfg = {
            "cities": [args.city],
            "queries": [args.query],
            "pages": args.pages or 1,
            "delay": [3, 8],
            "max_requests": 10,
            "only_no_site": True,
            "debug": True,
        }
    else:
        path = ROOT / args.config
        if not path.exists():
            path.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[i] создал конфиг {path}")
            cfg = DEFAULT_CONFIG
        else:
            cfg = json.loads(path.read_text(encoding="utf-8"))

    run(cfg, proxy=args.proxy)


if __name__ == "__main__":
    main()
