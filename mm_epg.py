import gzip
import json
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

tz = ZoneInfo("Europe/Berlin")
log = lambda msg: print(msg, flush=True)
log_error = lambda msg: print(f"FEHLER: {msg}", file=sys.stderr, flush=True)

epg_config = {
    "label": "Free DE EPG",
    "url": "https://www.free-epg.de/api/epg/de.xml",
    "id_translation": {
        "MagentaMusik1.de": "Magenta Musik 1",
        "MagentaMusik2.de": "Magenta Musik 2",
    },
}

dummy_json_file = "./Magenta Musik/dummy/dummy_mm.json"
output_file = "./Magenta Musik/epg-magenta_musik.xml.gz"
txt_output_file = "./Magenta Musik/Sender_MM.txt"
target_ids = set(epg_config["id_translation"])

try:
    for path in (dummy_json_file, output_file, txt_output_file):
        os.makedirs(os.path.dirname(path), exist_ok=True)
except OSError as e:
    sys.exit(log_error(f"Verzeichnisse konnten nicht erstellt werden: {e}") or 1)

now_dt = datetime.now(tz)
channel_elements, programme_elements, provider_summary = [], [], []
total_channels = active_providers = 0

def parse_hm(t_str):
    return map(int, t_str.split(":"))

def add_programme(start_dt, stop_dt, cid, title, desc, base=None, limit=None):
    if stop_dt <= start_dt or (base and stop_dt <= base) or (limit and start_dt >= limit):
        return
    p = ET.Element("programme", start=start_dt.strftime("%Y%m%d%H%M%S %z"), stop=stop_dt.strftime("%Y%m%d%H%M%S %z"), channel=cid)
    ET.SubElement(p, "title", lang="de").text = title
    if desc:
        ET.SubElement(p, "desc", lang="de").text = desc
    programme_elements.append(p)

# 1. Online-EPG laden
try:
    req = urllib.request.Request(epg_config["url"], headers={"User-Agent": "Mozilla/5.0"})
    log(f"Lade {epg_config['label']}...")
    with urllib.request.urlopen(req, timeout=30) as resp:
        root = ET.fromstring(resp.read())

    p_list = []
    for ch in root.findall("channel"):
        cid = ch.get("id")
        if cid in target_ids:
            new_id = epg_config["id_translation"][cid]
            ch.set("id", new_id)
            if (dn := ch.find("display-name")) is not None:
                dn.text = new_id
            channel_elements.append(ch)
            p_list.append((new_id, new_id))

    for prog in root.findall("programme"):
        if (cid := prog.get("channel")) in target_ids:
            prog.set("channel", epg_config["id_translation"][cid])
            programme_elements.append(prog)

    if p_list:
        log(f"  -> {len(p_list)} Sender gefunden")
        total_channels += len(p_list)
        active_providers += 1
        provider_summary.append((epg_config["label"], p_list))

except urllib.error.HTTPError as e:
    log_error(f"HTTP-Fehler {e.code} beim Download von {epg_config['label']}: {e.reason}")
except urllib.error.URLError as e:
    log_error(f"Netzwerkfehler beim Download von {epg_config['label']}: {e.reason}")
except ET.ParseError as e:
    log_error(f"Ungültiges XML von {epg_config['label']}: {e}")
except Exception as e:
    log_error(f"Unerwarteter Fehler bei {epg_config['label']}: {e}")

