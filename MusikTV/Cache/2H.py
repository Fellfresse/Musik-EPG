#!/usr/bin/env python3

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from zoneinfo import ZoneInfo

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUTPUT_FILE = os.path.join(SCRIPT_DIR, "EPG", "kombi_2H.xml.gz")
DEFAULT_LIST_FILE = os.path.join(SCRIPT_DIR, "EPG", "Sender_2H.txt")
BERLIN_TZ = ZoneInfo("Europe/Berlin")
PLUTO_BASE_URL = "https://api.pluto.tv/v2/channels"

PLUTO_REGIONS = [
    {"label": "Pluto TV BR", "ip": "177.47.27.205", "channels": {"66a01e07d2d50d0008100d6a": "mtv-rocks-br", "66a01dcb8561260008b0a41d": "mtv-classic-br"}},
    {"label": "Pluto TV CA", "ip": "192.206.151.131", "channels": {"6541010f770cf1000866be98": "mtv-spankin’new-ca", "654100b4bdf3cf0008aa49c7": "mtv-classic-ca", "65410176770cf1000866bf31": "mtv-biggest-pop-ca"}},
    {"label": "Pluto TV GB", "ip": "185.199.220.58", "channels": {"69c3c6c912e978ee49277dc7": "that-s-60s"}},
    {"label": "Pluto TV US", "ip": "185.236.200.172", "channels": {"5d3609cd6a6c78d7672f2a81": "mtv-flow-latino-us", "5d14fc31252d35decbc4080b": "mtv-yo!-us"}},
]
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"


def fetch_json(url: str, headers: dict, timeout: int = 45):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "deflate":
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            while raw.startswith(b"\x1f\x8b"):
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:200].strip() if e.fp else ""
        print(f"  WARNUNG: HTTP {e.code} beim Abrufen von {url}{f' - {detail}' if detail else ''}", file=sys.stderr)
    except Exception as e:
        print(f"  WARNUNG: Fehler beim Abrufen von {url}: {e}", file=sys.stderr)
    return None


def parse_xmltv_ts(ts_str: str) -> datetime.datetime | None:
    if not (m := re.match(r"^(\d{14})\s*([+-]\d{4})?$", ts_str.strip())):
        return None
    dt = datetime.datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    return dt.replace(tzinfo=datetime.datetime.strptime(m.group(2), "%z").tzinfo if m.group(2) else BERLIN_TZ)


def in_window(start: str, stop: str, c_start: datetime.datetime, c_end: datetime.datetime) -> bool:
    s_dt, e_dt = parse_xmltv_ts(start), parse_xmltv_ts(stop) if stop else None
    return not ((e_dt and e_dt < c_start) or (s_dt and s_dt > c_end))


def iso_to_xmltv(iso_str: str) -> str:
    return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(BERLIN_TZ).strftime("%Y%m%d%H%M%S %z")


def format_xmltv_ns(season, episode) -> str | None:
    s_str = str(int(season) - 1) if isinstance(season, int) or (isinstance(season, str) and season.isdigit() and int(season) > 0) else ""
    e_str = str(int(episode) - 1) if isinstance(episode, int) or (isinstance(episode, str) and episode.isdigit() and int(episode) > 0) else ""
    if isinstance(season, int) and season <= 0:
        s_str = ""
    if isinstance(episode, int) and episode <= 0:
        e_str = ""
    return f"{s_str}.{e_str}." if (s_str or e_str) else None


def add_region_epg(tv: ET.Element, region: dict, blocks: list[tuple[datetime.datetime, datetime.datetime]], c_start: datetime.datetime, c_end: datetime.datetime, existing: set[str], seen: set[tuple[str, str]]) -> tuple[int, int, list[tuple[str, str]]]:
    label, ip, ch_map = region["label"], region["ip"], region["channels"]
    print(f"Erstelle {label} EPG...")
    raw_channels: dict[str, dict] = {}

    for b_start, b_end in blocks:
        params = {
            "start": b_start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "stop": b_end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "appVersion": "5.41.0", "deviceMake": "Chrome", "deviceModel": "Chrome",
            "deviceType": "web", "clientID": "pluto-epg-generator", "serverSideAds": "false",
        }
        channels = fetch_json(f"{PLUTO_BASE_URL}?{urllib.parse.urlencode(params)}", {"X-Forwarded-For": ip})
        time.sleep(0.3)
        if not isinstance(channels, list):
            continue
        for ch in channels:
            if not (cid := ch.get("_id")) or cid not in ch_map:
                continue
            entry = raw_channels.setdefault(cid, {
                "name": ch.get("name"),
                "logo": (ch.get("colorLogoPNG") or {}).get("path") or (ch.get("logo") or {}).get("path"),
                "timelines": {},
            })
            for prog in ch.get("timelines", []):
                if s := prog.get("start"):
                    entry["timelines"].setdefault(s, prog)

    ch_cnt = prog_cnt = 0
    added = []
    for pluto_id, xmltv_id in ch_map.items():
        if not (ch_data := raw_channels.get(pluto_id)):
            print(f"  WARNUNG: Kanal nicht gefunden: {pluto_id} ({xmltv_id})", file=sys.stderr)
            continue

        title = (ch_data.get("name") or xmltv_id).strip()
        if xmltv_id not in existing:
            ch_el = ET.SubElement(tv, "channel", {"id": xmltv_id})
            ET.SubElement(ch_el, "display-name", {"lang": "en"}).text = title
            if ch_data.get("logo"):
                ET.SubElement(ch_el, "icon", {"src": ch_data["logo"]})
            existing.add(xmltv_id)
            added.append((title, xmltv_id))
            ch_cnt += 1

        for prog in sorted(ch_data["timelines"].values(), key=lambda p: p.get("start", "")):
            try:
                s_xml, e_xml = iso_to_xmltv(prog["start"]), iso_to_xmltv(prog["stop"])
            except (ValueError, KeyError):
                continue
            if not in_window(s_xml, e_xml, c_start, c_end) or (xmltv_id, s_xml) in seen:
                continue
            seen.add((xmltv_id, s_xml))

            p_title = prog.get("title") or ""
            ep = prog.get("episode") or {}
            pr_el = ET.SubElement(tv, "programme", {"start": s_xml, "stop": e_xml, "channel": xmltv_id})
            ET.SubElement(pr_el, "title", {"lang": "en"}).text = p_title
            if (ep_name := ep.get("name") or "") and ep_name.strip() != p_title.strip():
                ET.SubElement(pr_el, "sub-title", {"lang": "en"}).text = ep_name
            if desc := ep.get("description"):
                ET.SubElement(pr_el, "desc", {"lang": "en"}).text = desc
            if ns := format_xmltv_ns(ep.get("season"), ep.get("number")):
                ET.SubElement(pr_el, "episode-num", {"system": "xmltv_ns"}).text = ns
            prog_cnt += 1

    return ch_cnt, prog_cnt, added


