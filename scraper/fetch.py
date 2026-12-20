#!/usr/bin/env python3
"""札幌の地上波で放送される番組から、登録アーティストの出演予定を集めて JSON にする。

情報源:
  1. Gガイド（bangumi.org）札幌の番組表 … 番組名・説明文・詳細ページの出演者
  2. アーティスト公式スケジュール（ME:I / ハロー!プロジェクト）
  3. テレ東の「出演番組」ページ
  4. 歌番組の公式サイト（ページ内に名前があるか）
  5. Google ニュース RSS（参考情報）
出力: docs/data/results.json, docs/data/epg.json, debug/*.html（解析調整用）
"""
import datetime as dt
import difflib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "artists.json")
OUT_DIR = os.path.join(ROOT, "docs", "data")
DEBUG_DIR = os.path.join(ROOT, "debug")

JST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime.now(JST)
DAYS_AHEAD = 8
DETAIL_LIMIT = 180
DELAY = 1.2  # 秒。相手サイトに負担をかけないための間隔
UA = "Mozilla/5.0 (personal tv-search bot; GitHub Actions; 1-3 runs/day)"

GG_GRID = "https://bangumi.org/epg/td?broad_cast_date={date}&ggm_group_id=1"  # 1 = 札幌
GG_BASE = "https://bangumi.org"

# 札幌の局（表示名）
SAPPORO_STATIONS = ["NHK総合", "Eテレ", "HBC", "STV", "HTB", "TVh", "UHB"]
STATION_PATTERNS = [
    ("Eテレ", r"Eテレ|NHKEテレ|ＥテレNHK|教育テレビ"),
    ("NHK総合", r"NHK総合|ＮＨＫ総合|NHK\s*G\b"),
    ("HBC", r"HBC|北海道放送"),
    ("STV", r"STV|札幌テレビ"),
    ("HTB", r"HTB|北海道テレビ"),
    ("TVh", r"TVh|TVH|テレビ北海道"),
    ("UHB", r"UHB|北海道文化放送"),
]
# キー局 → 札幌の系列局
KEY_TO_SAPPORO = [
    (r"\bNTV\b|日本テレビ|日テレ", "STV"),
    (r"\bEX\b|テレビ朝日|テレ朝|ANB", "HTB"),
    (r"\bTBS\b", "HBC"),
    (r"\bCX\b|フジテレビ|フジ", "UHB"),
    (r"\bTX\b|テレビ東京|テレ東", "TVh"),
    (r"Eテレ", "Eテレ"),
    (r"\bNHK\b|NHK総合", "NHK総合"),
]
BS_PATTERN = r"\bBS|ＢＳ|BS\d|BSテレ東|BS日テレ|BS朝日|BS-TBS|BSフジ|NHK BS"

session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept-Language": "ja,en;q=0.5"})
SOURCE_STATUS = []


# ---------------------------------------------------------------- 共通
def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url, debug_name=None):
    for attempt in range(2):
        try:
            time.sleep(DELAY)
            r = session.get(url, timeout=25)
            if r.status_code == 200:
                r.encoding = r.apparent_encoding if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
                if debug_name:
                    save_debug(debug_name, r.text)
                return r.text
            log(f"HTTP {r.status_code}: {url}")
            if r.status_code in (403, 404, 410):
                return None
        except requests.RequestException as e:
            log(f"error {e}: {url}")
    return None


def save_debug(name, text):
    os.makedirs(DEBUG_DIR, exist_ok=True)
    with open(os.path.join(DEBUG_DIR, f"{name}.html"), "w", encoding="utf-8") as f:
        f.write(text[:600_000])


def status(name, ok, count=0, note=""):
    SOURCE_STATUS.append({"name": name, "ok": ok, "count": count, "note": note})
    log(f"[{'OK' if ok else 'NG'}] {name}: {count} {note}")


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", "", s)


def clean(s):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()


def canon_station(text):
    t = unicodedata.normalize("NFKC", text or "")
    for name, pat in STATION_PATTERNS:
        if re.search(pat, t):
            return name
    return None


