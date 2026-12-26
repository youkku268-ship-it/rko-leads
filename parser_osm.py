#!/usr/bin/env python3
"""OpenStreetMap (Overpass) → data/companies.json

Без ключей и лимитов. Ищет организации в радиусе города по OSM-тегам.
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

# запрос из queries.json → OSM-теги
TAG_MAP = {
    "кофейня": [("amenity", "cafe")],
    "кафе": [("amenity", "cafe")],
    "пекарня": [("shop", "bakery")],
    "кондитерская": [("shop", "confectionery"), ("shop", "pastry")],
    "пиццерия": [("amenity", "fast_food")],
    "барбершоп": [("shop", "hairdresser")],
    "парикмахерская": [("shop", "hairdresser")],
    "маникюр": [("shop", "beauty")],
    "массаж": [("shop", "massage")],
    "цветочный магазин": [("shop", "florist")],
    "автомойка": [("amenity", "car_wash")],
    "автосервис": [("shop", "car_repair")],
    "шиномонтаж": [("shop", "tyres")],
    "автозапчасти": [("shop", "car_parts")],
    "стоматология": [("amenity", "dentist")],
    "ветклиника": [("amenity", "veterinary")],
    "фитнес-клуб": [("leisure", "fitness_centre")],
    "мебель на заказ": [("shop", "furniture")],
    "кухни на заказ": [("shop", "kitchen")],
    "стройматериалы": [("shop", "doityourself"), ("shop", "hardware")],
    "опт стройматериалов": [("shop", "trade")],
    "ремонт квартир": [("craft", "builder"), ("office", "construction_company")],
    "строительство домов": [("craft", "builder"), ("office", "construction_company")],
    "натяжные потолки": [("craft", "interior_work")],
    "клининг": [("shop", "cleaning")],
    "грузоперевозки": [("office", "logistics")],
    "логистика и склад": [("office", "logistics")],
    "юридические услуги": [("office", "lawyer")],
    "бухгалтерские услуги": [("office", "accountant")],
    "рекламное агентство": [("office", "advertising_agency")],
    "маркетинговое агентство": [("office", "advertising_agency")],
    "типография": [("shop", "copyshop"), ("craft", "printer")],
    "столярная мастерская": [("craft", "carpenter")],
    "оптовая торговля": [("shop", "wholesale")],
}

OVERPASS = "https://overpass-api.de/api/interpreter"
UA = "rko-leads-parser/1.0 (github.com/youkku268-ship-it/rko-leads)"


def make_id(prefix: str, key: str) -> str:
    return prefix + "-" + hashlib.md5(key.encode("utf-8")).hexdigest()[:10]


def norm_phone(raw: str) -> str:
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    return raw.strip() if 10 <= len(digits) <= 15 else ""


def norm_site(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = s.split("/")[0]
    if not s or "avito" in s or s in ("t.me", "vk.com", "wa.me", "instagram.com", "ok.ru"):
        return ""
    return s


def build_query(tags: list, bbox: str) -> str:
    parts = []
    for k, v in tags:
        parts.append(f'node["{k}"="{v}"]({bbox});')
        parts.append(f'way["{k}"="{v}"]({bbox});')
    return f"[out:json][timeout:90];({''.join(parts)});out center tags;"


def item_to_company(el: dict, city: str, query: str):
    tags = el.get("tags") or {}
    name = (tags.get("name") or tags.get("operator") or "").strip()
    if not name:
        return None

    phone = norm_phone(
        tags.get("phone") or tags.get("contact:phone") or tags.get("phone:mobile") or ""
    )
    site = norm_site(
        tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
    )

    street = tags.get("addr:street") or ""
    house = tags.get("addr:housenumber") or ""
    address = (f"{street}, {house}".strip(", ")).strip()
    if not address:
        address = tags.get("address") or ""

    niche = (
        tags.get("cuisine") or tags.get("shop") or tags.get("craft")
        or tags.get("office") or tags.get("amenity") or query
    )

    el_type = el.get("type", "node")
    el_id = el.get("id")
    url = f"https://www.openstreetmap.org/{el_type}/{el_id}" if el_id else ""

    c = {
        "id": make_id("osm", f"{name}|{city}|{phone}|{address}"),
        "name": name[:120],
        "city": city,
        "address": address[:200],
        "phone": phone[:40],
        "niche": str(niche)[:80] or query,
        "source": "osm",
        "site": site[:120],
        "url": url,
        "price": "",
        "posted": "",
        "images": 0,
        "description": "",
    }
    c["score"], c["why"] = score_company(c)
    return c


def fetch_osm(tags: list, city: str, session, radius: float = 0.35) -> list:
    coords = CITY_COORDS.get(city.strip().lower())
    if not coords:
        print(f"    [~] нет координат города {city}")
        return []

    lat, lon = coords
    bbox = f"{lat - radius},{lon - radius},{lat + radius},{lon + radius}"
    query = build_query(tags, bbox)

    try:
        r = session.post(OVERPASS, data={"data": query}, timeout=120,
                         headers={"User-Agent": UA})
    except requests.RequestException as e:
        print(f"    [~] osm сеть: {e}")
        return []

    if r.status_code != 200:
        print(f"    [!] osm HTTP {r.status_code}: {r.text[:200]}")
        return []

    elements = (r.json() or {}).get("elements") or []
    out = []
    for el in elements:
        c = item_to_company(el, city, "")
        if c:
            out.append(c)
    return out


def run(cfg: dict):
    cities = cfg.get("cities") or []
    queries = cfg.get("queries") or []
    delay = cfg.get("delay") or [2, 5]
    only_no_site = bool(cfg.get("only_no_site", False))
    skipped_unknown = 0

    session = requests.Session()

    collected = []
    stats = {"osm": 0, "requests": 0, "skipped_site": 0}

    for city in cities:
        for query in queries:
            tags = TAG_MAP.get(query.strip().lower())
            if not tags:
                skipped_unknown += 1
                continue

            print(f"[O] {city} · {query}")
            items = fetch_osm(tags, city, session)
            if only_no_site:
                before = len(items)
                items = [c for c in items if not c.get("site")]
                stats["skipped_site"] += before - len(items)

            print(f"    +{len(items)}")
            collected.extend(items)
            stats["osm"] += len(items)
            stats["requests"] += 1
            time.sleep(random.uniform(float(delay[0]), float(delay[1])))

    if skipped_unknown:
        print(f"[i] категорий без OSM-тегов: {skipped_unknown} (пропущены)")

    if not collected:
        print("[!] OSM ничего не дал")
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
    report["osm"] = {
        **stats,
        "collected": len(collected),
        "added": added,
        "total_after": len(result),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n===== OSM ИТОГ =====")
    print(f"собрано: {stats['osm']}, отсеяно по сайту: {stats['skipped_site']}, "
          f"новых: {added}, всего: {len(result)}")


def main():
    import argparse

    ap = argparse.ArgumentParser(description="OSM / Overpass парсер")
    ap.add_argument("--config", default="queries.json")
    args = ap.parse_args()

    path = Path(__file__).resolve().parent / args.config
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    run(cfg)


if __name__ == "__main__":
    main()
