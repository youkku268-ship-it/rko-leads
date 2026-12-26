#!/usr/bin/env python3
"""Сбор компаний → data/leads.json (формат CRM: Название, Город, Ниша, Телефон, Сайт, VK, Карта, Демо)

Источники:
  - OpenStreetMap (Overpass) — без ключей, без лимитов
  - 2ГИС — если задан TWO_GIS_KEY (бесплатный демо-ключ на dev.2gis.ru)

Дедупликация по телефону, затем по «название+город».
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
LEADS_FILE = ROOT / "data" / "leads.json"
REPORT_FILE = ROOT / "data" / "report.json"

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
    "чебоксары": (56.1462, 47.2489),
    "ижевск": (56.8527, 53.2115),
    "оренбург": (51.7727, 55.0988),
    "киров": (58.6035, 49.6679),
    "курган": (55.4408, 65.3411),
}

# все теги, по которым собираем (один запрос на город)
OSM_TAGS = [
    ("amenity", "cafe"), ("amenity", "restaurant"), ("amenity", "fast_food"),
    ("amenity", "bar"), ("amenity", "car_wash"), ("amenity", "dentist"),
    ("amenity", "veterinary"), ("amenity", "pharmacy"),
    ("shop", "bakery"), ("shop", "confectionery"), ("shop", "pastry"),
    ("shop", "florist"), ("shop", "hairdresser"), ("shop", "beauty"),
    ("shop", "massage"), ("shop", "car_repair"), ("shop", "tyres"),
    ("shop", "car_parts"), ("shop", "furniture"), ("shop", "kitchen"),
    ("shop", "doityourself"), ("shop", "hardware"), ("shop", "cleaning"),
    ("shop", "copyshop"), ("shop", "wholesale"), ("shop", "trade"),
    ("shop", "mobile_phone"), ("shop", "clothes"), ("shop", "shoes"),
    ("shop", "pet"), ("shop", "electronics"), ("shop", "sports"),
    ("leisure", "fitness_centre"),
    ("craft", "builder"), ("craft", "interior_work"), ("craft", "carpenter"),
    ("craft", "printer"), ("craft", "plumber"), ("craft", "electrician"),
    ("craft", "joiner"), ("craft", "roofer"),
    ("office", "construction_company"), ("office", "logistics"),
    ("office", "lawyer"), ("office", "accountant"),
    ("office", "advertising_agency"), ("office", "company"), ("office", "it"),
]

OVERPASS = "https://overpass-api.de/api/interpreter"
UA = "rko-leads-parser/1.0"


# ---------------------------- нормализация ----------------------------

def norm_phone(raw: str) -> str:
    """+7XXXXXXXXXX или пусто."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits[0] in ("7", "8"):
        return "+7" + digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "+7" + digits
    return ""


