#!/usr/bin/env python3
import argparse
import gzip
import json
import os
import re
from datetime import datetime, timedelta
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def esc_attr(val: str) -> str:
    return escape(val, {'"': "&quot;"})


def parse_hhmm(time_str: str) -> tuple[int, int]:
    if not (m := re.fullmatch(r"([01]?\d|2[0-4]):([0-5]\d)", time_str.strip())):
        raise ValueError(f"Ungueltige Zeitangabe '{time_str}'. Erwartet wird HH:MM.")
    return int(m.group(1)), int(m.group(2))


def parse_time(date_obj, time_str: str, tz: ZoneInfo) -> datetime:
    h, m = parse_hhmm(time_str)
    base = datetime(date_obj.year, date_obj.month, date_obj.day, tzinfo=tz)
    return base + timedelta(hours=h, minutes=m)


def build_daily_slots(ch: dict) -> list[dict]:
    title, desc = ch.get("title", ch["name"]), ch.get("desc", "")
    if ch.get("schedule"):
        slots = [
            {
                "minutes": h * 60 + m,
                "title": item.get("title", title),
                "desc": item.get("desc", desc),
            }
            for item in ch["schedule"]
            for h, m in [parse_hhmm(item["start"])]
        ]
    else:
        if ch.get("starts"):
            starts = ch["starts"]
        elif ch.get("start"):
            h, m = parse_hhmm(ch["start"])
            base = h * 60 + m
            starts = [f"{((base + i * 360) // 60) % 24:02d}:{(base + i * 360) % 60:02d}" for i in range(4)]
        else:
            starts = ["00:00", "06:00", "12:00", "18:00"]
        slots = [{"minutes": h * 60 + m, "title": title, "desc": desc} for t in starts for h, m in [parse_hhmm(t)]]

    return sorted(slots, key=lambda x: x["minutes"])


def load_json(path: str):
    with open(path, encoding="utf-8") as f:
        cleaned = "\n".join(line for line in f if not line.lstrip().startswith("#"))
    return json.loads(cleaned)


def get_provider(path: str, data, fmt: str) -> str:
    if isinstance(data, dict) and data.get("provider"):
        return str(data["provider"]).strip()
    stem = os.path.splitext(os.path.basename(path))[0]
    if "stingray" in stem.lower() or fmt == "stingray":
        return "Stingray"
    return "Dummy Radio" if "radio" in stem.lower() else stem


