#!/usr/bin/env python3
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import random
import re
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

SCRIPT_DIR          = os.path.dirname(os.path.abspath(__file__))
EPG_OUTPUT_DIR      = os.path.join(SCRIPT_DIR, "EPG")
PLEX_DATA_DIR       = os.path.join(SCRIPT_DIR, "plex")
CHANNELS_CACHE_FILE = os.path.join(PLEX_DATA_DIR, "channels_music.json")
SENDERLISTE_FILE    = os.path.join(EPG_OUTPUT_DIR, "Sender_Plex_json.txt")

# Je Profil eine eigene Whitelist -> automatisch abgeleitete translation_<whitelist>.json
EPG_PROFILES = [
    {
        "name":       "Music",
        "whitelist":  os.path.join(PLEX_DATA_DIR, "whitelist_musik.json"),
        "output":     "plex_music.xml.gz",
        "senderlist": os.path.join(EPG_OUTPUT_DIR, "Sender_Plex_Music.txt"),
    },
    {
        "name":       "VR",
        "whitelist":  os.path.join(PLEX_DATA_DIR, "whitelist_vr.json"),
        "output":     "plex_vr.xml.gz",
        "senderlist": os.path.join(EPG_OUTPUT_DIR, "Sender_Plex_VR.txt"),
    },
]

CACHE_MAX_AGE_HOURS = 23.5
CHANGELOG_DAYS      = 5
MAX_WORKERS         = 12
EPG_DAYS            = 4
REQUEST_TIMEOUT     = 45
LOCAL_TZ            = ZoneInfo("Europe/Berlin")
TARGET_GENRE        = "music"

GEO_IPS = {
    "de": "217.0.117.58",
    "uk": "185.199.220.58",
    "ca": "192.206.151.131",
    "us": "185.236.200.172",
}

BASE_HEADERS = {
    "Accept":             "application/json, text/plain, */*",
    "Accept-Language":    "de-DE,de;q=0.9,en;q=0.8",
    "Connection":         "keep-alive",
    "Origin":             "https://app.plex.tv",
    "Referer":            "https://app.plex.tv/",
    "Sec-Fetch-Dest":     "empty",
    "Sec-Fetch-Mode":     "cors",
    "Sec-Fetch-Site":     "same-site",
    "User-Agent":         "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
    "sec-ch-ua":          '"Not A(Brand";v="8", "Chromium";v="132", "Google Chrome";v="132"',
    "sec-ch-ua-mobile":   "?0",
    "sec-ch-ua-platform": '"Windows"',
}

BASE_PARAMS = {
    "X-Plex-Product":                  "Plex Web",
    "X-Plex-Version":                  "4.145.1",
    "X-Plex-Platform":                 "Chrome",
    "X-Plex-Platform-Version":         "132.0",
    "X-Plex-Features":                 "external-media,indirect-media,hub-style-list",
    "X-Plex-Model":                    "standalone",
    "X-Plex-Device":                   "Windows",
    "X-Plex-Device-Screen-Resolution": "1920x1080",
    "X-Plex-Provider-Version":         "7.2",
    "X-Plex-Text-Format":              "plain",
    "X-Plex-Language":                 "de",
}

_thread_local = threading.local()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

class _BerlinFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=LOCAL_TZ)
        return dt.strftime(datefmt) if datefmt else dt.isoformat()

_fmt = _BerlinFormatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_out = logging.StreamHandler(sys.stdout)
_out.setLevel(logging.INFO)
_out.addFilter(lambda r: r.levelno < logging.WARNING)
_out.setFormatter(_fmt)

_err = logging.StreamHandler(sys.stderr)
_err.setLevel(logging.WARNING)
_err.setFormatter(_fmt)

logger = logging.getLogger("plex-gen")
logger.setLevel(logging.INFO)
logger.addHandler(_out)
logger.addHandler(_err)

# ---------------------------------------------------------------------------
# Hilfsfunktionen & HTTP-Session
# ---------------------------------------------------------------------------

def _make_session(retries: int = 3, backoff: float = 1.5) -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(
        max_retries=Retry(total=retries, backoff_factor=backoff, status_forcelist=[429, 500, 502, 503, 504], raise_on_status=False),
        pool_connections=MAX_WORKERS,
        pool_maxsize=MAX_WORKERS,
    )
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s

def _get_thread_session() -> requests.Session:
    if not hasattr(_thread_local, "session"):
        _thread_local.session = _make_session()
    return _thread_local.session

def _sanitize(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text) if text is not None else "")

def cleanup_output_dir():
    os.makedirs(EPG_OUTPUT_DIR, exist_ok=True)
    for name in os.listdir(EPG_OUTPUT_DIR):
        if name.startswith(("plex_", "epg-")) and name.endswith((".xml", ".xml.gz")):
            fp = os.path.join(EPG_OUTPUT_DIR, name)
            if os.path.isfile(fp) or os.path.islink(fp):
                try:
                    os.unlink(fp)
                except Exception as exc:
                    logger.warning("Konnte %s nicht löschen: %s", fp, exc)

