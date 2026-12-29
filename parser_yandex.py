#!/usr/bin/env python3
"""Яндекс.Карты (Places API) → data/leads.json

Формат записи:
  Название, Город, Ниша, Телефон, Сайт, VK, Telegram, WhatsApp, Instagram,
  Карта, Демо, Источник

Нужен секрет YANDEX_API_KEY (API Поиска по организациям).
Старые записи других источников (OSM и т.д.) при сохранении отбрасываются.
"""

from __future__ import annotations

import argparse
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
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

RE_VK = re.compile(r"(?:https?://)?(?:m\.)?vk\.(?:com|ru)/([A-Za-z0-9_.]{2,50})", re.I)
RE_TG = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,40})", re.I)
RE_WA = re.compile(r"(?:https?://)?(?:wa\.me/|api\.whatsapp\.com/send/?\?phone=)(\d{7,15})", re.I)
RE_IG = re.compile(r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9_.]{2,40})", re.I)

ENRICH_FIELDS = ("Телефон", "Сайт", "VK", "Telegram", "WhatsApp", "Instagram", "Карта")

BAD_SITE_WORDS = ("avito.ru", "vk.com", "t.me", "instagram.com", "wa.me",
                  "openstreetmap.org", "2gis.ru", "yandex.ru", "whatsapp.com",
                  "telegram.me")


# ---------------------------- нормализация ----------------------------

def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def norm_phone(raw: str) -> str:
    """+7XXXXXXXXXX или пусто."""
    d = digits(raw)
    if len(d) == 11 and d[0] in ("7", "8"):
        return "+7" + d[1:]
    if len(d) == 10:
        return "+7" + d
    return ""


def first_phone(raw: str) -> str:
    for part in re.split(r"[;,/]", raw or ""):
        p = norm_phone(part)
        if p:
            return p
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
    if any(bad in low for bad in BAD_SITE_WORDS):
        return ""
    return s.rstrip("/")[:150]


def to_vk(val: str) -> str:
    """Только явная ссылка vk.com/ник или vk.ru/ник."""
    m = RE_VK.search((val or "").strip())
    return "https://vk.com/" + m.group(1) if m else ""


def to_tg(val: str) -> str:
    v = (val or "").strip()
    m = RE_TG.search(v)
    if m:
        return "https://t.me/" + m.group(1)
    if v.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_]{3,40}", v):
        return "https://t.me/" + v[1:]
    return ""


def to_wa(val: str) -> str:
    m = RE_WA.search((val or "").strip())
    return "https://wa.me/" + m.group(1) if m else ""


def to_inst(val: str) -> str:
    v = (val or "").strip()
    m = RE_IG.search(v)
    if m:
        return "https://instagram.com/" + m.group(1)
    if v.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_.]{2,40}", v):
        return "https://instagram.com/" + v[1:]
    return ""


def scan_socials(text: str) -> dict:
    out = {}
    if not text:
        return out
    m = RE_VK.search(text)
    if m:
        out["vk"] = "https://vk.com/" + m.group(1)
    m = RE_TG.search(text)
    if m:
        out["tg"] = "https://t.me/" + m.group(1)
    m = RE_WA.search(text)
    if m:
        out["wa"] = "https://wa.me/" + m.group(1)
    m = RE_IG.search(text)
    if m:
        out["inst"] = "https://instagram.com/" + m.group(1)
    return out


def clean_name(raw: str) -> str:
    s = re.sub(r"\s+", " ", (raw or "")).strip()
    return s.strip('«»"\' ')[:120]


def clean_niche(raw: str) -> str:
    s = re.sub(r"\s+", " ", (raw or "")).strip()
    return s[:60] or "Без ниши"


def lead_key(lead: dict) -> str:
    phone = digits(lead.get("Телефон", ""))
    if phone:
        return "ph:" + phone
    name = re.sub(r"\s+", " ", str(lead.get("Название", ""))).lower()
    return "nm:" + name + "|" + str(lead.get("Город", "")).lower()