# 2. Dummy-Kanäle verarbeiten
if os.path.exists(dummy_json_file):
    try:
        with open(dummy_json_file, "r", encoding="utf-8") as f:
            dummy_channels = json.load(f).get("channels")
        if not isinstance(dummy_channels, list):
            raise ValueError("Schlüssel 'channels' fehlt oder ist keine Liste.")

        if dummy_channels:
            log("Erstelle Dummy...")

        base_date = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        end_limit = base_date + timedelta(days=7)
        dummy_list = []

        for idx, ch in enumerate(dummy_channels):
            try:
                cid, cname = ch.get("id"), ch.get("name")
                if not cid or not cname:
                    raise ValueError(f"Eintrag #{idx + 1} hat keine gültige 'id' oder keinen 'name'.")

                ch_elem = ET.Element("channel", id=cid)
                ET.SubElement(ch_elem, "display-name").text = cname
                if ch.get("logo"):
                    ET.SubElement(ch_elem, "icon", src=ch["logo"])

                def_title, def_desc = ch.get("title", cname), ch.get("desc", "")

                # Fall 1: Einzelnes Zeitfenster (start + stop)
                if ch.get("start") and ch.get("stop"):
                    sh, sm = parse_hm(ch["start"])
                    eh, em = parse_hm(ch["stop"])
                    for day in range(-1, 7):
                        d = base_date + timedelta(days=day)
                        s_dt, e_dt = d.replace(hour=sh, minute=sm), d.replace(hour=eh, minute=em)
                        if e_dt <= s_dt:
                            e_dt += timedelta(days=1)
                        add_programme(s_dt, e_dt, cid, def_title, def_desc, base_date, end_limit)

                # Fall 2: Detaillierter Tagesplan (schedule)
                elif ch.get("schedule"):
                    slots = sorted(ch["schedule"], key=lambda s: tuple(parse_hm(s["start"])))
                    for day in range(-1, 7):
                        d = base_date + timedelta(days=day)
                        for i, slot in enumerate(slots):
                            sh, sm = parse_hm(slot["start"])
                            s_dt = d.replace(hour=sh, minute=sm)
                            eh, em = parse_hm(slot["stop"] if slot.get("stop") else slots[(i + 1) % len(slots)]["start"])
                            e_dt = d.replace(hour=eh, minute=em)
                            if e_dt <= s_dt or (not slot.get("stop") and i + 1 == len(slots)):
                                e_dt += timedelta(days=1)
                            add_programme(s_dt, e_dt, cid, slot.get("title", def_title), slot.get("desc", def_desc), base_date, end_limit)

                # Fall 3: Mehrere Startzeiten (starts) oder 6h-Raster
                else:
                    if ch.get("starts"):
                        starts = ch["starts"]
                    else:
                        h, m = parse_hm(ch.get("start", "00:00"))
                        starts = [f"{(h + i * 6) % 24:02d}:{m:02d}" for i in range(4)]

                    timeline = sorted(
                        (base_date + timedelta(days=day)).replace(hour=sh, minute=sm)
                        for day in range(-1, 8)
                        for sh, sm in map(parse_hm, starts)
                    )
                    for s_dt, e_dt in zip(timeline, timeline[1:]):
                        add_programme(s_dt, e_dt, cid, def_title, def_desc, base_date, end_limit)

                channel_elements.append(ch_elem)
                dummy_list.append((cname, cid))

            except Exception as ch_err:
                log_error(f"Dummy-Kanal '{ch.get('name', ch.get('id', 'Unbekannt'))}' übersprungen: {ch_err}")

        if dummy_list:
            log(f"  -> {len(dummy_list)} Sender erstellt")
            total_channels += len(dummy_list)
            active_providers += 1
            provider_summary.append(("Dummy", dummy_list))

    except json.JSONDecodeError as e:
        log_error(f"Ungültiges JSON in {dummy_json_file} (Zeile {e.lineno}, Spalte {e.colno}): {e.msg}")
    except Exception as e:
        log_error(f"Fehler beim Laden von {dummy_json_file}: {e}")

if not total_channels:
    sys.exit(log_error("Keine Sender verarbeitet (weder Online-EPG noch Dummy-Daten verfügbar). Ausgabedatei wird nicht überschrieben.") or 1)

# 3. XML & Textdatei speichern
new_root = ET.Element("tv", {"generator-info-name": "Fellfresse Magent Musik EPG", "generated": now_dt.strftime("%d.%m.%Y %H:%M:%S %Z")})
new_root.extend(channel_elements + programme_elements)
ET.indent(new_root, space="    ")

try:
    xml_bytes = ET.tostring(new_root, encoding="latin-1", xml_declaration=False)
    header = b'<?xml version="1.0" encoding="latin-1"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
    with gzip.open(output_file, "wb", compresslevel=9) as f:
        f.write(header + xml_bytes + b"\n")
except UnicodeEncodeError as e:
    sys.exit(log_error(f"Zeichensatz-Fehler (latin-1) beim Schreiben der XML-Datei: {e}") or 1)
except Exception as e:
    sys.exit(log_error(f"Fehler beim Speichern der Ausgabedatei ({output_file}): {e}") or 1)

try:
    lines = [
        f"Anbieter: {active_providers} | Gesamt: {total_channels} Sender",
        f"Erstellt am: {now_dt.strftime('%d.%m.%Y um %H:%M:%S %Z')}",
        "=" * 55, "",
    ]
    for prov, chs in provider_summary:
        lines += [f"[{prov}] ({len(chs)} Sender)", "-" * 40] + [f"  {n} ({i})" for n, i in chs] + [""]
    with open(txt_output_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip() + "\n")
except Exception as e:
    sys.exit(log_error(f"Fehler beim Speichern der Textdatei ({txt_output_file}): {e}") or 1)

log(f"Fertig: {total_channels} Sender, {active_providers} Anbieter in: {output_file}")