def key_to_sapporo(text):
    t = unicodedata.normalize("NFKC", text or "")
    if re.search(BS_PATTERN, t):
        return "BS"
    for pat, st in KEY_TO_SAPPORO:
        if re.search(pat, t):
            return st
    return None


def infer_year(month):
    y = NOW.year
    if month < NOW.month - 6:
        y += 1
    elif month > NOW.month + 6:
        y -= 1
    return y


def make_dt(y, mo, d, h=0, mi=0):
    """24時以降表記（25:14 など）にも対応"""
    base = dt.datetime(y, mo, d, tzinfo=JST)
    return base + dt.timedelta(hours=int(h), minutes=int(mi))


TITLE_ALIASES = [
    (r"music\s*station|mステ", "ミュージックステーション"),
    (r"fns\s*music\s*festival", "FNS歌謡祭"),
    (r"cdtv\s*live!?\s*live!?", "CDTVライブ!ライブ!"),
    (r"buzz\s*rhythm", "バズリズム"),
    (r"kohaku|紅白(?!歌合戦)", "紅白歌合戦"),
    (r"song\s*sunset", "ソング サンセット"),
]


def core_title(t):
    t = unicodedata.normalize("NFKC", t or "")
    for pat, rep in TITLE_ALIASES:
        t = re.sub(pat, rep, t, flags=re.I)
    t = re.sub(r"[【\[［(（「『].*?[】\]］)）」』]", "", t)
    t = re.sub(r"(2時間|3時間|4時間)?(SP|スペシャル|特別編|拡大版|生放送)", "", t)
    return norm(t)[:14]


def title_similar(a, b):
    ca, cb = core_title(a), core_title(b)
    if not ca or not cb:
        return False

    def full(t):
        t = unicodedata.normalize("NFKC", t or "")
        for pat, rep in TITLE_ALIASES:
            t = re.sub(pat, rep, t, flags=re.I)
        return norm(t)

    if ca in full(b) or cb in full(a):
        return True
    return difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.62


# ---------------------------------------------------------------- 照合
def load_config():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def term_hit(text, term):
    """1語の一致判定。
    英字を含む語：前後に英字が続く場合は除外（INI が mini / INITIAL に当たらない）。
                  すべて大文字の語（INI, ME:I, MIU など）は大文字・小文字も区別する。
    日本語の語：空白を無視した部分一致。"""
    t = unicodedata.normalize("NFKC", term or "").strip()
    if not t:
        return False
    if re.search(r"[A-Za-z]", t):
        body = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or ""))
        pat = r"\s*".join(re.escape(ch) for ch in t.replace(" ", ""))
        flags = 0 if t == t.upper() else re.I
        return bool(re.search(rf"(?<![A-Za-z]){pat}(?![A-Za-z])", body, flags))
    return norm(t) in norm(text)


def match_artist(text, artist):
    """本文 text に artist が出てくれば、ヒットした語のリストを返す"""
    groups = [t for t in artist["group_terms"] if term_hit(text, t)]
    members = [m for m in artist.get("member_terms", []) if term_hit(text, m)]
    if artist.get("member_requires_group") and not groups:
        # グループ名がなくても拾うメンバー（member_standalone）だけ残す
        solo = set(artist.get("member_standalone", []))
        members = [m for m in members if m in solo]
    return groups + members


# ---------------------------------------------------------------- 1. Gガイド 札幌
def gg_station_name(raw, band):
    name = re.sub(r"^\d+\s*", "", clean(raw))
    name = re.sub(r"[\d.．…]+$", "", name).strip()
    if band == "地上波":
        return canon_station(name) or name
    return name


