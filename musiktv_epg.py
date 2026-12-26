import gzip
import os
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

tz = ZoneInfo("Europe/Berlin")
log = lambda msg: print(msg, flush=True)
log_error = lambda msg: print(f"FEHLER: {msg}", file=sys.stderr, flush=True)

epg_config = {
    "label": "Samsung TV Plus",
    "url": "https://github.com/matthuisman/i.mjh.nz/raw/refs/heads/master/SamsungTVPlus/all.xml.gz",
    "id_translation": {
        "DE2500001DO": "Cool Summer Channel",
        "GBBC19000017V": "Vevo Pop [UK]",
        "GBBD1900009UD": "Vevo 70s-80s [UK]",
        "GBBC2100002HP": "Vevo 90s-00s [UK]",
        "GBBD2300001C0": "Vevo Hip Hop-R-B [UK]",
        "GBBD3000004VR": "Def Jam",
        "FRBC2100001YY": "Vevo Pop [FR]",
        "FRBD1900013CB": "Vevo Rétro [FR]",
        "FRBC2100002JA": "Vevo Hip Hop-R-B [FR]",
        "ESBC2100001IU": "Vevo Pop [ES]",
        "ESBD230000289": "Vevo Retro [ES]",
        "ESBC2100002LV": "Vevo Latino [ES]",
        "ITBC2100001G9": "Vevo Pop [IT]",
        "ITBD1900010JL": "Vevo 70s-80s [IT]",
        "ITBC210000200": "Vevo 90s-00s [IT]",
        "ITBC1100011RK": "Rock TV [IT]",
        "IT500006GE": "70-80.it",
    },
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
}

cache_dir = "./MusikTV/Cache/EPG/"
cache_files = [
    "kombi_2H.xml.gz",
    "kombi_12H.xml.gz",
    "plex_music.xml.gz",
]

output_file = "./MusikTV/epg-musiktv.xml.gz"
txt_output_file = "./MusikTV/Senderliste.txt"
target_ids = set(epg_config["id_translation"])

try:
    os.makedirs(cache_dir, exist_ok=True)
    for path in (output_file, txt_output_file):
        os.makedirs(os.path.dirname(path), exist_ok=True)
except OSError as e:
    sys.exit(log_error(f"Verzeichnisse konnten nicht erstellt werden: {e}") or 1)

now_dt = datetime.now(tz)
channel_elements, programme_elements, provider_summary = [], [], []
seen_channel_ids = set()
total_channels = active_providers = 0

# 1. Online-EPG laden
try:
    req = urllib.request.Request(epg_config["url"], headers=HEADERS)
    log(f"Lade {epg_config['label']}...")
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw_data = resp.read()

    if raw_data.startswith(b'\x1f\x8b'):
        xml_bytes = gzip.decompress(raw_data)
    else:
        xml_bytes = raw_data

    root = ET.fromstring(xml_bytes)

    p_list = []
    for ch in root.findall("channel"):
        raw_id = ch.get("id")
        if raw_id is None:
            continue
        cid = raw_id.strip()
        if cid in target_ids:
            new_id = epg_config["id_translation"][cid]
            if new_id in seen_channel_ids:
                continue
            seen_channel_ids.add(new_id)
            ch.set("id", new_id)
            if (dn := ch.find("display-name")) is not None:
                dn.text = new_id
            channel_elements.append(ch)
            p_list.append((new_id, new_id))

    for prog in root.findall("programme"):
        raw_id = prog.get("channel")
        if raw_id is None:
            continue
        cid = raw_id.strip()
        if cid in target_ids:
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
except OSError as e:
    log_error(f"Fehler bei der Dekomprimierung von {epg_config['label']}: {e}")
except ET.ParseError as e:
    log_error(f"Ungültiges XML von {epg_config['label']}: {e}")
except Exception as e:
    log_error(f"Unerwarteter Fehler bei {epg_config['label']}: {e}")

# 2. Ausgewählte Cache-EPG-Dateien aus ./MusikTV/Cache/EPG/ laden
for fname in cache_files:
    cache_path = os.path.join(cache_dir, fname)
    if not os.path.exists(cache_path):
        log(f"Hinweis: Cache-Datei {fname} nicht gefunden, wird übersprungen.")
        continue

    try:
        log(f"Lade Cache-Datei {fname}...")
        with gzip.open(cache_path, "rb") as f:
            cache_xml_bytes = f.read()

        cache_root = ET.fromstring(cache_xml_bytes)

        c_list = []
        valid_cache_cids = set()
        for ch in cache_root.findall("channel"):
            raw_id = ch.get("id")
            if raw_id is None:
                continue
            cid = raw_id.strip()
            if not cid or cid in seen_channel_ids:
                continue
            seen_channel_ids.add(cid)
            valid_cache_cids.add(cid)
            dn = ch.find("display-name")
            cname = dn.text.strip() if dn is not None and dn.text else cid
            channel_elements.append(ch)
            c_list.append((cname, cid))

        for prog in cache_root.findall("programme"):
            raw_id = prog.get("channel")
            if raw_id is None:
                continue
            cid = raw_id.strip()
            if cid in valid_cache_cids:
                programme_elements.append(prog)

        if c_list:
            log(f"  -> {len(c_list)} Sender aus {fname} übernommen")
            total_channels += len(c_list)
            active_providers += 1
            provider_summary.append((f"Cache: {fname}", c_list))
        else:
            log(f"  -> Keine neuen Sender in {fname} gefunden")

    except OSError as e:
        log_error(f"Fehler beim Lesen/Dekomprimieren von {fname}: {e}")
    except ET.ParseError as e:
        log_error(f"Ungültiges XML in Cache-Datei {fname}: {e}")
    except Exception as e:
        log_error(f"Unerwarteter Fehler bei Cache-Datei {fname}: {e}")

if not total_channels:
    sys.exit(log_error("Keine Sender verarbeitet. Ausgabedatei wird nicht überschrieben.") or 1)

# 3. XML & Textdatei speichern
new_root = ET.Element("tv", {"generator-info-name": "Fellfresse MusikTV EPG", "generated": now_dt.strftime("%d.%m.%Y %H:%M:%S %Z")})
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