def write_epg_file(filename: str, content: str):
    os.makedirs(EPG_OUTPUT_DIR, exist_ok=True)
    filepath = os.path.join(EPG_OUTPUT_DIR, filename if filename.endswith(".xml.gz") else f"{filename}.gz")
    with gzip.open(filepath, "wt", encoding="utf-8", compresslevel=9) as fh:
        fh.write(content)
    logger.info("Gespeichert: %s (%d Bytes komprimiert)", filepath, os.path.getsize(filepath))

def _translation_path_for_whitelist(wl_path: str, explicit_path: str | None = None) -> str:
    """Leitet den Translation-Dateipfad direkt aus der Whitelist ab (whitelist_xyz.json -> translation_xyz.json)."""
    if explicit_path:
        return explicit_path
    wl_dir = os.path.dirname(os.path.abspath(wl_path))
    wl_base = os.path.basename(wl_path)
    if wl_base.startswith("whitelist_"):
        return os.path.join(wl_dir, "translation_" + wl_base[len("whitelist_"):])
    stem, ext = os.path.splitext(wl_base)
    return os.path.join(wl_dir, f"translation_{stem}{ext or '.json'}")

# ---------------------------------------------------------------------------
# JSON-Helfer (Whitelists & Translations)
# ---------------------------------------------------------------------------

_JSON_TOKEN_RE = re.compile(r'("(?:\\.|[^"\\])*")|(?://[^\r\n]*|#[^\r\n]*)')

def _parse_lenient_json(raw_text: str):
    no_comments = _JSON_TOKEN_RE.sub(lambda m: m.group(1) or "", raw_text)
    no_trailing = re.sub(r",(\s*[\]}])", r"\1", no_comments)
    return json.loads(no_trailing)

def _write_oneline_json(filepath: str, header_fields: dict, list_key: str, entries: list[dict]):
    lines = ["{"]
    for k, v in header_fields.items():
        lines.append(f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},")
    lines.append(f'  "{list_key}": [')
    for idx, entry in enumerate(entries):
        comma = "," if idx < len(entries) - 1 else ""
        lines.append(f"    {json.dumps(entry, ensure_ascii=False, separators=(', ', ': '))}{comma}")
    lines.extend(["  ]", "}", ""])
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

def _aggregate_channels(channels_by_region: dict) -> dict[str, dict]:
    region_order = list(GEO_IPS.keys())
    agg: dict[str, dict] = {}
    for region, reg_channels in channels_by_region.items():
        reg_up = region.upper()
        for gk, ch in reg_channels.items():
            grid_key = str(ch.get("gridKey") or gk)
            if not grid_key:
                continue
            if grid_key not in agg:
                agg[grid_key] = {"gridKey": grid_key, "name": ch.get("name", grid_key), "regions": [reg_up]}
            elif reg_up not in agg[grid_key]["regions"]:
                agg[grid_key]["regions"].append(reg_up)
    for info in agg.values():
        info["regions"].sort(key=lambda r: region_order.index(r.lower()) if r.lower() in region_order else 99)
    return agg

def create_whitelist_from_cache(wl_path: str, channels_by_region: dict | None = None, overwrite: bool = False, profile_name: str = "") -> bool:
    if os.path.exists(wl_path) and not overwrite:
        return False
    source = channels_by_region or load_channels_cache()
    if not source:
        return False
    entries = sorted(_aggregate_channels(source).values(), key=lambda x: x["name"].lower())
    label = f" ({profile_name})" if profile_name else ""
    _write_oneline_json(
        wl_path,
        {"enabled": True, "exact_match": True, "info": f"Whitelist{label}: Sender mit # oder // auskommentieren."},
        "channels",
        entries,
    )
    logger.info("Whitelist erstellt (%s) – %d Sender.", os.path.basename(wl_path), len(entries))
    return True

def load_whitelist(filepath: str) -> tuple[bool, set[str], list[str], bool]:
    if not os.path.exists(filepath):
        return False, set(), [], True
    try:
        with open(filepath, encoding="utf-8") as fh:
            data = _parse_lenient_json(fh.read())
    except Exception as exc:
        logger.error("Fehler in Whitelist %s: %s", filepath, exc)
        sys.exit(1)

    if isinstance(data, list):
        entries = [str(x).strip() for x in data if str(x).strip()]
        return True, set(entries), entries, False

    if isinstance(data, dict):
        enabled = bool(data.get("enabled", True))
        exact = bool(data.get("exact_match", True))
        keys = {str(k).strip() for k in data.get("gridKeys", []) if str(k).strip()}
        names = [str(n).strip() for n in data.get("names", []) if str(n).strip()]
        for entry in data.get("channels", []):
            if isinstance(entry, dict):
                gk, nm = str(entry.get("gridKey", "")).strip(), str(entry.get("name", "")).strip()
                if gk:
                    keys.add(gk)
                elif nm:
                    names.append(nm)
            elif isinstance(entry, str) and entry.strip():
                keys.add(entry.strip())
                names.append(entry.strip())
        logger.info("Whitelist %s: aktiv=%s, %d Keys, %d Namen", os.path.basename(filepath), enabled, len(keys), len(names))
        return enabled, keys, names, exact

    logger.error("Ungültiges Format in Whitelist %s", filepath)
    sys.exit(1)