def write_text(path: str, content: str, compress: bool = False) -> None:
    if parent := os.path.dirname(path):
        os.makedirs(parent, exist_ok=True)
    if compress:
        with gzip.open(path, "wb", compresslevel=9) as f:
            f.write(content.encode("utf-8"))
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def generate_combined_xml(input_paths: list[str], output_path: str, list_path: str, days: int, default_tz: str) -> None:
    now = datetime.now(ZoneInfo(default_tz))
    groups = {"radio": [], "stingray": []}
    seen_ids = set()

    for path in input_paths:
        if not os.path.exists(path):
            print(f"Warnung: Datei '{path}' nicht gefunden und wird uebersprungen.")
            continue

        data = load_json(path)
        if isinstance(data, dict) and "channels" in data:
            fmt, raw_channels, file_tz = "radio", data["channels"], data.get("tz", default_tz)
        elif isinstance(data, list):
            fmt, raw_channels, file_tz = "stingray", data, default_tz
        else:
            raise ValueError(f"Unbekanntes JSON-Format in '{path}'.")

        entries = [
            (fmt, ch, ch.get("tz", file_tz))
            for ch in raw_channels
            if ch["id"] not in seen_ids and not seen_ids.add(ch["id"])
        ]
        if entries:
            groups[fmt].append((get_provider(path, data, fmt), entries))

    all_groups = groups["radio"] + groups["stingray"]
    channel_entries = [entry for _, entries in all_groups for entry in entries]

    xml = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE tv SYSTEM "xmltv.dtd">',
        f'<tv generator-info-name="Fellfresse Visual Radio-EPG" generator-info="{now:%d.%m.%Y %H:%M:%S %Z}">',
    ]

    for _, ch, _ in channel_entries:
        ch_id = esc_attr(ch["id"])
        xml.append(f'  <channel id="{ch_id}">\n    <display-name lang="de">{escape(ch["name"])}</display-name>')
        if ch.get("logo"):
            xml.append(f'    <icon src="{esc_attr(ch["logo"])}" />')
        xml.append("  </channel>")

    total_shows = 0
    for fmt, ch, tz_name in channel_entries:
        ch_id = esc_attr(ch["id"])
        tz = ZoneInfo(tz_name)
        base_date = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)

        if fmt == "radio":
            schedules = {
                WEEKDAYS[d.lower()]: item["s"]
                for item in ch.get("schedules", [])
                for d in item["d"]
            }
            for offset in range(days):
                cur_date = (base_date + timedelta(days=offset)).date()
                for show in schedules.get(cur_date.weekday(), []):
                    times, title = show.split(" ", 1)
                    s_str, e_str = times.split("-")
                    start, stop = parse_time(cur_date, s_str, tz), parse_time(cur_date, e_str, tz)
                    xml.append(
                        f'  <programme channel="{ch_id}" start="{start:%Y%m%d%H%M%S %z}" stop="{stop:%Y%m%d%H%M%S %z}">\n'
                        f'    <title lang="de">{escape(title)}</title>\n'
                        f'    <category lang="de">Music</category>\n  </programme>'
                    )
                    total_shows += 1
        else:
            slots = build_daily_slots(ch)
            for offset in range(days):
                day_start = base_date + timedelta(days=offset)
                for i, slot in enumerate(slots):
                    start = day_start + timedelta(minutes=slot["minutes"])
                    stop = (
                        day_start + timedelta(minutes=slots[i + 1]["minutes"])
                        if i + 1 < len(slots)
                        else day_start + timedelta(days=1, minutes=slots[0]["minutes"])
                    )
                    desc_tag = f'\n    <desc lang="de">{escape(slot["desc"])}</desc>' if slot["desc"] else ""
                    xml.append(
                        f'  <programme channel="{ch_id}" start="{start:%Y%m%d%H%M%S %z}" stop="{stop:%Y%m%d%H%M%S %z}">\n'
                        f'    <title lang="de">{escape(slot["title"])}</title>{desc_tag}\n'
                        f'    <category lang="de">Music</category>\n  </programme>'
                    )
                    total_shows += 1

    xml.append("</tv>\n")
    write_text(output_path, "\n".join(xml), compress=output_path.lower().endswith(".gz"))

    if list_path:
        lines = [
            f"Anbieter: {len(all_groups)} | Gesamt: {len(channel_entries)} Sender",
            f"Erstellt am: {now:%d.%m.%Y um %H:%M:%S %Z}",
            "=" * 55,
        ]
        for provider, entries in all_groups:
            lines.extend(["", f"[{provider}] ({len(entries)} Sender)"] + [f"{c['name']} ({c['id']})" for _, c, _ in entries])
        write_text(list_path, "\n".join(lines) + "\n")

    print(f"Erfolgreich erstellt: {output_path} & {list_path} ({len(channel_entries)} Sender, {total_shows} Sendungen, {days} Tage)")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Generiert eine kombinierte XMLTV-Datei und Senderliste.txt.")
    p.add_argument("-i", "--input", nargs="+", default=["Visual Radio/dummy/dummy_radio.json", "Visual Radio/dummy/dummy_stingray.json"])
    p.add_argument("-o", "--output", default="Visual Radio/epg-visual_radio.xml.gz")
    p.add_argument("-l", "--list-output", default="Visual Radio/Senderliste.txt")
    p.add_argument("-d", "--days", type=int, default=7)
    p.add_argument("-tz", "--timezone", default="Europe/Berlin")
    args = p.parse_args()
    generate_combined_xml(args.input, args.output, args.list_output, args.days, args.timezone)