def gg_parse_grid(html, date, band="地上波"):
    soup = BeautifulSoup(html, "html.parser")
    headers = [gg_station_name(li.get_text(" "), band) for li in soup.select("li.js_channel.topmost")]
    entries = []
    for ul in soup.select("ul[id^=program_line_]"):
        try:
            idx = int(ul["id"].rsplit("_", 1)[1]) - 1
        except ValueError:
            continue
        station = headers[idx] if 0 <= idx < len(headers) else None
        for li in ul.find_all("li", recursive=False):
            a = li.find("a", href=re.compile(r"/tv_events/"))
            if not a:
                continue
            url = urllib.parse.urljoin(GG_BASE, a["href"])
            m = re.search(r"/tv_events/([^?/#]+)", url)
            if not m:
                continue
            pt, pd = a.find(class_="program_title"), a.find(class_="program_detail")
            full = clean(a.get_text(" "))
            title = clean(pt.get_text(" ")) if pt else full[:60]
            desc = clean(pd.get_text(" ")) if pd else ""
            start = end = None
            if re.fullmatch(r"\d{12}", li.get("s", "")):
                start = dt.datetime.strptime(li["s"], "%Y%m%d%H%M").replace(tzinfo=JST)
            if re.fullmatch(r"\d{12}", li.get("e", "")):
                end = dt.datetime.strptime(li["e"], "%Y%m%d%H%M").replace(tzinfo=JST)
            entries.append({
                "id": m.group(1), "url": url, "title": title, "desc": desc[:400],
                "start": start.isoformat() if start else None,
                "end": end.isoformat() if end else None,
                "date": date.isoformat(), "station": station, "band": band, "detail": "",
            })
    return entries


def gg_parse_detail(html):
    soup = BeautifulSoup(html, "html.parser")
    info = {}
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        info["title"] = clean(og["content"])
    md = soup.find("meta", attrs={"name": "description"})
    text = clean(soup.get_text(" "))
    info["text"] = ((md.get("content", "") + " ") if md else "") + text
    m = re.search(
        r"(?:(\d{4})年)?\s*(\d{1,2})月\s*(\d{1,2})日\s*[（(][^)）]{1,3}[)）]\s*(\d{1,2}):(\d{2})\s*[～〜~\-ー－]\s*(\d{1,2}):(\d{2})",
        text)
    if m:
        y = int(m.group(1)) if m.group(1) else infer_year(int(m.group(2)))
        mo, d = int(m.group(2)), int(m.group(3))
        info["start"] = make_dt(y, mo, d, m.group(4), m.group(5)).isoformat()
        info["end"] = make_dt(y, mo, d, m.group(6), m.group(7)).isoformat()
        info["station"] = canon_station(text[m.end(): m.end() + 80]) or canon_station(text[max(0, m.start() - 80): m.start()])
    return info


GG_BS = "https://bangumi.org/epg/bs?broad_cast_date={date}"


def collect_epg():
    entries = {}
    for band, tmpl, dbg in (("地上波", GG_GRID, "gguide_grid"), ("BS", GG_BS, "gguide_bs")):
        ok_days = 0
        n0 = len(entries)
        for i in range(DAYS_AHEAD):
            day = (NOW - dt.timedelta(hours=5)).date() + dt.timedelta(days=i)  # 番組表の1日は朝5時始まり
            html = fetch(tmpl.format(date=day.strftime("%Y%m%d")), debug_name=dbg if i == 0 else None)
            if not html:
                continue
            got = gg_parse_grid(html, day, band)
            if got:
                ok_days += 1
            for e in got:
                entries.setdefault(e["id"], e)
        status(f"Gガイド 番組表（{'札幌 地上波' if band == '地上波' else 'BS'}）", ok_days > 0,
               len(entries) - n0, f"{ok_days}/{DAYS_AHEAD}日分")
    return list(entries.values())


def enrich_details(epg, wanted_ids):
    n = 0
    first = True
    for e in epg:
        if e["id"] not in wanted_ids or n >= DETAIL_LIMIT:
            continue
        html = fetch(e["url"], debug_name="gguide_detail" if first else None)
        first = False
        n += 1
        if not html:
            continue
        info = gg_parse_detail(html)
        e["detail"] = info.get("text", "")[:4000]
        for k in ("start", "end", "station"):
            if info.get(k) and not e.get(k):
                e[k] = info[k]
    status("Gガイド 番組詳細", n > 0 or not wanted_ids, n)


# ---------------------------------------------------------------- 2. 公式スケジュール
DATE_PATTERNS = [
    r"(\d{4})[./年](\d{1,2})[./月](\d{1,2})",
    r"(\d{1,2})/(\d{1,2})\s*[（(][月火水木金土日]",
    r"(\d{1,2})月(\d{1,2})日",
    r"(\d{1,2})\.(\d{1,2})\s*[（(]",
]