def _is_channel_whitelisted(ch: dict, grid_key: str, allowed_keys: set[str], allowed_names: list[str], exact_match: bool) -> bool:
    if grid_key in allowed_keys:
        return True
    ch_name = str(ch.get("name", "")).strip().lower()
    if not ch_name:
        return False
    return any((ch_name == n.lower() if exact_match else n.lower() in ch_name) for n in allowed_names)

def _write_translation_file(trans_path: str, items: list[tuple[str, str]], profile_name: str = ""):
    label = f" ({profile_name})" if profile_name else ""
    lines = [
        "{",
        f'  // EPG-ID Translation{label}: "gridKey": "Ziel-ID" (Name ist vorbelegt und kann beliebig angepasst werden; leer = Original-gridKey)',
    ]
    for idx, (gk, target_val) in enumerate(items):
        comma = "," if idx < len(items) - 1 else ""
        lines.append(f'  {json.dumps(gk)}: {json.dumps(target_val, ensure_ascii=False)}{comma}')
    lines.extend(["}", ""])

    os.makedirs(os.path.dirname(os.path.abspath(trans_path)), exist_ok=True)
    with open(trans_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

def sync_translation_file(trans_path: str, entries: list[tuple[dict, str, str, str]], overwrite: bool = False, profile_name: str = "") -> bool:
    """
    Erstellt die Translation-Datei neu oder synchronisiert sie mit der Whitelist:
    - Neue Whitelist-Sender werden mit ihrem Sendernamen ergänzt.
    - Bestehende Einträge (inkl. angepasster Ziel-IDs oder leerer "") bleiben erhalten.
    - Aus der Whitelist entfernte/auskommentierte Sender werden automatisch entfernt.
    """
    if not trans_path:
        return False

    seen: dict[str, str] = {}
    for ch, _, _, _ in entries:
        gk = str(ch.get("gridKey") or ch.get("id")).strip()
        if gk and gk not in seen:
            seen[gk] = str(ch.get("name", gk)).strip()

    sorted_items = sorted(seen.items(), key=lambda x: x[1].casefold())

    if overwrite or not os.path.exists(trans_path):
        _write_translation_file(trans_path, sorted_items, profile_name=profile_name)
        logger.info("[%s] Translation-Datei erstellt (%s) – %d Sender.", profile_name, os.path.basename(trans_path), len(sorted_items))
        return True

    try:
        with open(trans_path, encoding="utf-8") as fh:
            existing_raw = _parse_lenient_json(fh.read())
    except Exception as exc:
        logger.error("Fehler beim Lesen der Translation-Datei %s: %s", trans_path, exc)
        sys.exit(1)

    if not isinstance(existing_raw, dict):
        logger.error("Ungültiges Format in Translation-Datei %s – erwartet JSON-Objekt.", trans_path)
        sys.exit(1)

    existing_map = {str(k).strip(): v for k, v in existing_raw.items() if isinstance(v, str) and str(k).strip()}
    active_keys = set(seen.keys())

    kept_items = [(gk, val) for gk, val in existing_map.items() if gk in active_keys]
    added_items = [(gk, name) for gk, name in sorted_items if gk not in existing_map]
    removed_count = len(existing_map) - len(kept_items)

    if not added_items and removed_count == 0:
        return False

    merged_items = kept_items + added_items
    _write_translation_file(trans_path, merged_items, profile_name=profile_name)
    logger.info(
        "[%s] Translation-Datei synchronisiert (%s): +%d neu, -%d entfernt (gesamt %d).",
        profile_name, os.path.basename(trans_path), len(added_items), removed_count, len(merged_items),
    )
    return True

def load_translation_map(filepath: str | None) -> dict[str, str]:
    if not filepath or not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, encoding="utf-8") as fh:
            data = _parse_lenient_json(fh.read())
    except Exception as exc:
        logger.error("Fehler in Translation-Datei %s: %s", filepath, exc)
        sys.exit(1)

    if not isinstance(data, dict):
        logger.error("Ungültiges Format in Translation-Datei %s – erwartet JSON-Objekt.", filepath)
        sys.exit(1)

    trans_map = {
        str(k).strip(): v.strip()
        for k, v in data.items()
        if isinstance(v, str) and str(k).strip() and v.strip()
    }
    logger.info("Translation %s: %d Zuordnungen aktiv.", os.path.basename(filepath), len(trans_map))
    return trans_map