def make_lead(name, city, niche, phone, site, vk, tg, wa, inst, map_url):
    return {
        "Название": name,
        "Город": city,
        "Ниша": niche,
        "Телефон": phone,
        "Сайт": site,
        "VK": vk,
        "Telegram": tg,
        "WhatsApp": wa,
        "Instagram": inst,
        "Карта": map_url,
        "Демо": False,
        "Источник": "yandex",
    }


# ---------------------------- Яндекс.Карты ----------------------------

def fetch_yandex(query: str, city: str, key: str, pages: int, limit: int,
                 delay, session) -> list:
    coords = CITY_COORDS.get(city.strip().lower())
    all_features = []

    for page in range(pages):
        params = {
            "apikey": key,
            "text": query,
            "lang": "ru_RU",
            "type": "biz",
            "results": limit,
            "skip": page * limit,
            "format": "json",
        }
        if coords:
            lat, lon = coords
            params["ll"] = f"{lon},{lat}"
            params["spn"] = "0.6,0.6"
        else:
            params["text"] = f"{query} {city}"

        try:
            r = session.get("https://search-maps.yandex.ru/v1/",
                            params=params, timeout=30,
                            headers={"User-Agent": UA})
        except requests.RequestException as e:
            print(f"    [~] сеть: {e}")
            break

        if r.status_code != 200:
            print(f"    [!] яндекс HTTP {r.status_code}: {r.text[:180]}")
            break

        features = (r.json() or {}).get("features") or []
        if not features:
            break
        all_features.extend(features)
        if len(features) < limit:
            break
        time.sleep(random.uniform(float(delay[0]), float(delay[1])))

    return all_features


def feature_to_lead(f: dict, city: str, query: str):
    props = f.get("properties") or {}
    cm = props.get("CompanyMetaData") or {}

    name = clean_name(cm.get("name") or props.get("name") or "")
    if not name:
        return None

    phone = ""
    for p in cm.get("Phones") or []:
        phone = first_phone(p.get("formatted") or p.get("number") or "")
        if phone:
            break

    site = norm_site(cm.get("url") or "")

    vk = tg = wa = inst = ""
    urls = cm.get("urls") or []
    for u in urls:
        if not isinstance(u, dict):
            continue
        val = u.get("value") or u.get("url") or ""
        t = (u.get("type") or "").lower()
        if t in ("vk", "vkontakte") and not vk:
            vk = to_vk(val)
        elif t in ("telegram", "tg") and not tg:
            tg = to_tg(val)
        elif t in ("whatsapp", "wa") and not wa:
            wa = to_wa(val)
        elif t in ("instagram", "inst") and not inst:
            inst = to_inst(val)

    blob = " ".join(
        [cm.get("description") or "", cm.get("url") or ""]
        + [str(u.get("value") or "") for u in urls if isinstance(u, dict)]
    )
    found = scan_socials(blob)
    vk = vk or found.get("vk", "")
    tg = tg or found.get("tg", "")
    wa = wa or found.get("wa", "")
    inst = inst or found.get("inst", "")

    cats = cm.get("Categories") or []
    niche = clean_niche(cats[0].get("name") if cats and isinstance(cats[0], dict) else query)

    addr = cm.get("address") or props.get("description") or ""

    cid = cm.get("id")
    geom = (f.get("geometry") or {}).get("coordinates") or []
    if cid:
        map_url = f"https://yandex.ru/maps/org/{cid}/"
    elif len(geom) == 2:
        map_url = f"https://yandex.ru/maps/?pt={geom[0]},{geom[1]}&z=17&l=map"
    else:
        map_url = ""

    lead = make_lead(name, city, niche, phone, site, vk, tg, wa, inst, map_url)
    if addr:
        lead["_адрес"] = addr
    return lead