def parse_date(text, broadcast_first=False):
    pats = DATE_PATTERNS[1:] + DATE_PATTERNS[:1] if broadcast_first else DATE_PATTERNS
    for pat in pats:
        m = re.search(pat, text)
        if m:
            g = [int(x) for x in m.groups()]
            if len(g) == 3:
                return g[0], g[1], g[2]
            return infer_year(g[0]), g[0], g[1]
    return None


def parse_time(text):
    m = re.search(r"(\d{1,2})[:：](\d{2})\s*[-～〜~ー－]\s*(\d{1,2})[:：](\d{2})", text)
    if m:
        return [int(x) for x in m.groups()]
    m = re.search(r"(\d{1,2})[:：](\d{2})", text)
    if m:
        return [int(m.group(1)), int(m.group(2)), None, None]
    return None


def extract_title(text):
    m = re.search(r"[『「]([^』」]{2,80})[』」]", text)
    return clean(m.group(1)) if m else None


def make_official_item(artist, text, source, url, default_title=None, broadcast_first=False):
    d = parse_date(text, broadcast_first)
    if not d:
        return None
    tm = parse_time(text)
    y, mo, da = d
    try:
        start = make_dt(y, mo, da, *(tm[:2] if tm else (0, 0)))
    except ValueError:
        return None
    end = None
    if tm and tm[2] is not None:
        end = make_dt(y, mo, da, tm[2], tm[3])
    title = extract_title(text) or default_title
    if not title:
        return None
    return {
        "artist": artist["id"], "title": title, "key_station_text": text[:200],
        "sapporo_station": key_to_sapporo(text), "start": start.isoformat(),
        "has_time": bool(tm), "end": end.isoformat() if end else None,
        "source": source, "url": url,
    }


def is_tv_text(text):
    t = unicodedata.normalize("NFKC", text)
    if re.search(r"\bRADIO\b|ラジオ|\bFM\b|MAGAZINE|雑誌|WEB MEDIA", t) and not re.search(r"\bTV\b|テレビ", t):
        return False
    return bool(re.search(r"\bTV\b|テレビ|\bNHK\b|\bNTV\b|\bEX\b|\bTBS\b|\bCX\b|\bTX\b|日テレ|テレ朝|フジ|テレ東", t))


MAGAZINES = []


def add_magazine(artist, y, mo, d, title, url, source, members=()):
    key = (artist["id"], f"{y:04d}-{mo:02d}-{d:02d}", norm(title))
    if any((m["artist"], m["date"], norm(m["title"])) == key for m in MAGAZINES):
        return
    MAGAZINES.append({"artist": artist["id"], "date": key[1], "title": title, "url": url,
                      "source": source, "members": [m for m in members if m and m != artist["name"]]})


