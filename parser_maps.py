#!/usr/bin/env python3
"""Яндекс.Карты + 2ГИС → data/companies.json

Ключи через переменные окружения:
    YANDEX_API_KEY  — Places API (поиск организаций)
    TWO_GIS_KEY     — Catalog API 3.0

Пагинация: берёт maps_pages страниц по maps_limit объектов.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from parser_avito import REPORT_FILE, merge_save, score_company

CITY_COORDS = {
    "москва": (55.7558, 37.6173),
    "санкт-петербург": (59.9343, 30.3351),
    "екатеринбург": (56.8389, 60.6057),
    "челябинск": (55.1644, 61.4368),
    "новосибирск": (55.0084, 82.9357),
    "казань": (55.7963, 49.1088),
    "нижний новгород": (56.3269, 44.0065),
    "самара": (53.1959, 50.1002),
    "ростов-на-дону": (47.2357, 39.7015),
    "уфа": (54.7388, 55.9721),
    "красноярск": (56.0153, 92.8932),
    "пермь": (58.0105, 56.2502),
    "воронеж": (51.6720, 39.1843),
    "волгоград": (48.7080, 44.5133),
    "омск": (54.9885, 73.3242),
    "тюмень": (57.1530, 65.5343),
    "сочи": (43.5855, 39.7231),
    "калининград": (54.7104, 20.4522),
    "краснодар": (45.0355, 38.9753),
    "саратов": (51.5336, 45.9983),
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def make_id(prefix: str, key: str) -> str:
    return prefix + "-" + hashlib.md5(key.encode("utf-8")).hexdigest()[:10]


def norm_phone(raw: str) -> str:
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    return raw.strip() if 10 <= len(digits) <= 15 else ""


def norm_site(site: str) -> str:
    if not site:
        return ""
    s = site.strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = s.split("/")[0]
    if not s or "avito" in s or s in ("t.me", "vk.com", "wa.me", "instagram.com"):
        return ""
    return s


def base_company(name, city, address, phone, niche, source, site, url, desc=""):
    c = {
        "id": make_id(source, f"{name}|{city}|{phone}|{address}"),
        "name": (name or "").strip()[:120],
        "city": city,
        "address": (address or "").strip()[:200],
        "phone": (phone or "").strip()[:40],
        "niche": (niche or "Без ниши").strip()[:80],
        "source": source,
        "site": (site or "").strip()[:120],
        "url": (url or "").strip(),
        "price": "",
        "posted": "",
        "images": 0,
        "description": (desc or "")[:300],
    }
    c["score"], c["why"] = score_company(c)
    return c


# ============================ Яндекс.Карты ============================


def fetch_yandex_page(query: str, city: str, key: str, session,
                      limit: int, skip: int) -> list:
    params = {
        "apikey": key,
        "text": query,
        "lang": "ru_RU",
        "type": "biz",
        "results": limit,
        "skip": skip,
        "format": "json",
    }
    coords = CITY_COORDS.get(city.strip().lower())
    if coords:
        params["ll"] = f"{coords[1]},{coords[0]}"
        params["spn"] = "0.6,0.6"
    else:
        params["text"] = f"{query} {city}"

    try:
        r = session.get("https://search-maps.yandex.ru/v1/",
                        params=params, timeout=30,
                        headers={"User-Agent": UA})
    except requests.RequestException as e:
        print(f"    [~] яндекс сеть: {e}")
        return []
    if r.status_code != 200:
        print(f"    [!] яндекс HTTP {r.status_code}: {r.text[:200]}")
        return []

    data = r.json() or {}
    out = []
    for f in data.get("features") or []:
        props = f.get("properties") or {}
        cm = props.get("CompanyMetaData") or {}
        name = cm.get("name") or props.get("name") or ""
        if not name:
            continue

        phone = ""
        for p in cm.get("Phones") or []:
            phone = norm_phone(p.get("formatted") or "")
            if phone:
                break

        cats = cm.get("Categories") or []
        niche = cats[0].get("name") if cats and isinstance(cats[0], dict) else ""

        site = norm_site(cm.get("url") or "")
        addr = cm.get("address") or props.get("description") or ""

        coords_f = (f.get("geometry") or {}).get("coordinates") or []
        url = ""
        if len(coords_f) == 2:
            url = f"https://yandex.ru/maps/?pt={coords_f[0]},{coords_f[1]}&z=17&l=map"

        out.append(base_company(
            name=name, city=city, address=addr, phone=phone,
            niche=niche or query, source="yandex", site=site, url=url,
            desc=cm.get("description") or "",
        ))
    return out


def fetch_yandex(query, city, key, session, limit=50, pages=1) -> list:
    total, seen = [], set()
    for p in range(pages):
        skip = p * limit
        items = fetch_yandex_page(query, city, key, session, limit, skip)
        if not items:
            break
        for c in items:
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            total.append(c)
        if len(items) < limit:
            break
    return total


# ============================ 2ГИС ============================


def fetch_2gis_page(query: str, city: str, key: str, session,
                    limit: int, page: int) -> list:
    params = {
        "q": f"{query} {city}",
        "key": key,
        "fields": "items.point,items.address,items.contact_groups,items.rubrics",
        "page_size": limit,
        "page": page,
        "locale": "ru_RU",
    }
    try:
        r = session.get("https://catalog.api.2gis.ru/3.0/items",
                        params=params, timeout=30,
                        headers={"User-Agent": UA})
    except requests.RequestException as e:
        print(f"    [~] 2гис сеть: {e}")
        return [], 0
    if r.status_code != 200:
        print(f"    [!] 2гис HTTP {r.status_code}: {r.text[:200]}")
        return [], 0

    data = r.json() or {}
    result = data.get("result") or {}
    items = result.get("items") or []
    total_found = int(result.get("total") or 0)

    out = []
    for it in items:
        name = it.get("name") or ""
        if not name:
            continue

        address = it.get("address_name") or ""
        rubrics = it.get("rubrics") or []
        niche = rubrics[0].get("name") if rubrics and isinstance(rubrics[0], dict) else ""

        phone = ""
        site = ""
        for group in it.get("contact_groups") or []:
            for c in group.get("contacts") or []:
                t = (c.get("type") or "").lower()
                val = c.get("value") or c.get("text") or ""
                if t == "phone" and not phone:
                    phone = norm_phone(c.get("text") or val)
                elif t in ("website", "url") and not site:
                    site = norm_site(val)

        url = f"https://2gis.ru/firm/{it.get('id')}" if it.get("id") else ""

        out.append(base_company(
            name=name, city=city, address=address, phone=phone,
            niche=niche or query, source="2gis", site=site, url=url,
        ))
    return out, total_found


def fetch_2gis(query, city, key, session, limit=30, pages=1) -> list:
    total, seen = [], set()
    for p in range(1, pages + 1):
        items, found = fetch_2gis_page(query, city, key, session, limit, p)
        if not items:
            break
        for c in items:
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            total.append(c)
        if found and len(items) * p >= found:
            break
    return total


# ============================ Основной цикл ============================


def run(cfg: dict):
    yandex_key = os.getenv("YANDEX_API_KEY", "").strip()
    gis_key = os.getenv("TWO_GIS_KEY", "").strip()

    if not yandex_key and not gis_key:
        print("[i] нет ключей YANDEX_API_KEY / TWO_GIS_KEY — карты пропускаем")
        return

    cities = cfg.get("cities") or []
    queries = cfg.get("queries") or []
    delay = cfg.get("delay") or [2, 5]
    limit = int(cfg.get("maps_limit", 50))
    pages = int(cfg.get("maps_pages", 1))
    only_no_site = bool(cfg.get("only_no_site", False))

    session = requests.Session()
    session.headers["User-Agent"] = UA

    collected = []
    stats = {"yandex": 0, "2gis": 0, "requests": 0, "skipped_site": 0}

    for city in cities:
        for query in queries:
            if yandex_key:
                print(f"[Я] {city} · {query} · стр.{pages}")
                items = fetch_yandex(query, city, yandex_key, session, limit, pages)
                if only_no_site:
                    before = len(items)
                    items = [c for c in items if not c.get("site")]
                    stats["skipped_site"] += before - len(items)
                print(f"    +{len(items)}")
                collected.extend(items)
                stats["yandex"] += len(items)
                stats["requests"] += pages
                time.sleep(random.uniform(float(delay[0]) * 0.5, float(delay[1]) * 0.5))

            if gis_key:
                print(f"[2] {city} · {query} · стр.{pages}")
                items = fetch_2gis(query, city, gis_key, session, limit, pages)
                if only_no_site:
                    before = len(items)
                    items = [c for c in items if not c.get("site")]
                    stats["skipped_site"] += before - len(items)
                print(f"    +{len(items)}")
                collected.extend(items)
                stats["2gis"] += len(items)
                stats["requests"] += pages
                time.sleep(random.uniform(float(delay[0]) * 0.5, float(delay[1]) * 0.5))

    if not collected:
        print("[!] карты ничего не дали (или все отфильтрованы по сайту)")
        return

    result, added = merge_save(collected)

    report = {}
    if REPORT_FILE.exists():
        try:
            report = json.loads(REPORT_FILE.read_text(encoding="utf-8"))
        except Exception:
            report = {}

    report["requests"] = int(report.get("requests", 0)) + stats["requests"]
    report["collected"] = int(report.get("collected", 0)) + len(collected)
    report["added"] = int(report.get("added", 0)) + added
    report["total"] = len(result)
    report["hot"] = sum(1 for x in result if int(x.get("score") or 0) >= 80)
    report["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    report["maps"] = {
        **stats,
        "collected": len(collected),
        "added": added,
        "total_after": len(result),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n===== КАРТЫ ИТОГ =====")
    print(f"яндекс: {stats['yandex']}, 2гис: {stats['2gis']}, "
          f"отсеяно по сайту: {stats['skipped_site']}, новых: {added}, всего: {len(result)}")


def main():
    import argparse

    ap = argparse.ArgumentParser(description="Яндекс.Карты + 2ГИС")
    ap.add_argument("--config", default="queries.json")
    args = ap.parse_args()

    path = Path(__file__).resolve().parent / args.config
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    run(cfg)


if __name__ == "__main__":
    main()