# ---------------------------- сохранение ----------------------------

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
    # оставляем только яндекс-записи (старый OSM-мусор уходит)
    old = [x for x in load_existing()
           if isinstance(x, dict) and x.get("Источник") == "yandex"]

    by_key = {}
    for lead in old:
        by_key[lead_key(lead)] = lead

    added = 0
    for lead in new_leads:
        k = lead_key(lead)
        if k in by_key:
            prev = by_key[k]
            for f in ENRICH_FIELDS:
                if not prev.get(f) and lead.get(f):
                    prev[f] = lead[f]
            if lead.get("_адрес") and not prev.get("_адрес"):
                prev["_адрес"] = lead["_адрес"]
            lead = prev
        else:
            added += 1
        by_key[k] = lead

    result = list(by_key.values())
    result.sort(key=lambda x: (str(x.get("Город", "")), str(x.get("Ниша", "")),
                              str(x.get("Название", ""))))
    clean = [{k: v for k, v in l.items() if not k.startswith("_")} for l in result]

    LEADS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LEADS_FILE.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean, added


def has_social(l: dict) -> bool:
    return bool(l.get("VK") or l.get("Telegram") or l.get("WhatsApp") or l.get("Instagram"))


def run(cfg: dict):
    key = os.getenv("YANDEX_API_KEY", "").strip()
    if not key:
        print("[i] YANDEX_API_KEY не задан — Яндекс пропущен")
        return

    cities = cfg.get("cities") or []
    queries = cfg.get("queries") or []
    pages = int(cfg.get("maps_pages", 1))
    limit = int(cfg.get("maps_limit", 50))
    delay = cfg.get("delay") or [1, 3]
    only_no_site = bool(cfg.get("only_no_site", False))

    session = requests.Session()
    collected = []
    stats = Counter()

    for city in cities:
        for query in queries:
            print(f"[Я] {city} · {query} · стр.{pages}")
            features = fetch_yandex(query, city, key, pages, limit, delay, session)
            items = []
            for f in features:
                lead = feature_to_lead(f, city, query)
                if lead:
                    items.append(lead)

            if only_no_site:
                before = len(items)
                items = [x for x in items if not x.get("Сайт")]
                stats["skipped_site"] += before - len(items)

            print(f"    +{len(items)}")
            collected.extend(items)
            stats["yandex"] += len(items)
            stats["requests"] += pages

    if not collected:
        print("[!] Яндекс ничего не дал")
        return

    result, added = save_leads(collected)

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "yandex": stats["yandex"],
        "skipped_site": stats["skipped_site"],
        "added": added,
        "total": len(result),
        "with_phone": sum(1 for x in result if x.get("Телефон")),
        "with_social": sum(1 for x in result if has_social(x)),
        "with_vk": sum(1 for x in result if x.get("VK")),
        "with_tg": sum(1 for x in result if x.get("Telegram")),
        "with_wa": sum(1 for x in result if x.get("WhatsApp")),
        "with_inst": sum(1 for x in result if x.get("Instagram")),
        "by_city": dict(Counter(str(x.get("Город", "?")) for x in result)),
        "by_niche": dict(Counter(str(x.get("Ниша", "?")) for x in result).most_common(25)),
    }
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n===== ИТОГ =====")
    print(f"собрано Яндекс: {stats['yandex']}, отсеяно по сайту: {stats['skipped_site']}")
    print(f"новых: {added}, всего в leads.json: {len(result)}")
    print(f"с телефоном: {report['with_phone']}, с соцсетями: {report['with_social']} "
          f"(vk {report['with_vk']} / tg {report['with_tg']} / "
          f"wa {report['with_wa']} / inst {report['with_inst']})")


def main():
    ap = argparse.ArgumentParser(description="Яндекс.Карты → leads.json")
    ap.add_argument("--config", default="queries.json")
    args = ap.parse_args()

    path = ROOT / args.config
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    run(cfg)


if __name__ == "__main__":
    main()