def write_senderliste(grouped: list[tuple[str, list[tuple[str, str]]]], txt_path: str, created_at: datetime.datetime, sort_mode: str) -> int:
    total = sum(len(chs) for _, chs in grouped)
    os.makedirs(os.path.dirname(os.path.abspath(txt_path)), exist_ok=True)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(f"Anbieter: {len(grouped)} | Gesamt: {total} Sender\nErstellt am: {created_at.strftime('%d.%m.%Y um %H:%M:%S %Z')}\n{'=' * 55}\n\n")
        if sort_mode == "alpha":
            for name, cid in sorted((ch for _, chs in grouped for ch in chs), key=lambda x: x[0].casefold()):
                f.write(f"{name} ({cid})\n")
        else:
            for provider, chs in grouped:
                f.write(f"[{provider}] ({len(chs)} Sender)\n{'-' * 40}\n")
                for name, cid in sorted(chs, key=lambda x: x[0].casefold()):
                    f.write(f"  {name} ({cid})\n")
                f.write("\n")
    return total


def main() -> None:
    p = argparse.ArgumentParser(description="Erstellt ein Pluto-TV-XMLTV-EPG als .xml.gz inklusive Senderliste.")
    p.add_argument("--hours", type=int, default=24)
    p.add_argument("--past-hours", type=int, default=6)
    p.add_argument("--block-hours", type=int, default=12)
    p.add_argument("--out", default=DEFAULT_OUTPUT_FILE)
    p.add_argument("--list-out", default=DEFAULT_LIST_FILE)
    p.add_argument("--list-sort", choices=["provider", "alpha"], default="provider")
    args = p.parse_args()

    t0 = time.monotonic()
    now = datetime.datetime.now(BERLIN_TZ)
    c_start, c_end = now - datetime.timedelta(hours=args.past_hours), now + datetime.timedelta(hours=args.hours)

    cursor = c_start.astimezone(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
    end_utc = c_end.astimezone(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    blocks = []
    while cursor < end_utc:
        b_end = min(cursor + datetime.timedelta(hours=args.block_hours), end_utc)
        blocks.append((cursor, b_end))
        cursor = b_end

    tv = ET.Element("tv", {"generator-info-name": "Fellfresse", "generator-info": "Kombi EPG 2H", "generated": ""})
    existing, seen, grouped, stats = set(), set(), [], []

    for region in PLUTO_REGIONS:
        c_cnt, p_cnt, chs = add_region_epg(tv, region, blocks, c_start, c_end, existing, seen)
        grouped.append((region["label"], chs))
        stats.append((region["label"], c_cnt, p_cnt))

    finished = datetime.datetime.now(BERLIN_TZ)
    tv.set("generated", finished.strftime("%Y-%m-%d %H:%M:%S %Z"))
    tv[:] = tv.findall("channel") + tv.findall("programme")

    gz_out = args.out if args.out.lower().endswith(".gz") else f"{args.out}.gz"
    os.makedirs(os.path.dirname(os.path.abspath(gz_out)), exist_ok=True)
    attrs = " ".join(f'{k}="{v}"' for k, v in tv.attrib.items())
    full_xml = f'<?xml version="1.0" encoding="utf-8"?>\n<tv {attrs}>\n{"".join(ET.tostring(el, encoding="unicode") for el in tv)}</tv>\n'
    with gzip.open(gz_out, "wb", compresslevel=9) as f:
        f.write(full_xml.encode("utf-8"))

    total = write_senderliste(grouped, args.list_out, finished, args.list_sort)

    print(f"\nZusammenfassung (Dauer: {time.monotonic() - t0:.1f}s):\n- EPG bis {c_end.strftime('%d.%m.%Y %H:%M %Z')}")
    for label, c_cnt, p_cnt in stats:
        print(f"- {label}: {c_cnt} Sender, {p_cnt} Sendungen")
    print(f"- Gesamt: {total} Sender\n\nGZIP-XML gespeichert unter: {gz_out}\nSenderliste gespeichert unter: {args.list_out}\n\nFertig!")


if __name__ == "__main__":
    main()
