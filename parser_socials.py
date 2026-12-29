#!/usr/bin/env python3
"""Поиск VK / Telegram по названию компании через DuckDuckGo (HTML).

Без API-ключей. Каждый найденный кандидат проверяется по заголовку страницы,
слабые совпадения отбрасываются. Результаты кешируются, чтобы не искать дважды.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
LEADS_FILE = ROOT / "data" / "leads.json"
CACHE_FILE = ROOT / "data" / "socials_cache.json"
REPORT_FILE = ROOT / "data" / "report.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
DDG = "https://html.duckduckgo.com/html/"

STOP = {
    "ооо", "ип", "ао", "пао", "зао", "салон", "студия", "магазин", "центр",
    "компания", "фирма", "группа", "сеть", "и", "на", "в", "для", "по",
    "красоты", "услуги", "услуг", "сервис",
}

BAD_SLUGS = {
    "search", "doc", "feed", "im", "video", "away", "photo", "wall", "audio",
    "music", "clips", "stories", "friends", "groups", "photos", "market",
    "joinchat", "share", "proxy", "addstickers", "confirm", "s",
}


def norm(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^a-zа-я0-9]+", " ", s)
    return s.strip()


def tokens(s: str) -> set:
    return {w for w in norm(s).split() if len(w) >= 3 and w not in STOP}


def similarity(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta)


def ddg_urls(session: requests.Session, query: str) -> list:
    try:
        r = session.post(DDG, data={"q": query}, timeout=30,
                         headers={"User-Agent": UA})
    except requests.RequestException:
        return []
    if r.status_code != 200:
        return []

    urls = []
    for m in re.finditer(r'href="([^"]+)"', r.text):
        href = m.group(1)
        if "uddg=" not in href:
            continue
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            u = qs.get("uddg", [""])[0]
            if u:
                urls.append(u)
        except Exception:
            pass
    return urls


def page_title(session: requests.Session, url: str) -> str:
    try:
        r = session.get(url, timeout=20, headers={"User-Agent": UA})
        if r.status_code != 200:
            return ""
        m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
        if not m:
            return ""
        return re.sub(r"\s+", " ", m.group(1)).strip()
    except requests.RequestException:
        return ""


def find_vk(session, name: str, city: str) -> str:
    q = f'site:vk.com "{name}"'
    if city:
        q += f" {city}"
    for u in ddg_urls(session, q):
        m = re.search(r"https?://(?:m\.)?vk\.(?:com|ru)/([A-Za-z0-9_.]+)", u)
        if not m:
            continue
        slug = m.group(1)
        if slug in BAD_SLUGS:
            continue
        link = "https://vk.com/" + slug
        title = page_title(session, link)
        if similarity(name, title) >= 0.5 or similarity(name, slug.replace("_", " ")) >= 0.6:
            return link
    return ""


def find_tg(session, name: str, city: str) -> str:
    q = f'site:t.me "{name}"'
    if city:
        q += f" {city}"
    for u in ddg_urls(session, q):
        m = re.search(r"https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)", u)
        if not m:
            continue
        slug = m.group(1)
        if slug in BAD_SLUGS:
            continue
        link = "https://t.me/" + slug
        title = page_title(session, link)
        if similarity(name, title) >= 0.5 or similarity(name, slug.replace("_", " ")) >= 0.6:
            return link
    return ""


def lead_key(lead: dict) -> str:
    phone = re.sub(r"\D", "", lead.get("Телефон", ""))
    if phone:
        return "ph:" + phone
    return "nm:" + norm(lead.get("Название", "")) + "|" + norm(lead.get("Город", ""))


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def run(cfg: dict):
    leads = load_json(LEADS_FILE, [])
    if not isinstance(leads, list) or not leads:
        print("[!] leads.json пуст — сначала запусти parser_yandex.py")
        return

    cache = load_json(CACHE_FILE, {})
    max_lookups = int(cfg.get("socials_max_lookups", 150))
    delay = cfg.get("socials_delay", [1.5, 3.0])
    ttl_days = int(cfg.get("socials_ttl_days", 30))
    ttl = timedelta(days=ttl_days)
    now = datetime.now(timezone.utc)

    session = requests.Session()
    session.headers["User-Agent"] = UA

    looked = 0
    found_vk = found_tg = 0

    for lead in leads:
        if not isinstance(lead, dict):
            continue
        if lead.get("VK") and lead.get("Telegram"):
            continue

        key = lead_key(lead)
        rec = cache.get(key)

        fresh = False
        if rec and rec.get("ts"):
            try:
                ts = datetime.fromisoformat(rec["ts"])
                fresh = (now - ts) < ttl
            except Exception:
                fresh = False

        if fresh:
            if not lead.get("VK") and rec.get("vk"):
                lead["VK"] = rec["vk"]
                found_vk += 1
            if not lead.get("Telegram") and rec.get("tg"):
                lead["Telegram"] = rec["tg"]
                found_tg += 1
            continue

        if looked >= max_lookups:
            break

        name = lead.get("Название", "")
        city = lead.get("Город", "")
        if not name:
            continue

        vk = lead.get("VK") or ""
        tg = lead.get("Telegram") or ""

        if not vk:
            vk = find_vk(session, name, city)
            time.sleep(random.uniform(float(delay[0]), float(delay[1])))
        if not tg:
            tg = find_tg(session, name, city)
            time.sleep(random.uniform(float(delay[0]), float(delay[1])))

        looked += 1
        cache[key] = {
            "ts": now.isoformat(timespec="seconds"),
            "vk": vk or "",
            "tg": tg or "",
        }

        if vk and not lead.get("VK"):
            lead["VK"] = vk
            found_vk += 1
        if tg and not lead.get("Telegram"):
            lead["Telegram"] = tg
            found_tg += 1

        if looked % 25 == 0:
            print(f"    обработано {looked}, найдено VK {found_vk}, TG {found_tg}")

    LEADS_FILE.write_text(json.dumps(leads, ensure_ascii=False, indent=2), encoding="utf-8")
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")

    report = load_json(REPORT_FILE, {})
    report["socials"] = {
        "looked": looked,
        "found_vk": found_vk,
        "found_tg": found_tg,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    report["with_vk"] = sum(1 for x in leads if isinstance(x, dict) and x.get("VK"))
    report["with_tg"] = sum(1 for x in leads if isinstance(x, dict) and x.get("Telegram"))
    report["with_social"] = sum(
        1 for x in leads
        if isinstance(x, dict) and (x.get("VK") or x.get("Telegram") or x.get("WhatsApp") or x.get("Instagram"))
    )
    report["total"] = len(leads)
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n===== СОЦСЕТИ ИТОГ =====")
    print(f"проверено: {looked}, найдено VK: {found_vk}, найдено Telegram: {found_tg}")
    print(f"в базе: {report['total']}, с соцсетями: {report['with_social']} "
          f"(VK {report['with_vk']} / TG {report['with_tg']})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="queries.json")
    args = ap.parse_args()

    path = ROOT / args.config
    cfg = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    run(cfg)


if __name__ == "__main__":
    main()