def _resolve_translated_id(ch: dict, trans_map: dict[str, str]) -> str:
    orig_id = str(ch.get("gridKey") or ch.get("id")).strip()
    return trans_map.get(orig_id, orig_id)

# ---------------------------------------------------------------------------
# Cache & Senderlisten
# ---------------------------------------------------------------------------

def _cache_is_fresh() -> bool:
    return os.path.exists(CHANNELS_CACHE_FILE) and (time.time() - os.path.getmtime(CHANNELS_CACHE_FILE)) < CACHE_MAX_AGE_HOURS * 3600

def load_channels_cache() -> dict | None:
    if not os.path.exists(CHANNELS_CACHE_FILE):
        return None
    try:
        with open(CHANNELS_CACHE_FILE, encoding="utf-8") as fh:
            channels = json.load(fh).get("channels", {})
        age = (time.time() - os.path.getmtime(CHANNELS_CACHE_FILE)) / 3600
        logger.info("%s geladen: %d Kanäle (Alter: %.1f Std.)", os.path.basename(CHANNELS_CACHE_FILE), sum(len(v) for v in channels.values()), age)
        return channels
    except Exception as exc:
        logger.warning("Cache-Lesefehler: %s", exc)
        return None

def save_channels_cache(channels_by_region: dict):
    minimal = {
        reg: {gk: {k: ch.get(k, "") for k in ("id", "gridKey", "name", "logo")} for gk, ch in chs.items()}
        for reg, chs in channels_by_region.items()
    }
    os.makedirs(os.path.dirname(os.path.abspath(CHANNELS_CACHE_FILE)), exist_ok=True)
    with open(CHANNELS_CACHE_FILE, "w", encoding="utf-8") as fh:
        json.dump({"generated": datetime.now(LOCAL_TZ).isoformat(), "genre": TARGET_GENRE, "channels": minimal}, fh, indent=2, ensure_ascii=False)

def _parse_existing_update_blocks(filepath: str, cutoff_dt: datetime) -> list[tuple[datetime, str, list[str]]]:
    if not os.path.exists(filepath):
        return []
    blocks, cur_dt, cur_hdr, cur_items = [], None, None, []
    hdr_re = re.compile(r"^=== Update (\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2})(?:\s+[A-Za-z_/+-0-9]+)? ===$")
    with open(filepath, encoding="utf-8") as fh:
        for line in (l.rstrip("\r\n") for l in fh):
            if line == "=== Gesamtliste ===":
                break
            m = hdr_re.match(line)
            if m:
                if cur_dt and cur_hdr and cur_items and cur_dt >= cutoff_dt:
                    blocks.append((cur_dt, cur_hdr, cur_items))
                try:
                    cur_dt = datetime.strptime(m.group(1), "%d.%m.%Y %H:%M:%S").replace(tzinfo=LOCAL_TZ)
                    cur_hdr, cur_items = line, []
                except ValueError:
                    cur_dt = cur_hdr = None
            elif cur_hdr and line.strip().startswith(("+ ", "- ")):
                cur_items.append(line.strip())
    if cur_dt and cur_hdr and cur_items and cur_dt >= cutoff_dt:
        blocks.append((cur_dt, cur_hdr, cur_items))
    return blocks