def collect_mei(artist):
    """ME:I 公式：ul.list--schedule > li（日付）> div.list__txt（分類・タイトル）"""
    items = []
    base = artist["official"]["url"]
    html = fetch(base, debug_name="mei_schedule")
    if not html:
        status(f"{artist['name']} 公式スケジュール", False, 0, "取得失敗")
        return items
    soup = BeautifulSoup(html, "html.parser")
    htmls = [(base, html)]
    nxt = [a["href"] for a in soup.find_all("a", href=True) if re.search(r"NEXT|次の月|翌月", a.get_text(), re.I)]
    if nxt:
        u2 = urllib.parse.urljoin(base, nxt[0])
        h2 = fetch(u2)
        if h2:
            htmls.append((u2, h2))
    seen = set()
    n_mag = 0
    for page_url, h in htmls:
        s2 = BeautifulSoup(h, "html.parser")
        for li in s2.select("ul.list--schedule > li"):
            dm = re.search(r"(\d{1,2})\.(\d{1,2})", clean(li.find(class_="date").get_text(" ")) if li.find(class_="date") else "")
            if not dm:
                continue
            mo, d = int(dm.group(1)), int(dm.group(2))
            y = infer_year(mo)
            for box in li.select(".list__txt"):
                a = box.find("a", href=True)
                cat = clean(box.find(class_="category").get_text(" ")) if box.find(class_="category") else ""
                tit = clean(box.find(class_="tit").get_text(" ")) if box.find(class_="tit") else ""
                if not a or not tit:
                    continue
                url = urllib.parse.urljoin(base, a["href"])
                if url in seen:
                    continue
                seen.add(url)
                if cat.upper() == "MAGAZINE":
                    add_magazine(artist, y, mo, d, tit, url, "ME:I 公式")
                    n_mag += 1
                    continue
                if cat.upper() != "TV":
                    continue
                text = f"{mo}/{d}（ ） {tit}"
                detail = fetch(url, debug_name="mei_detail" if not items else None)
                dtext = clean(BeautifulSoup(detail, "html.parser").get_text(" ")) if detail else ""
                ttl = extract_title(tit)
                idx = dtext.find(ttl) if (dtext and ttl) else -1
                body = dtext[idx: idx + 800] if idx >= 0 else ""
                it = make_official_item(artist, body, "ME:I 公式", url, ttl, broadcast_first=True) if body else None
                if not it:
                    it = make_official_item(artist, f"{y}.{mo}.{d} {tit}", "ME:I 公式", url, ttl or tit)
                if it:
                    if not it["sapporo_station"]:
                        it["sapporo_station"] = key_to_sapporo(tit)
                    items.append(it)
    status(f"{artist['name']} 公式スケジュール", True, len(items), f"TV {len(items)}件・雑誌 {n_mag}件")
    return items


def collect_helloproject(artist):
    """ハロプロ公式：div[data-day] > div[data-category=TV] の構造を読む"""
    items, seen = [], set()
    base = artist["official"]["url"]
    urls = [base, urllib.parse.urljoin(base, "schedule/")]
    got_any = False
    for i, url in enumerate(urls):
        html = fetch(url, debug_name=f"official_{artist['id']}" + ("" if i == 0 else "_schedule"))
        if not html:
            continue
        got_any = True
        soup = BeautifulSoup(html, "html.parser")
        for el in soup.select('[data-category="MAGAZINE"]'):
            day_el = el.find_parent(attrs={"data-day": True})
            h2 = el.find(class_="ScheduleListItem__title") or el.find(["h2", "h3"])
            if not day_el or not h2:
                continue
            y, mo, d = (int(x) for x in day_el["data-day"].split("-"))
            tags = [clean(t.get_text(" ")) for t in el.select(".TagList__tag")]
            link = el.find("a", class_="ScheduleListItem")
            add_magazine(artist, y, mo, d, clean(h2.get_text(" ")),
                         urllib.parse.urljoin(base, link["href"]) if link and link.get("href") else url,
                         "ハロプロ公式", [re.sub(r"^.*?[:：]", "", t) for t in tags])
        for el in soup.select('[data-category="TV"]'):
            day_el = el.find_parent(attrs={"data-day": True})
            if not day_el:
                continue
            h2 = el.find(class_="ScheduleListItem__title") or el.find(["h2", "h3"])
            if not h2:
                continue
            head = clean(h2.get_text(" "))
            meta = el.find(class_="ContentMeta__schedule")
            tm = parse_time(clean(meta.get_text(" "))) if meta else None
            tags = [clean(t.get_text(" ")) for t in el.select(".TagList__tag")]
            station_part = head.split("「")[0]
            sp = canon_station(station_part) or key_to_sapporo(station_part)
            if not sp:
                continue  # 北海道で見られない地方局
            y, mo, d = (int(x) for x in day_el["data-day"].split("-"))
            start = make_dt(y, mo, d, *(tm[:2] if tm else (0, 0)))
            end = make_dt(y, mo, d, tm[2], tm[3]) if tm and tm[2] is not None else None
            key = (head, start.isoformat())
            if key in seen:
                continue
            seen.add(key)
            link = el.find("a", class_="ScheduleListItem")
            items.append({
                "artist": artist["id"], "title": extract_title(head) or head,
                "key_station_text": head, "sapporo_station": sp,
                "start": start.isoformat(), "has_time": bool(tm),
                "end": end.isoformat() if end else None,
                "source": "ハロプロ公式" + (f"（{'・'.join(t for t in tags if t != artist['name'])}）" if [t for t in tags if t != artist['name']] else ""),
                "url": urllib.parse.urljoin(base, link["href"]) if link and link.get("href") else url,
            })
    status(f"{artist['name']} 公式スケジュール", got_any, len(items))
    return items


