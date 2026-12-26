#!/usr/bin/env python3
import argparse, datetime, gzip, json, os, re, sys, threading, time, urllib.error, urllib.parse, urllib.request, zlib
from concurrent.futures import ThreadPoolExecutor
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

DIR = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Europe/Berlin")
MB_URL = "https://epg.musicboxtv.net/"
MB_CH = [("MusicBoxClassic", "Music Box Classic", "classic", ()), ("MusicBoxDance", "Music Box Dance", "dance", ()), ("MusicBoxHits", "Music Box Hits", "hits", ()), ("MusicBoxSexy", "Music Box Sexy", "sexy", ("_fr_", "_it_"))]
RAKUTEN_URL = "https://gizmo.rakuten.tv/v3/live_channels/{}"
RAKUTEN_SRC = [
    {"label": "Rakuten TV DE", "locale": "de", "market_code": "de", "lang": "de", "channels": ["that-s-70s", "that-s-80s", "that-s-rock", "that-s-90s00s", "deluxe-deutschpop", "vevo-pop-de", "vevo-schlager-pop-de"]},
    {"label": "Rakuten TV NL", "locale": "nl", "market_code": "nl", "lang": "nl", "channels": ["your-60-s-nl", "your-70-s-nl", "your-80-s-nl", "tmf-nl"]},
]
XML_SRC = [
    {"label": "Open FR EPG", "url": "https://www.open-epg.com/files/france.xml.gz", "map": {"StingrayIConcerts.fr": "Stingray iConcerts"}},
    {"label": "Zattoo AT EPG", "url": "https://raw.githubusercontent.com/Fellfresse/Zattoo-EPG/master/zattoo_at_epg.xml.gz", "map": {"kronehit_tv_at": "Kronehit TV"}},
    {"label": "Zattoo CH EPG", "url": "https://raw.githubusercontent.com/Fellfresse/Zattoo-EPG/master/zattoo_ch_epg.xml.gz", "map": {"deluxe-music": "DELUXE MUSIC", "deluxe_dance_de": "DLX Dance", "deluxe_rap_de": "DLX Rap"}},
    {"label": "IPTVX One EPG", "url": "https://iptvx.one/epg/epg.xml.gz", "map": {"retro-music-cz": "retro-music-tv", "deejaytv-it": "deejay-tv"}, "lang": "en"},
]
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36", "Accept": "application/json, application/xml, text/xml, text/plain, */*", "Origin": "https://rakuten.tv", "Referer": "https://rakuten.tv/"}


def fetch(url: str, hdr: dict | None = None, timeout: int = 45) -> bytes | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"], **(hdr or {})}), timeout=timeout) as r:
            raw, enc = r.read(), r.headers.get("Content-Encoding", "").lower()
            if enc == "deflate":
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            while raw.startswith(b"\x1f\x8b"):
                raw = gzip.decompress(raw)
            return raw
    except urllib.error.HTTPError as e:
        d = e.read().decode("utf-8", "ignore")[:200].strip() if e.fp else ""
        print(f"  WARNUNG: HTTP {e.code} bei {url}{f' -- {d}' if d else ''}", file=sys.stderr)
    except Exception as e:
        print(f"  WARNUNG: Fehler bei {url}: {e}", file=sys.stderr)
    return None


def parse_ts(s: str) -> datetime.datetime | None:
    if not (m := re.match(r"^(\d{14})\s*([+-]\d{4})?$", s.strip())):
        return None
    return datetime.datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=datetime.datetime.strptime(m.group(2), "%z").tzinfo if m.group(2) else TZ)


def in_win(start: str, stop: str, cs: datetime.datetime, ce: datetime.datetime) -> bool:
    sdt, edt = parse_ts(start), parse_ts(stop) if stop else None
    return not ((edt and edt < cs) or (sdt and sdt > ce))


def clean_el(el: ET.Element, lang: str | None = None, tags: tuple[str, ...] = ()) -> None:
    for t in tags if lang else ():
        els = el.findall(t)
        if len(els) > 1:
            keep = next((x for x in els if x.get("lang") == lang), els[0])
            for x in els:
                if x is not keep:
                    el.remove(x)
    if el.text and not el.text.strip():
        el.text = None
    if el.tail and not el.tail.strip():
        el.tail = None
    for c in el:
        clean_el(c)


def mk_ch(cid: str, name: str, lang: str = "de", logo: str = "") -> ET.Element:
    ch = ET.Element("channel", {"id": cid})
    ET.SubElement(ch, "display-name", {"lang": lang}).text = name
    if logo:
        ET.SubElement(ch, "icon", {"src": logo})
    return ch


def fetch_musicbox(cs: datetime.datetime, ce: datetime.datetime, workers: int):
    print("Erstelle Music Box EPG...")
    idx = f"{MB_URL}xml"
    files = re.findall(r'href=["\']([^"\']+\.xml)["\']', (fetch(idx, {"Referer": idx}) or b"").decode("utf-8", "ignore"), re.I)
    chs = [mk_ch(c, n, "de", f"{MB_URL}img/logo_music_box_{k}.png") for c, n, k, _ in MB_CH]
    added = [(n, c) for c, n, _, _ in MB_CH]

    sd, ed = cs.astimezone(TZ).date(), ce.astimezone(TZ).date()
    tasks = []
    for off in range((ed - sd).days + 1):
        ds = (sd + datetime.timedelta(days=off)).strftime("%d_%m_%Y")
        for c, n, k, ex in MB_CH:
            if m := sorted((f for f in files if k in f.lower() and ds in f.lower() and not any(x in f.lower() for x in ex)), key=lambda x: ("_de_" not in x.lower(), x)):
                tasks.append((c, n, f"{idx}/{m[0]}"))

    def parse_mb_ts(raw: str) -> str:
        m = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\s*([+-]\d{4})?$", raw.strip())
        if not m:
            raise ValueError(f"Unerwartetes Zeitformat: {raw}")
        y, mo, d, h, mi, s = map(int, m.groups()[:6])
        tz = datetime.datetime.strptime(m.group(7), "%z").tzinfo if m.group(7) else TZ
        return (datetime.datetime(y, mo, d, tzinfo=tz) + datetime.timedelta(hours=h - 1, minutes=mi, seconds=s)).astimezone(TZ).strftime("%Y%m%d%H%M%S %z")

    def load(t):
        c, n, u = t
        if not (data := fetch(u, {"Referer": idx})):
            return c, []
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            return c, []
        out = []
        for p in root.findall(".//programme"):
            if (s := p.attrib.get("start")) and (e := p.attrib.get("stop")):
                ic = p.find("icon")
                out.append({"start": parse_mb_ts(s), "stop": parse_mb_ts(e), "title": (p.findtext("title") or "").strip() or n, "desc": (p.findtext("desc") or "").strip(), "icon": ic.attrib.get("src", "") if ic is not None else "", "rating": (p.findtext("rating") or "").strip()})
        return c, out

    raw_p = {c: [] for c, _, _, _ in MB_CH}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for c, items in ex.map(load, tasks):
            raw_p[c].extend(items)

    progs = []
    for c, _, _, _ in MB_CH:
        merged = []
        for it in sorted(raw_p[c], key=lambda x: x["start"]):
            if merged and merged[-1]["stop"] == it["start"] and merged[-1]["title"] == it["title"] and merged[-1]["desc"] == it["desc"]:
                merged[-1]["stop"] = it["stop"]
            else:
                merged.append(it)
        for it in merged:
            if in_win(it["start"], it["stop"], cs, ce):
                pr = ET.Element("programme", {"start": it["start"], "stop": it["stop"], "channel": c})
                ET.SubElement(pr, "title", {"lang": "en"}).text = it["title"]
                if it["desc"]:
                    ET.SubElement(pr, "desc", {"lang": "en"}).text = it["desc"]
                if it["icon"]:
                    ET.SubElement(pr, "icon", {"src": it["icon"]})
                ET.SubElement(pr, "category", {"lang": "de"}).text = "Musik"
                if it["rating"]:
                    ET.SubElement(ET.SubElement(pr, "rating"), "value").text = it["rating"]
                progs.append(pr)
    return "Music Box", chs, progs, added


def fetch_xml(grp: str, lbl: str, url: str, cs: datetime.datetime, ce: datetime.datetime, id_map: dict | None = None, lang: str | None = None):
    print(f"Lade {lbl}...")
    if not (data := fetch(url)):
        return grp, [], [], []
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        print(f"  WARNUNG: Parse-Fehler bei {lbl}: {e}", file=sys.stderr)
        return grp, [], [], []

    chs, progs, added, valid = [], [], [], set()
    for ch in root.findall("channel"):
        rid = (ch.get("id") or "").strip()
        if rid and (id_map is None or rid in id_map) and (cid := id_map[rid] if id_map else rid) not in valid:
            valid.add(cid)
            ch.set("id", cid)
            clean_el(ch, lang, ("display-name",))
            chs.append(ch)
            dn = ch.find("display-name")
            added.append((dn.text.strip() if dn is not None and dn.text else cid, cid))

    for pr in root.findall("programme"):
        rid, st = (pr.get("channel") or "").strip(), (pr.attrib.get("start") or "").strip()
        if rid and st and (id_map is None or rid in id_map) and (cid := id_map[rid] if id_map else rid) in valid and in_win(st, (pr.attrib.get("stop") or "").strip(), cs, ce):
            clean_el(pr, lang, ("title", "sub-title", "desc"))
            pr.set("channel", cid)
            progs.append(pr)
    return grp, chs, progs, added


def fetch_rakuten(cfg: dict, cs: datetime.datetime, ce: datetime.datetime, workers: int):
    print(f"Erstelle {cfg['label']} EPG...")
    fs = cs.astimezone(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
    fe = ce.astimezone(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    lock, last = threading.Lock(), [0.0]

    def get_ch(cid: str):
        title, logo, raw_progs, seen, cur = None, None, [], set(), fs
        while cur < fe:
            be = min(cur + datetime.timedelta(days=3), fe)
            q = urllib.parse.urlencode({"device_identifier": "web", "device_stream_audio_quality": "2.0", "device_stream_hdr_type": "NONE", "device_stream_video_quality": "HD", "epg_duration_minutes": str(int((be - cur).total_seconds() // 60)), "epg_starts_at": cur.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "epg_starts_at_timestamp": str(int(cur.timestamp())), "epg_ends_at": be.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "epg_ends_at_timestamp": str(int(be.timestamp())), "locale": cfg["locale"], "market_code": cfg["market_code"]})
            with lock:
                if (w := 0.15 - (time.monotonic() - last[0])) > 0:
                    time.sleep(w)
                last[0] = time.monotonic()
            body, cur = fetch(f"{RAKUTEN_URL.format(cid)}?{q}", HEADERS), be
            try:
                data = json.loads(body.decode("utf-8")).get("data") or {} if body else {}
            except Exception:
                data = {}
            if data.get("id"):
                title, logo = title or data.get("title", cid), logo or (data.get("images") or {}).get("artwork")
                for p in data.get("live_programs", []):
                    if (k := (p.get("starts_at"), p.get("title"))) not in seen:
                        seen.add(k)
                        raw_progs.append(p)

        disp, progs = title or cid, []
        for p in sorted(raw_progs, key=lambda x: x.get("starts_at", "")):
            if p.get("starts_at") and p.get("ends_at"):
                try:
                    sdt, edt = datetime.datetime.fromisoformat(p["starts_at"]), datetime.datetime.fromisoformat(p["ends_at"])
                    sx, ex = f"{sdt:%Y%m%d%H%M%S %z}", f"{edt:%Y%m%d%H%M%S %z}"
                except ValueError:
                    continue
                if in_win(sx, ex, cs, ce):
                    el = ET.Element("programme", {"start": sx, "stop": ex, "channel": cid})
                    ET.SubElement(el, "title", {"lang": cfg["lang"]}).text = p.get("title") or ""
                    if p.get("description"):
                        ET.SubElement(el, "desc", {"lang": cfg["lang"]}).text = p["description"]
                    progs.append(el)
        return mk_ch(cid, disp, cfg["lang"], logo or ""), progs, (disp, cid)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(get_ch, cfg["channels"]))
    return cfg["label"], [r[0] for r in res], [p for r in res for p in r[1]], [r[2] for r in res]


def parse_hhmm(s: str) -> tuple[int, int]:
    if not (m := re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", s.strip())):
        raise ValueError(f"Ungültige Startzeit '{s}' (erwartet HH:MM).")
    return int(m.group(1)), int(m.group(2))


def build_dummy(path: str, def_start: str, cs: datetime.datetime, ce: datetime.datetime):
    parse_hhmm(def_start)
    target = os.path.join(path, "dummy_musikTV.json") if os.path.isdir(path) else path
    print(f"Erstelle Dummy Musik EPG ({target}, Start {def_start})...")
    if not os.path.isfile(target):
        print(f"  WARNUNG: Dummy-Datei fehlt: {target}", file=sys.stderr)
        return "Dummy Musik", [], [], []
    try:
        with open(target, encoding="utf-8") as f:
            raw = json.loads("".join(l for l in f if not l.lstrip().startswith("#")))
        cfg = raw["channels"] if isinstance(raw, dict) and isinstance(raw.get("channels"), list) else (raw if isinstance(raw, list) else [])
    except Exception as e:
        print(f"  WARNUNG: Fehler bei {target}: {e}", file=sys.stderr)
        return "Dummy Musik", [], [], []

    chs, progs, added = [], [], []
    ls, le = cs.astimezone(TZ), ce.astimezone(TZ)
    fd = ls.date() - datetime.timedelta(days=1)
    days = (le.date() - fd).days + 2

    for ch in cfg:
        if not (cid := (ch.get("id") or "").strip()):
            continue
        name = (ch.get("name") or cid).strip()
        chs.append(mk_ch(cid, name, "de", (ch.get("logo") or "").strip()))
        added.append((name, cid))
        dt, dd = (ch.get("title") or name).strip(), (ch.get("desc") or "").strip()

        if isinstance(ch.get("schedule"), list) and ch["schedule"]:
            slots = [(*parse_hhmm(e), dt, dd) if isinstance(e, str) else (*parse_hhmm(str(e["start"])), (e.get("title") or dt).strip(), (e.get("desc") if e.get("desc") is not None else dd).strip()) for e in ch["schedule"] if isinstance(e, str) or (isinstance(e, dict) and e.get("start"))]
        elif isinstance(ch.get("starts"), list) and ch["starts"]:
            slots = [(*parse_hhmm(str(t)), dt, dd) for t in ch["starts"]]
        else:
            bh, bm = parse_hhmm((ch.get("start") or def_start).strip())
            slots = [((bh + i * 6) % 24, bm, dt, dd) for i in range(4)]

        tl = sorted((datetime.datetime.combine(fd + datetime.timedelta(days=d), datetime.time(h, mi), tzinfo=TZ), t, desc) for d in range(days) for h, mi, t, desc in sorted(slots))
        for i in range(len(tl) - 1):
            ps, t, desc = tl[i]
            pe = tl[i + 1][0]
            if pe > ps and pe >= ls and ps <= le:
                pr = ET.Element("programme", {"start": f"{ps:%Y%m%d%H%M%S %z}", "stop": f"{pe:%Y%m%d%H%M%S %z}", "channel": cid})
                ET.SubElement(pr, "title", {"lang": "de"}).text = t
                if desc:
                    ET.SubElement(pr, "desc", {"lang": "de"}).text = desc
                ET.SubElement(pr, "category", {"lang": "de"}).text = "Musik"
                progs.append(pr)
    return "Dummy Musik", chs, progs, added


def main() -> None:
    p = argparse.ArgumentParser(description="Erstellt ein kombiniertes XMLTV-EPG parallel als .xml.gz inklusive Senderliste.")
    p.add_argument("--days", type=int, default=4)
    p.add_argument("--past-hours", type=int, default=2)
    p.add_argument("--out", default=os.path.join(DIR, "EPG", "kombi_12H.xml.gz"))
    p.add_argument("--list-out", default=os.path.join(DIR, "EPG", "Sender_12H.txt"))
    p.add_argument("--dummy-dir", "--dummy-config", dest="dummy_dir", default=os.path.join(DIR, "dummy", "dummy_musikTV.json"))
    p.add_argument("--dummy-start", default="00:00")
    p.add_argument("--list-sort", choices=["provider", "alpha"], default="provider")
    p.add_argument("--workers", type=int, default=8)
    args = p.parse_args()

    t0, now = time.monotonic(), datetime.datetime.now(TZ)
    cs, ce, sw = now - datetime.timedelta(hours=args.past_hours), now + datetime.timedelta(days=args.days), max(2, args.workers // 2)

    tasks = [
        lambda: fetch_musicbox(cs, ce, sw),
        lambda: fetch_xml("Vantage TV", "Vantage TV EPG", "https://vantagetv.eu/epg.xml", cs, ce),
        *[lambda s=s: fetch_rakuten(s, cs, ce, sw) for s in RAKUTEN_SRC],
        *[lambda s=s: fetch_xml(s["label"], s["label"], s["url"], cs, ce, s["map"], s.get("lang")) for s in XML_SRC],
        lambda: build_dummy(args.dummy_dir, args.dummy_start, cs, ce),
    ]
    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        results = [f.result() for f in [ex.submit(fn) for fn in tasks]]

    existing, seen, grouped, stats, chs, progs = set(), set(), [], [], [], []
    for lbl, c_els, p_els, info in results:
        imap, added, p_cnt = dict((cid, name) for name, cid in info), [], 0
        for ch in c_els:
            if (cid := ch.attrib["id"]) not in existing:
                existing.add(cid)
                chs.append(ch)
                added.append((imap.get(cid, cid), cid))
        for pr in p_els:
            if (k := (pr.attrib["channel"], pr.attrib["start"])) not in seen:
                seen.add(k)
                progs.append(pr)
                p_cnt += 1
        grouped.append((lbl, added))
        stats.append((lbl, len(added), p_cnt))

    fin = datetime.datetime.now(TZ)
    gz_out = args.out if args.out.lower().endswith(".gz") else f"{args.out}.gz"
    os.makedirs(os.path.dirname(os.path.abspath(gz_out)), exist_ok=True)
    with gzip.open(gz_out, "wb", compresslevel=9) as f:
        f.write(f'<?xml version="1.0" encoding="utf-8"?>\n<tv generator-info-name="Fellfresse" generator-info="Kombi EPG 12H" generated="{fin:%Y-%m-%d %H:%M:%S %Z}">\n{"".join(ET.tostring(e, encoding="unicode") for e in chs + progs)}</tv>\n'.encode("utf-8"))

    total = sum(len(c) for _, c in grouped)
    os.makedirs(os.path.dirname(os.path.abspath(args.list_out)), exist_ok=True)
    with open(args.list_out, "w", encoding="utf-8") as f:
        f.write(f"Anbieter: {len(grouped)} | Gesamt: {total}\nErstellt am: {fin:%d.%m.%Y um %H:%M:%S %Z}\n{'=' * 55}\n\n")
        if args.list_sort == "alpha":
            f.writelines(f"{n} ({c})\n" for n, c in sorted((x for _, ch in grouped for x in ch), key=lambda x: x[0].casefold()))
        else:
            for prov, ch in grouped:
                f.write(f"[{prov}] ({len(ch)} Sender)\n{'-' * 40}\n" + "".join(f"  {n} ({c})\n" for n, c in sorted(ch, key=lambda x: x[0].casefold())) + "\n")

    print(f"\n-> Zusammenfassung (Dauer: {time.monotonic() - t0:.1f}s):\n- EPG bis {ce:%d.%m.%Y %H:%M %Z}")
    for lbl, cc, pc in stats:
        print(f"- {lbl}: {cc} Sender, {pc} Sendungen")
    print(f"- Gesamt: {total} Sender\n\nGZIP-XML gespeichert unter: {gz_out}\nSenderliste gespeichert unter: {args.list_out}\n\nFertig!")


if __name__ == "__main__":
    main()