def norm_site(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip().replace("\\/", "/")
    if not s:
        return ""
    if not s.startswith(("http://", "https://")):
        s = "https://" + s.lstrip("/")
    s = s.split('"')[0].split("<")[0].strip()
    low = s.lower()
    for bad in ("avito.ru", "vk.com", "t.me", "instagram.com", "wa.me",
                "openstreetmap.org", "2gis.ru", "yandex.ru"):
        if bad in low:
            return ""
    return s.rstrip("/")[:150]


def norm_vk(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if not s:
        return ""
    m = re.search(r"vk\.com/([A-Za-z0-9._]+)", s, re.I)
    if m:
        return "https://vk.com/" + m.group(1)
    if re.fullmatch(r"[A-Za-z0-9._]+", s):
        return "https://vk.com/" + s
    return ""


def clean_name(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r'\s+', " ", s)
    s = s.strip('«»"\' ')
    return s[:120]


def lead_key(lead: dict) -> str:
    phone = re.sub(r"\D", "", lead.get("Телефон", ""))
    if phone:
        return "ph:" + phone
    name = re.sub(r"\s+", " ", lead.get("Название", "")).lower()
    return "nm:" + name + "|" + lead.get("Город", "").lower()


def make_lead(name, city, niche, phone, site, vk, map_url, source="osm"):
    return {
        "Название": name,
        "Город": city,
        "Ниша": niche or "Без ниши",
        "Телефон": phone,
        "Сайт": site,
        "VK": vk,
        "Карта": map_url,
        "Демо": False,
        "Источник": source,
    }


# ---------------------------- OpenStreetMap ----------------------------

def build_query(bbox: str) -> str:
    parts = []
    for k, v in OSM_TAGS:
        parts.append(f'node["{k}"="{v}"]({bbox});')
        parts.append(f'way["{k}"="{v}"]({bbox});')
    return f"[out:json][timeout:120];({''.join(parts)});out center tags;"


def osm_lead(el: dict, city: str):
    tags = el.get("tags") or {}
    name = clean_name(tags.get("name") or tags.get("operator") or "")
    if not name:
        return None

    phone = norm_phone(
        tags.get("phone") or tags.get("contact:phone") or tags.get("phone:mobile") or ""
    )
    site = norm_site(
        tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
    )
    vk = norm_vk(tags.get("contact:vk") or tags.get("vk") or "")

    street = tags.get("addr:street") or ""
    house = tags.get("addr:housenumber") or ""
    addr = f"{street}, {house}".strip(", ").strip()

    niche = (
        tags.get("cuisine") or tags.get("shop") or tags.get("craft")
        or tags.get("office") or tags.get("amenity") or tags.get("leisure")
        or ""
    )
    niche = NICHE_RU.get(str(niche).replace("_", " "), str(niche))

    el_type = el.get("type", "node")
    el_id = el.get("id")
    map_url = f"https://www.openstreetmap.org/{el_type}/{el_id}" if el_id else ""

    lead = make_lead(name, city, niche, phone, site, vk, map_url, "osm")
    if addr and not lead["Название"].endswith(addr):
        lead["_адрес"] = addr  # служебное, в итоговый файл не пойдёт
    return lead


NICHE_RU = {
    "cafe": "Кофейня", "restaurant": "Ресторан", "fast food": "Фастфуд",
    "bar": "Бар", "car wash": "Автомойка", "dentist": "Стоматология",
    "veterinary": "Ветклиника", "pharmacy": "Аптека", "bakery": "Пекарня",
    "confectionery": "Кондитерская", "pastry": "Кондитерская",
    "florist": "Цветы", "hairdresser": "Парикмахерская", "beauty": "Салон красоты",
    "massage": "Массаж", "car repair": "Автосервис", "tyres": "Шиномонтаж",
    "car parts": "Автозапчасти", "furniture": "Мебель", "kitchen": "Кухни",
    "doityourself": "Стройматериалы", "hardware": "Хозтовары",
    "cleaning": "Клининг", "copyshop": "Копицентр", "wholesale": "Опт",
    "trade": "Опт", "mobile phone": "Связь", "clothes": "Одежда",
    "shoes": "Обувь", "pet": "Зоотовары", "electronics": "Электроника",
    "sports": "Спорттовары", "fitness centre": "Фитнес",
    "builder": "Строительство", "interior work": "Ремонт",
    "carpenter": "Столярка", "printer": "Типография", "plumber": "Сантехника",
    "electrician": "Электрика", "joiner": "Столярка", "roofer": "Кровля",
    "construction company": "Строительство", "logistics": "Логистика",
    "lawyer": "Юристы", "accountant": "Бухгалтерия",
    "advertising agency": "Реклама", "company": "Компания", "it": "IT",
}


def fetch_osm_city(city: str, session, radius: float) -> list:
    coords = CITY_COORDS.get(city.strip().lower())
    if not coords:
        print(f"    [~] нет координат: {city}")
        return []

    lat, lon = coords
    bbox = f"{lat - radius},{lon - radius},{lat + radius},{lon + radius}"

    try:
        r = session.post(OVERPASS, data={"data": build_query(bbox)},
                         timeout=180, headers={"User-Agent": UA})
    except requests.RequestException as e:
        print(f"    [~] osm сеть: {e}")
        return []

    if r.status_code != 200:
        print(f"    [!] osm HTTP {r.status_code}")
        return []

    out = []
    for el in (r.json() or {}).get("elements") or []:
        lead = osm_lead(el, city)
        if lead:
            out.append(lead)
    return out


# ---------------------------- 2ГИС ----------------------------

def gis_lead(it: dict, city: str, query: str):
    name = clean_name(it.get("name") or "")
    if not name:
        return None

    phone = ""
    site = ""
    vk = ""
    for group in it.get("contact_groups") or []:
        for c in group.get("contacts") or []:
            t = (c.get("type") or "").lower()
            val = c.get("text") or c.get("value") or ""
            if t == "phone" and not phone:
                phone = norm_phone(val)
            elif t in ("website", "url") and not site:
                site = norm_site(val)
            elif t == "vk" and not vk:
                vk = norm_vk(val)

    rubrics = it.get("rubrics") or []
    niche = rubrics[0].get("name") if rubrics and isinstance(rubrics[0], dict) else query

    map_url = f"https://2gis.ru/firm/{it.get('id')}" if it.get("id") else ""
    return make_lead(name, city, niche, phone, site, vk, map_url, "2gis")


def fetch_2gis(query: str, city: str, key: str, session, limit: int) -> list:
    params = {
        "q": f"{query} {city}",
        "key": key,
        "fields": "items.contact_groups,items.rubrics",
        "page_size": limit,
        "locale": "ru_RU",
    }
    try:
        r = session.get("https://catalog.api.2gis.ru/3.0/items",
                        params=params, timeout=30, headers={"User-Agent": UA})
    except requests.RequestException as e:
        print(f"    [~] 2гис сеть: {e}")
        return []
    if r.status_code != 200:
        print(f"    [!] 2гис HTTP {r.status_code}: {r.text[:150]}")
        return []

    items = ((r.json() or {}).get("result") or {}).get("items") or []
    return [x for x in (gis_lead(it, city, query) for it in items) if x]


# ---------------------------- сборка ----------------------------

def load_existing() -> list:
    if LEADS_FILE.exists():
        try:
            data = json.loads(LEADS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def save_leads(new_leads: list):
    old = load_existing()
    by_key = {}
    for lead in old:
        by_key[lead_key(lead)] = lead

    added = 0
    for lead in new_leads:
        k = lead_key(lead)
        if k not in by_key:
            added += 1
        else:
            # обогащаем: дописываем пустые поля
            prev = by_key[k]
            for f in ("Телефон", "Сайт", "VK", "Карта"):
                if not prev.get(f) and lead.get(f):
                    prev[f] = lead[f]
            lead = prev
        by_key[k] = lead

    result = list(by_key.values())
    result.sort(key=lambda x: (x.get("Город", ""), x.get("Ниша", ""), x.get("Название", "")))

    # чистим служебные поля
    clean = [{k: v for k, v in lead.items() if not k.startswith("_")} for lead in result]

    LEADS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LEADS_FILE.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean, added


def run(cfg: dict):
    cities = cfg.get("cities") or []
    queries = cfg.get("queries") or []
    delay = cfg.get("delay") or [2, 5]
    radius = float(cfg.get("osm_radius", 0.35))
    only_no_site = bool(cfg.get("only_no_site", True))
    osm_max = int(cfg.get("osm_max_requests", 6))
    gis_key = os.getenv("TWO_GIS_KEY", "").strip()
    gis_limit = int(cfg.get("maps_limit", 30))

    session = requests.Session()

    collected = []
    stats = Counter()

    # --- OSM: один запрос на город ---
    for city in cities[:osm_max]:
        print(f"[O] {city}")
        t0 = time.time()
        items = fetch_osm_city(city, session, radius)
        if only_no_site:
            before = len(items)
            items = [x for x in items if not x.get("Сайт")]
            stats["skipped_site"] += before - len(items)
        print(f"    +{len(items)} за {time.time() - t0:.0f}s")
        collected.extend(items)
        stats["osm"] += len(items)
        time.sleep(random.uniform(float(delay[0]), float(delay[1])))

    # --- 2ГИС: если есть ключ ---
    if gis_key:
        for city in cities:
            for query in queries:
                print(f"[2] {city} · {query}")
                items = fetch_2gis(query, city, gis_key, session, gis_limit)
                if only_no_site:
                    before = len(items)
                    items = [x for x in items if not x.get("Сайт")]
                    stats["skipped_site"] += before - len(items)
                print(f"    +{len(items)}")
                collected.extend(items)
                stats["2gis"] += len(items)
                time.sleep(random.uniform(float(delay[0]) * 0.5, float(delay[1]) * 0.5))
    else:
        print("[i] TWO_GIS_KEY не задан — 2ГИС пропущен")

    if not collected:
        print("[!] ничего не собрано")
        return

    result, added = save_leads(collected)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "osm": stats["osm"],
        "2gis": stats["2gis"],
        "skipped_site": stats["skipped_site"],
        "added": added,
        "total": len(result),
        "with_phone": sum(1 for x in result if x.get("Телефон")),
        "by_city": dict(Counter(x.get("Город", "?") for x in result)),
        "by_source": dict(Counter(x.get("Источник", "?") for x in result)),
    }
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n===== ИТОГ =====")
    print(f"OSM: {stats['osm']}, 2ГИС: {stats['2gis']}, "
          f"отсеяно по сайту: {stats['skipped_site']}")
    print(f"новых: {added}, всего в leads.json: {len(result)}, "
          f"с телефоном: {report['with_phone']}")


def main():
    import argparse

    ap = argparse.ArgumentParser(description="Сбор компаний → leads.json")
    ap.add_argument("--config", default="queries.json")
    args = ap.parse_args()

    path = ROOT / args.config
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    run(cfg)


if __name__ == "__main__":
    main()