def collect_generic_official(artist):
    """ハロプロ公式など構造が分からないサイト：テキストから「日付＋局＋タイトル」を拾う"""
    items = []
    url = artist["official"]["url"]
    html = fetch(url, debug_name=f"official_{artist['id']}")
    if not html:
        status(f"{artist['name']} 公式サイト", False, 0, "取得失敗（自動取得を受け付けていない可能性）")
        return items
    soup = BeautifulSoup(html, "html.parser")
    cands = [urllib.parse.urljoin(url, a["href"]) for a in soup.find_all("a", href=True)
             if re.search(r"media|schedule|tv|news", a["href"], re.I)]
    pages = [html] + [h for h in (fetch(u) for u in list(dict.fromkeys(cands))[:6]) if h]
    for h in pages:
        s = BeautifulSoup(h, "html.parser")
        for el in s.find_all(["li", "tr", "article", "dd", "p"]):
            text = clean(el.get_text(" "))
            if 10 < len(text) < 300 and is_tv_text(text) and parse_date(text):
                it = make_official_item(artist, text, f"{artist['name']} 公式", url)
                if it:
                    items.append(it)
    status(f"{artist['name']} 公式サイト", True, len(items), "試験的な読み取り")
    return items


# ---------------------------------------------------------------- 3. テレ東 出演番組
def collect_tvtokyo(artist):
    items = []
    for url in artist.get("tvtokyo_talent", []):
        html = fetch(url, debug_name=f"tvtokyo_{artist['id']}")
        if not html:
            status(f"テレ東 出演番組（{artist['name']}）", False)
            continue
        lines = [clean(x) for x in BeautifulSoup(html, "html.parser").get_text("\n").split("\n") if clean(x)]
        for i, line in enumerate(lines):
            m = re.match(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*\(.\)\s*(\d{1,2})時(\d{2})分", line)
            if not m or i == 0:
                continue
            st_line = lines[i + 1] if i + 1 < len(lines) else ""
            y, mo, d, h, mi = (int(x) for x in m.groups())
            items.append({
                "artist": artist["id"], "title": lines[i - 1], "key_station_text": st_line,
                "sapporo_station": "BS" if "BS" in st_line else "TVh",
                "start": make_dt(y, mo, d, h, mi).isoformat(), "has_time": True, "end": None,
                "source": "テレ東 出演番組", "url": url,
            })
        status(f"テレ東 出演番組（{artist['name']}）", True, len(items))
    return items


# ---------------------------------------------------------------- 4. 歌番組の公式サイト
def collect_show_sites(cfg):
    hits = []
    for show in cfg["show_sites"]:
        html = fetch(show["url"], debug_name="show_" + re.sub(r"\W", "", norm(show["name"]))[:20])
        if not html:
            status(f"番組公式：{show['name']}", False)
            continue
        text = clean(BeautifulSoup(html, "html.parser").get_text(" "))
        n = 0
        for artist in cfg["artists"]:
            terms = match_artist(text, artist)
            if terms:
                hits.append({"artist": artist["id"], "show": show, "terms": terms})
                n += 1
        status(f"番組公式：{show['name']}", True, n)
    return hits


# ---------------------------------------------------------------- 5. ニュース RSS
def collect_news(artist):
    q = urllib.parse.quote(artist["news_query"] + " when:14d")
    url = f"https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja"
    xml = fetch(url)
    out = []
    if xml:
        try:
            root = ET.fromstring(xml.encode("utf-8"))
            for it in root.iter("item"):
                title = it.findtext("title") or ""
                if not re.search(r"出演|放送|生出演|披露|登場|テレビ|番組", title):
                    continue
                out.append({"title": clean(title), "url": it.findtext("link"),
                            "date": it.findtext("pubDate"), "source": it.findtext("source")})
                if len(out) >= 15:
                    break
        except ET.ParseError:
            xml = None
    status(f"ニュース（{artist['name']}）", xml is not None, len(out))
    return out


# ---------------------------------------------------------------- 組み立て
def epg_text(e):
    return f"{e['title']} {e['desc']} {e.get('detail', '')}"


def find_epg_match(epg, title, station, start_iso):
    start = dt.datetime.fromisoformat(start_iso)
    best = None
    band = "BS" if station == "BS" else "地上波"
    for e in epg:
        if e.get("band", "地上波") != band:
            continue
        if band == "地上波" and station and e.get("station") and e["station"] != station:
            continue
        ed = dt.datetime.fromisoformat(e["start"]) if e.get("start") else dt.datetime.fromisoformat(e["date"] + "T05:00:00+09:00")
        if not (start - dt.timedelta(days=1) <= ed <= start + dt.timedelta(days=14)):
            continue
        if title_similar(title, e["title"]):
            # 公式の日時にいちばん近い回（北海道は遅れて放送することが多いので、前倒しは不利に）
            diff = (ed - start).total_seconds()
            score = diff if diff >= -3600 else abs(diff) * 3
            if best is None or score < best[0]:
                best = (score, e)
    return best[1] if best else None


def epg_item(e, artist_id, terms, source, note=""):
    return {
        "artist": artist_id, "status": "sapporo", "title": e["title"],
        "desc": (e["desc"] or "")[:200], "station": e.get("station"),
        "start": e.get("start"), "end": e.get("end"), "date": e["date"],
        "url": e["url"], "terms": terms, "sources": [source], "notes": [note] if note else [],
        "epg_id": e["id"], "band": e.get("band", "地上波"),
    }


def build(cfg, epg, official, show_hits):
    items = {}

    def add(key, item):
        if key in items:
            ex = items[key]
            for s in item["sources"]:
                if s not in ex["sources"]:
                    ex["sources"].append(s)
            for n in item.get("notes", []):
                if n not in ex["notes"]:
                    ex["notes"].append(n)
            ex["terms"] = sorted(set(ex["terms"]) | set(item["terms"]))
            for k in ("start", "end", "station"):
                if not ex.get(k) and item.get(k):
                    ex[k] = item[k]
        else:
            items[key] = item

    # A. 番組表・詳細ページに名前がある
    for e in epg:
        for artist in cfg["artists"]:
            terms = match_artist(epg_text(e), artist)
            if terms:
                add((artist["id"], e["id"]), epg_item(e, artist["id"], terms, "番組表"))

    # B. 公式スケジュール・テレ東（キー局の情報）→ 札幌の番組表と照合
    for o in official:
        if o["sapporo_station"] == "BS" and not find_epg_match(epg, o["title"], "BS", o["start"]):
            key = (o["artist"], "bs", norm(o["title"]), o["start"][:10])
            add(key, {"artist": o["artist"], "status": "bs", "title": o["title"], "desc": "",
                      "station": "BS", "start": o["start"] if o["has_time"] else None, "end": o["end"],
                      "date": o["start"][:10], "url": o["url"], "terms": [], "sources": [o["source"]],
                      "notes": ["BS番組表ではまだ確認できていません"], "band": "BS"})
            continue
        e = find_epg_match(epg, o["title"], o["sapporo_station"], o["start"])
        if e:
            add((o["artist"], e["id"]), epg_item(e, o["artist"], [], o["source"]))
        else:
            if dt.datetime.fromisoformat(o["start"]) < NOW - dt.timedelta(hours=6):
                continue
            key = (o["artist"], "key", o["sapporo_station"], o["start"])
            add(key, {"artist": o["artist"], "status": "key_only", "title": o["title"], "desc": "",
                      "station": o["sapporo_station"], "start": o["start"] if o["has_time"] else None,
                      "end": o["end"], "date": o["start"][:10], "url": o["url"], "terms": [],
                      "sources": [o["source"]], "band": "地上波",
                      "notes": ["東京での放送日時。札幌の番組表ではまだ確認できていません（時差放送・未放送の可能性）"]})

    # C. 歌番組の公式サイトに名前がある → 札幌での次回放送に付ける
    for h in show_hits:
        cands = [e for e in epg if norm(h["show"]["match"]) in norm(e["title"])]
        cands.sort(key=lambda e: e.get("start") or e["date"])
        note = f"「{h['show']['name']}」公式サイトに名前あり（どの回かは公式サイトで確認を）"
        if cands:
            add((h["artist"], cands[0]["id"]), epg_item(cands[0], h["artist"], h["terms"], "番組公式サイト", note))
        else:
            same = [i for i in items.values() if i["artist"] == h["artist"] and title_similar(h["show"]["name"], i["title"])]
            if same:
                for i in same:
                    if "番組公式サイト" not in i["sources"]:
                        i["sources"].append("番組公式サイト")
                continue
            add((h["artist"], "show", h["show"]["name"]), {
                "artist": h["artist"], "status": "show_site", "title": h["show"]["name"], "desc": "",
                "station": None, "start": None, "end": None, "date": NOW.date().isoformat(),
                "url": h["show"]["url"], "terms": h["terms"], "sources": ["番組公式サイト"], "band": "地上波",
                "notes": [note + "。札幌の番組表に該当回が見つかりません"]})

    out = list(items.values())
    cutoff = NOW - dt.timedelta(hours=3)
    def keep(i):
        s = i.get("end") or i.get("start")
        if s:
            return dt.datetime.fromisoformat(s) >= cutoff
        return i["date"] >= (NOW - dt.timedelta(hours=5)).date().isoformat()
    out = [i for i in out if keep(i)]
    out.sort(key=lambda i: (i.get("start") or i["date"] + "T99", i["title"]))
    return out


def main():
    cfg = load_config()
    os.makedirs(OUT_DIR, exist_ok=True)

    epg = collect_epg()

    official = []
    for artist in cfg["artists"]:
        t = artist.get("official", {}).get("type")
        if t == "mei_schedule":
            official += collect_mei(artist)
        elif t == "helloproject":
            official += collect_helloproject(artist)
        elif t:
            official += collect_generic_official(artist)
        official += collect_tvtokyo(artist)

    show_hits = collect_show_sites(cfg)

    # 詳細ページを見に行く番組：名前ヒット・歌番組・公式情報と似たタイトル
    music_words = [norm(w) for w in cfg.get("music_title_words", [])]
    wanted = set()
    for e in epg:
        nt = norm(e["title"])
        if any(match_artist(epg_text(e), a) for a in cfg["artists"]):
            wanted.add(e["id"])
        elif any(w in nt for w in music_words):
            wanted.add(e["id"])
        elif any(title_similar(o["title"], e["title"]) for o in official):
            wanted.add(e["id"])
    enrich_details(epg, wanted)

    items = build(cfg, epg, official, show_hits)
    news = {a["id"]: collect_news(a) for a in cfg["artists"]}

    result = {
        "updated_at": NOW.isoformat(),
        "artists": [{"id": a["id"], "name": a["name"],
                     "terms": a["group_terms"] + a.get("member_terms", [])} for a in cfg["artists"]],
        "items": items, "news": news, "sources": SOURCE_STATUS,
        "magazines": sorted([m for m in MAGAZINES if m["date"] >= (NOW.date() - dt.timedelta(days=14)).isoformat()],
                            key=lambda m: (m["date"], m["title"])),
    }
    with open(os.path.join(OUT_DIR, "results.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    slim = [{"t": e["title"], "d": (e["desc"] + " " + e.get("detail", "")[:300]).strip()[:500],
             "s": e.get("start"), "dt": e["date"], "st": e.get("station"), "b": e.get("band", "地上波"), "u": e["url"]} for e in epg]
    with open(os.path.join(OUT_DIR, "epg.json"), "w", encoding="utf-8") as f:
        json.dump({"updated_at": NOW.isoformat(), "programs": slim}, f, ensure_ascii=False)
    log(f"items={len(items)} epg={len(epg)}")


if __name__ == "__main__":
    main()