def write_senderliste(old_channels: dict, new_channels: dict):
    now_dt = datetime.now(LOCAL_TZ)
    now_str = now_dt.strftime("%d.%m.%Y %H:%M:%S %Z")
    blocks = _parse_existing_update_blocks(SENDERLISTE_FILE, now_dt - timedelta(days=CHANGELOG_DAYS))
    new_agg = _aggregate_channels(new_channels)
    region_order = list(GEO_IPS.keys())

    added, removed = [], []
    if old_channels:
        for reg in sorted(set(old_channels) | set(new_channels), key=lambda r: region_order.index(r) if r in region_order else 99):
            old_r, new_r = old_channels.get(reg, {}), new_channels.get(reg, {})
            added.extend(f"{new_r[k].get('name', k)} ({reg.upper()})" for k in set(new_r) - set(old_r))
            removed.extend(f"{old_r[k].get('name', k)} ({reg.upper()})" for k in set(old_r) - set(new_r))

    if added or removed:
        entries = [f"+ {x}" for x in sorted(added, key=str.lower)] + [f"- {x}" for x in sorted(removed, key=str.lower)]
        blocks.insert(0, (now_dt, f"=== Update {now_str} ===", entries))
    blocks.sort(key=lambda b: b[0], reverse=True)

    counts = " ".join(f"({len(new_channels.get(r, {}))} {r.upper()})" for r in region_order)
    lines = [
        "=" * 68,
        f"PLEX LIVE TV SENDERLISTE (GENRE: {TARGET_GENRE.upper()}) – Aktualisiert: {now_str}",
        f"Gesamt: {len(new_agg)} Sender {counts}",
        "=" * 68,
        "",
    ]
    if not old_channels and not blocks:
        lines.extend(["(Erster Abruf – noch keine Vergleichsdaten vorhanden)", ""])
    elif not blocks:
        lines.extend(["=== Änderungen ===", f"(Keine Änderungen in den letzten {CHANGELOG_DAYS} Tagen)", ""])
    else:
        for _, hdr, items in blocks:
            lines.extend([hdr, *items, ""])

    lines.append("=== Gesamtliste ===")
    lines.extend(sorted((f"{v['name']} ({', '.join(v['regions'])})" for v in new_agg.values()), key=str.lower))

    os.makedirs(os.path.dirname(os.path.abspath(SENDERLISTE_FILE)), exist_ok=True)
    with open(SENDERLISTE_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

def write_profile_senderliste(profile: dict, entries: list[tuple[dict, str, str, str]], channels_by_region: dict, wl_enabled: bool, trans_map: dict[str, str]):
    path = profile.get("senderlist")
    if not path:
        return
    agg = _aggregate_channels(channels_by_region)
    rows = []
    for ch, _, _, _ in entries:
        orig_id = str(ch.get("gridKey") or ch.get("id"))
        final_id = _resolve_translated_id(ch, trans_map)
        name = str(ch.get("name") or orig_id).strip()
        regs = ", ".join(agg[orig_id]["regions"]) if orig_id in agg else ""
        rows.append((name, f"{orig_id} -> {final_id}" if final_id != orig_id else orig_id, f" [{regs}]" if regs else ""))
    rows.sort(key=lambda r: r[0].casefold())

    wl_label = os.path.basename(profile["whitelist"]) + ("" if wl_enabled else " (deaktiviert)")
    lines = [
        "=" * 68,
        f"PLEX SENDERLISTE [{profile['name'].upper()}] (Whitelist: {wl_label})",
        f"Gesamt: {len(rows)} Sender | Erstellt am: {datetime.now(LOCAL_TZ).strftime('%d.%m.%Y %H:%M:%S %Z')}",
        "=" * 68,
        "",
        *(f"{n} ({ids}){reg}" for n, ids, reg in rows),
    ]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

# ---------------------------------------------------------------------------
# Plex API (Token, Kanäle, EPG)
# ---------------------------------------------------------------------------

def get_anonymous_token(region: str = "us") -> tuple[str | None, str | None]:
    client_id = uuid.uuid4().hex
    headers = {**BASE_HEADERS, "X-Forwarded-For": GEO_IPS.get(region, GEO_IPS["ca"])}
    params = {**BASE_PARAMS, "X-Plex-Client-Identifier": client_id}
    session = _make_session()
    try:
        for attempt in range(4):
            try:
                resp = session.post("https://clients.plex.tv/api/v2/users/anonymous", headers=headers, params=params, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 429:
                    time.sleep((2 ** attempt) * 5 + random.uniform(0, 3))
                    continue
                if resp.status_code not in (200, 201):
                    time.sleep(2)
                    continue
                token = None
                try:
                    token = resp.json().get("authToken")
                except ValueError:
                    try:
                        token = ET.fromstring(resp.text).attrib.get("authToken")
                    except ET.ParseError:
                        pass
                if token:
                    logger.info("Token erfolgreich für Region=%s", region)
                    return token, client_id
            except Exception as exc:
                logger.warning("Token-Versuch %d (%s): %s", attempt + 1, region, exc)
                time.sleep(2)
    finally:
        session.close()
    logger.error("Kein Token für Region=%s", region)
    return None, None

def fetch_channels_from_api(token: str, client_id: str, region: str) -> dict[str, dict]:
    ip = GEO_IPS.get(region, GEO_IPS["ca"])
    session = _get_thread_session()
    try:
        resp = session.get(
            f"https://epg.provider.plex.tv/lineups/plex/channels?genre={TARGET_GENRE}",
            headers={**BASE_HEADERS, "X-Forwarded-For": ip},
            params={**BASE_PARAMS, "X-Plex-Token": token, "X-Plex-Client-Identifier": client_id},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.warning("Kanal-API HTTP %d (%s)", resp.status_code, region)
            return {}
        channels = {}
        for ch in resp.json().get("MediaContainer", {}).get("Channel", []):
            if any(m.get("drm") for m in ch.get("Media", [])):
                continue
            gk = ch.get("gridKey", "")
            if gk and gk not in channels:
                channels[gk] = {"id": ch.get("id", ""), "gridKey": gk, "name": ch.get("title", ""), "logo": ch.get("thumb", "")}
        logger.info("[%s] %d Kanäle gefunden.", region.upper(), len(channels))
        return channels
    except Exception as exc:
        logger.warning("Kanalabruf-Fehler (%s): %s", region, exc)
        return {}

def get_channels_for_regions(regions: list[str], tokens: dict[str, tuple[str, str]]) -> dict[str, dict]:
    cache = load_channels_cache() or {}
    if _cache_is_fresh() and cache:
        missing = [r for r in regions if r not in cache]
        if not missing:
            write_senderliste(cache, cache)
            return {r: cache[r] for r in regions}
        result = {r: cache[r] for r in regions if r in cache}
        to_fetch = missing
    else:
        result, to_fetch = {}, regions

    for reg in to_fetch:
        if reg in tokens:
            chs = fetch_channels_from_api(*tokens[reg], reg)
            if chs:
                result[reg] = chs

    if result:
        merged = {**cache, **result}
        write_senderliste(cache, merged)
        if to_fetch:
            save_channels_cache(merged)
    return result

def _build_programmes(
    channel_id: str, vtype: str, title: str, gp_title: str, season, episode,
    art: str, summary: str, rating: str, orig_date: str, genres: list[str],
    directors: list[str], actors: list[tuple[str, str]], times: list[tuple[str, str]],
) -> list[ET.Element]:
    is_movie = vtype.lower() == "movie"
    main_title = _sanitize(title if is_movie else (gp_title or title)) or "Unbekannt"
    sub_title = None if is_movie else _sanitize(title)
    icon_src = None if is_movie else art

    progs = []
    for begins_at, ends_at in times:
        try:
            start = datetime.fromtimestamp(int(begins_at), tz=LOCAL_TZ).strftime("%Y%m%d%H%M%S %z")
            stop = datetime.fromtimestamp(int(ends_at), tz=LOCAL_TZ).strftime("%Y%m%d%H%M%S %z")
        except (ValueError, OSError):
            continue

        prog = ET.Element("programme", channel=channel_id, start=start, stop=stop)
        ET.SubElement(prog, "title", lang="de").text = main_title
        if sub_title:
            ET.SubElement(prog, "sub-title", lang="de").text = sub_title
        if summary:
            ET.SubElement(prog, "desc", lang="de").text = _sanitize(summary)
        if directors or actors:
            cred = ET.SubElement(prog, "credits")
            for d in directors:
                ET.SubElement(cred, "director").text = _sanitize(d)
            for actor, role in actors:
                el = ET.SubElement(cred, "actor", role=_sanitize(role)) if role else ET.SubElement(cred, "actor")
                el.text = _sanitize(actor)
        for g in genres:
            ET.SubElement(prog, "category", lang="de").text = _sanitize(g)
        if icon_src:
            ET.SubElement(prog, "icon", src=icon_src)
        if orig_date:
            ET.SubElement(prog, "date").text = orig_date[:10].replace("-", "")
        if season is not None and episode is not None:
            ET.SubElement(prog, "episode-num", system="onscreen").text = f"S{season}E{episode}"
            try:
                ET.SubElement(prog, "episode-num", system="xmltv_ns").text = f"{max(0, int(season)-1)}.{max(0, int(episode)-1)}."
            except (ValueError, TypeError):
                pass
        elif episode is not None:
            ET.SubElement(prog, "episode-num", system="onscreen").text = f"E{episode}"
        if rating:
            ET.SubElement(ET.SubElement(prog, "rating"), "value").text = _sanitize(rating)
        progs.append(prog)
    return progs

def _parse_json_video(v: dict, cid: str) -> list[ET.Element]:
    times = []
    for m in v.get("Media", []):
        if m.get("beginsAt") and m.get("endsAt"):
            times.append((m["beginsAt"], m["endsAt"]))
        else:
            times.extend((p["beginsAt"], p["endsAt"]) for p in m.get("Part", []) if p.get("beginsAt") and p.get("endsAt"))
    return _build_programmes(
        cid, v.get("type", ""), v.get("title", ""), v.get("grandparentTitle", ""),
        v.get("parentIndex"), v.get("index"), v.get("grandparentArt") or v.get("art") or "",
        v.get("summary", ""), v.get("contentRating", ""), v.get("originallyAvailableAt", ""),
        [g.get("tag", "") for g in v.get("Genre", []) if g.get("tag")],
        [d.get("tag", "") for d in v.get("Director", []) if d.get("tag")],
        [(r.get("tag", ""), r.get("role", "")) for r in v.get("Role", []) if r.get("tag")],
        times,
    )

def _parse_xml_video(v: ET.Element, cid: str) -> list[ET.Element]:
    a = v.attrib
    times = []
    for m in v.findall("Media"):
        if m.attrib.get("beginsAt") and m.attrib.get("endsAt"):
            times.append((m.attrib["beginsAt"], m.attrib["endsAt"]))
        else:
            times.extend((p.attrib["beginsAt"], p.attrib["endsAt"]) for p in m.findall("Part") if p.attrib.get("beginsAt") and p.attrib.get("endsAt"))
    return _build_programmes(
        cid, a.get("type", ""), a.get("title", ""), a.get("grandparentTitle", ""),
        a.get("parentIndex"), a.get("index"), a.get("grandparentArt") or a.get("art") or "",
        a.get("summary", ""), a.get("contentRating", ""), a.get("originallyAvailableAt", ""),
        [g.attrib.get("tag", "") for g in v.findall("Genre") if g.attrib.get("tag")],
        [d.attrib.get("tag", "") for d in v.findall("Director") if d.attrib.get("tag")],
        [(r.attrib.get("tag", ""), r.attrib.get("role", "")) for r in v.findall("Role") if r.attrib.get("tag")],
        times,
    )

def _fetch_epg_for_channel(channel: dict, date_str: str, token: str, client_id: str, ip: str) -> list[ET.Element]:
    gk = channel["gridKey"]
    cid = str(gk or channel.get("id"))
    headers = {
        **BASE_HEADERS,
        "Accept":                   "application/json",
        "X-Forwarded-For":          ip,
        "x-plex-client-identifier": client_id,
        "x-plex-platform-version":  "132.0",
        "x-plex-provider-version":  "7.2",
        "x-plex-token":             token,
        "x-plex-version":           "4.145.1",
    }
    try:
        time.sleep(random.uniform(0.01, 0.03))
        resp = _get_thread_session().get("https://epg.provider.plex.tv/grid", headers=headers, params={"channelGridKey": gk, "date": date_str}, timeout=REQUEST_TIMEOUT)
        raw = resp.text.strip()
        if resp.status_code != 200 or not raw:
            return []
        if "json" in resp.headers.get("Content-Type", "") or raw.startswith("{"):
            mc = resp.json().get("MediaContainer", {})
            return [p for v in (mc.get("Metadata") or mc.get("Video") or []) for p in _parse_json_video(v, cid)]
        return [p for v in ET.fromstring(raw).findall(".//Video") for p in _parse_xml_video(v, cid)]
    except Exception:
        return []

def fetch_programmes_for_channels(entries: list[tuple[dict, str, str, str]], days: int = EPG_DAYS) -> dict[str, list[ET.Element]]:
    if not entries:
        return {}
    today = datetime.now(LOCAL_TZ)
    dates = [(today + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days)]
    tasks = [(ch, d, tok, cid, ip) for ch, tok, cid, ip in entries for d in dates]
    logger.info("[EPG-ABRUF] %d Kanäle × %d Tage = %d Anfragen …", len(entries), days, len(tasks))

    all_progs, done, start_ts = [], 0, time.time()
    step = max(1, len(tasks) // 10)
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for fut in as_completed(pool.submit(_fetch_epg_for_channel, *t) for t in tasks):
            all_progs.extend(fut.result())
            done += 1
            if done % step == 0 or done == len(tasks):
                logger.info("[EPG-ABRUF] %d/%d (%.0f%%) – %d Sendungen (%.1fs)", done, len(tasks), done / len(tasks) * 100, len(all_progs), time.time() - start_ts)

    seen, grouped = set(), {}
    for p in all_progs:
        key = (p.attrib["channel"], p.attrib["start"], p.attrib["stop"])
        if key not in seen:
            seen.add(key)
            grouped.setdefault(key[0], []).append(p)
    return grouped

def build_epg_xml(regions: list[str], entries: list[tuple[dict, str, str, str]], progs_by_ch: dict[str, list[ET.Element]], profile_name: str, trans_map: dict[str, str]) -> str:
    tv = ET.Element("tv", {
        "generator-info-name": f"Fellfresse Plex {'+'.join(r.upper() for r in regions)} ({TARGET_GENRE.upper()}) [{profile_name}] Kombi-EPG",
        "generator-info":      datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M:%S %Z"),
    })
    seen_cids, translated = set(), 0
    for ch, _, _, _ in entries:
        orig_cid = str(ch.get("gridKey") or ch.get("id"))
        final_cid = _resolve_translated_id(ch, trans_map)
        translated += int(final_cid != orig_cid)
        if final_cid in seen_cids:
            continue
        seen_cids.add(final_cid)
        ch_el = ET.SubElement(tv, "channel", id=final_cid)
        ET.SubElement(ch_el, "display-name").text = _sanitize(ch.get("name", orig_cid))
        if ch.get("logo"):
            ET.SubElement(ch_el, "icon", src=ch["logo"])

    seen_progs, out_progs = set(), []
    for ch, _, _, _ in entries:
        orig_cid = str(ch.get("gridKey") or ch.get("id"))
        final_cid = _resolve_translated_id(ch, trans_map)
        for p in progs_by_ch.get(orig_cid, []):
            key = (final_cid, p.attrib["start"], p.attrib["stop"])
            if key not in seen_progs:
                seen_progs.add(key)
                cp = ET.Element("programme", {**p.attrib, "channel": final_cid})
                cp.extend(list(p))
                out_progs.append(cp)

    out_progs.sort(key=lambda p: (p.attrib["channel"], p.attrib["start"]))
    tv.extend(out_progs)
    logger.info("[%s] XMLTV: %d Kanäle (%d übersetzt), %d Sendungen", profile_name, len(seen_cids), translated, len(out_progs))
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n{ET.tostring(tv, encoding="unicode")}\n'

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _collect_unique(regions: list[str], ch_by_reg: dict, tok_by_reg: dict) -> list[tuple[dict, str, str, str]]:
    seen, out = set(), []
    for r in regions:
        if r in ch_by_reg and r in tok_by_reg:
            tok, cid = tok_by_reg[r]
            ip = GEO_IPS.get(r, GEO_IPS["ca"])
            for gk, ch in ch_by_reg[r].items():
                key = str(ch.get("gridKey") or gk)
                if key and key not in seen:
                    seen.add(key)
                    out.append((ch, tok, cid, ip))
    return out

def main():
    p = argparse.ArgumentParser(description="Generiert komprimierte Plex Live-TV-EPG-Dateien")
    p.add_argument("--regions", nargs="+", default=list(GEO_IPS.keys()), choices=list(GEO_IPS.keys()))
    p.add_argument("--days", type=int, default=EPG_DAYS)
    p.add_argument("--init-whitelist", action="store_true")
    p.add_argument("--init-translation", action="store_true")
    args = p.parse_args()
    if args.days < 1:
        p.error("--days muss mindestens 1 sein.")

    if args.init_whitelist or args.init_translation:
        cached = load_channels_cache()
        if not cached:
            logger.error("Cache %s fehlt oder ist leer.", CHANNELS_CACHE_FILE)
            sys.exit(1)
        all_entries = _collect_unique(list(cached.keys()), cached, {r: ("", "") for r in cached})
        for prof in EPG_PROFILES:
            if args.init_whitelist:
                create_whitelist_from_cache(prof["whitelist"], cached, overwrite=True, profile_name=prof["name"])
            if args.init_translation:
                wl_en, keys, names, exact = load_whitelist(prof["whitelist"])
                filt = [e for e in all_entries if _is_channel_whitelisted(e[0], str(e[0].get("gridKey") or e[0].get("id")), keys, names, exact)] if wl_en else all_entries
                tpath = _translation_path_for_whitelist(prof["whitelist"], prof.get("translation"))
                sync_translation_file(tpath, filt, overwrite=True, profile_name=prof["name"])
        sys.exit(0)

    start_run = time.time()
    cleanup_output_dir()
    for prof in EPG_PROFILES:
        create_whitelist_from_cache(prof["whitelist"], overwrite=False, profile_name=prof["name"])

    tokens = {}
    with ThreadPoolExecutor(max_workers=len(args.regions)) as pool:
        futs = {pool.submit(get_anonymous_token, r): r for r in args.regions}
        for f in as_completed(futs):
            tok, cid = f.result()
            if tok and cid:
                tokens[futs[f]] = (tok, cid)

    ch_by_reg = get_channels_for_regions(args.regions, tokens)
    valid_regions = [r for r in args.regions if ch_by_reg.get(r) and tokens.get(r)]
    if not valid_regions:
        logger.error("Keine gültigen Regionen verfügbar – Abbruch.")
        sys.exit(1)

    for prof in EPG_PROFILES:
        create_whitelist_from_cache(prof["whitelist"], ch_by_reg, overwrite=False, profile_name=prof["name"])

    all_entries = _collect_unique(valid_regions, ch_by_reg, tokens)
    by_prof, trans_by_prof, union_map = {}, {}, {}

    for prof in EPG_PROFILES:
        pname = prof["name"]
        wl_en, keys, names, exact = load_whitelist(prof["whitelist"])
        filt = [e for e in all_entries if _is_channel_whitelisted(e[0], str(e[0].get("gridKey") or e[0].get("id")), keys, names, exact)] if wl_en else list(all_entries)
        logger.info("[%s] Whitelist: %d/%d Sender aktiv.", pname, len(filt), len(all_entries))

        tpath = _translation_path_for_whitelist(prof["whitelist"], prof.get("translation"))
        sync_translation_file(tpath, filt, overwrite=False, profile_name=pname)
        trans_map = load_translation_map(tpath)

        by_prof[pname] = filt
        trans_by_prof[pname] = trans_map
        write_profile_senderliste(prof, filt, ch_by_reg, wl_en, trans_map)
        for e in filt:
            union_map.setdefault(str(e[0].get("gridKey") or e[0].get("id")), e)

    progs_by_ch = fetch_programmes_for_channels(list(union_map.values()), days=args.days)

    for prof in EPG_PROFILES:
        pname = prof["name"]
        xml_str = build_epg_xml(valid_regions, by_prof[pname], progs_by_ch, pname, trans_by_prof[pname])
        write_epg_file(prof["output"], xml_str)

    mins, secs = divmod(int(time.time() - start_run), 60)
    logger.info("Fertig in %02d:%02d Min. – EPGs unter %s", mins, secs, os.path.abspath(EPG_OUTPUT_DIR))

if __name__ == "__main__":
    main()
