"""Збирач джерел для ранкової добірки «Накипіло».
Запускається на GitHub кожні 2 години. Читає лише публічні сторінки,
поважає robots.txt, робить паузи між запитами. Результат — гілка `data`:
  items.json     — новини за останні 72 год (з текстом)
  latest.md      — короткий перелік для швидкого перегляду
  prozorro.json  — закупівлі замовників Харківської області за 7 днів, з позначками
  health.json    — які джерела спрацювали під час останнього запуску
"""
import json, os, re, sys, time, urllib.robotparser
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
import requests, feedparser, yaml, trafilatura
from bs4 import BeautifulSoup

UA = "NakypiloDigestBot/1.0 (newsroom monitoring; nakypilo.ua)"
H = {"User-Agent": UA, "Accept-Language": "uk,en;q=0.8"}
PREV, OUT = sys.argv[1], sys.argv[2]
NOW = datetime.now(timezone.utc)
KEEP = timedelta(hours=72)
os.makedirs(OUT, exist_ok=True)

cfg = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "sources.yml"), encoding="utf-8"))
KW = re.compile(r"(?<![\w’'])(?:" + "|".join(cfg["keywords"]) + ")", re.I)

def load(name, default):
    try:
        return json.load(open(os.path.join(PREV, name), encoding="utf-8"))
    except Exception:
        return default

items = {i["url"]: i for i in load("items.json", {"items": []})["items"]}
# прибираємо сторінки-рубрики, що потрапили раніше (URL не відповідає шаблону статті джерела)
_pat = {s["name"]: re.compile(s["pattern"]) for s in cfg["sources"] if s.get("kind") == "list" and s.get("pattern")}
items = {u: i for u, i in items.items() if i.get("source") not in _pat or _pat[i["source"]].search(u)}
state = load("state.json", {})
health = []

_rp = {}
def allowed(url):
    p = urlparse(url); base = f"{p.scheme}://{p.netloc}"
    if base not in _rp:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = requests.get(base + "/robots.txt", headers=H, timeout=15)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except Exception:
            rp.parse([])
        _rp[base] = rp
    try:
        return _rp[base].can_fetch(UA, url)
    except Exception:
        return True

def get(url, **kw):
    time.sleep(0.7)
    return requests.get(url, headers=H, timeout=25, **kw)

def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="minutes") if dt else None

def parse_dt(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone(timedelta(hours=2)))
    except Exception:
        return None

def extract(url):
    """Текст і метадані статті."""
    if not allowed(url):
        return None
    r = get(url)
    if r.status_code != 200:
        return None
    d = trafilatura.bare_extraction(r.text, url=url, with_metadata=True, include_comments=False)
    if not d:
        return None
    d = d if isinstance(d, dict) else d.as_dict()
    soup = BeautifulSoup(r.text, "html.parser")
    pub = None
    for sel in [("meta", {"property": "article:published_time"}), ("meta", {"itemprop": "datePublished"}),
                ("meta", {"name": "pubdate"})]:
        m = soup.find(*sel)
        if m and m.get("content"):
            pub = parse_dt(m["content"]); break
    if not pub:
        t = soup.find("time", attrs={"datetime": True})
        pub = parse_dt(t["datetime"]) if t else None
    if not pub and d.get("date"):
        pub = parse_dt(d["date"])
    return {"title": (d.get("title") or "").strip(), "text": (d.get("text") or "").strip(), "published": iso(pub)}

def add(src, url, title, text, published, extra=None):
    if src.get("filter") and not KW.search(f"{title} {text}"):
        return False
    it = items.get(url, {})
    it.update({"url": url, "source": src["name"], "group": src["group"], "title": title.strip(),
               "text": (text or "")[:6000], "published": published or it.get("published"),
               "first_seen": it.get("first_seen") or iso(NOW)})
    if extra:
        it.update(extra)
    if src.get("keep_days"):
        it["keep_days"] = src["keep_days"]
    items[url] = it
    return True

def do_rss(src):
    r = get(src["url"])
    f = feedparser.parse(r.content)
    n = 0
    for e in f.entries[:60]:
        url = e.get("link")
        if not url:
            continue
        pub = None
        for k in ("published_parsed", "updated_parsed"):
            if e.get(k):
                pub = datetime(*e[k][:6], tzinfo=timezone.utc); break
        if pub and NOW - pub > KEEP:
            continue
        content = ""
        if e.get("content"):
            content = BeautifulSoup(e.content[0].value, "html.parser").get_text(" ", strip=True)
        summary = BeautifulSoup(e.get("summary", ""), "html.parser").get_text(" ", strip=True)
        text = content or summary
        title = e.get("title", "")
        if src.get("filter") and not KW.search(f"{title} {text}"):
            continue
        if url not in items and len(text) < 700:
            try:
                x = extract(url)
                if x and len(x["text"]) > len(text):
                    text = x["text"]
            except Exception:
                pass
        n += add(src, url, title, text, iso(pub))
    return n

def do_list(src):
    r = get(src["url"])
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    pat = re.compile(src.get("pattern", "."))
    host = urlparse(src["url"]).netloc.replace("www.", "")
    links = []
    for a in soup.find_all("a", href=True):
        u = urljoin(src["url"], a["href"]).split("#")[0]
        if host not in urlparse(u).netloc or not pat.search(u):
            continue
        label = a.get_text(" ", strip=True)
        if src.get("title_filter") and not KW.search(label):
            continue
        if u not in [l for l, _ in links]:
            links.append((u, label))
    n = 0
    for u, label in links[:40]:
        if u in items or n >= 15:
            continue
        x = extract(u)
        if not x or len(x["text"]) < 150 or len((x["title"] or label).strip()) < 15:
            continue
        p = parse_dt(x["published"])
        if p and NOW - p > KEEP and not src.get("keep_days"):
            continue
        n += add(src, u, x["title"] or label, x["text"], x["published"])
    return n

def do_telegram(src):
    url = f"https://t.me/s/{src['channel']}"
    r = get(url)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    n = 0
    for m in soup.select("div.tgme_widget_message[data-post]"):
        post = m["data-post"]
        t = m.find("time", attrs={"datetime": True})
        pub = parse_dt(t["datetime"]) if t else None
        if pub and NOW - pub > KEEP:
            continue
        body = m.select_one(".tgme_widget_message_text")
        text = body.get_text("\n", strip=True) if body else ""
        if not text:
            continue
        links = [a["href"] for a in (body.find_all("a", href=True) if body else []) if a["href"].startswith("http")]
        title = text.split("\n")[0][:160]
        n += add(src, f"https://t.me/{post}", title, text, iso(pub), {"links": links[:5]})
    return n

def do_gdelt(src):
    q = requests.utils.quote(src["query"])
    api = f"https://api.gdeltproject.org/api/v2/doc/doc?query={q}%20sourcelang:english&mode=artlist&maxrecords=75&format=json&timespan=1d&sort=datedesc"
    r = get(api)
    for k in range(3):  # GDELT часто відповідає 429 — чекаємо й пробуємо ще
        if r.status_code != 429 and r.text.strip().startswith("{"):
            break
        time.sleep(15 * (k + 1)); r = get(api)
    r.raise_for_status()
    n = 0
    for a in (r.json().get("articles") or []):
        pub = None
        try:
            pub = datetime.strptime(a["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            pass
        n += add({**src, "filter": False}, a["url"], a.get("title", ""), "", iso(pub), {"domain": a.get("domain")})
    return n

# ---------- Prozorro ----------
PZ = "https://public-api.prozorro.gov.ua/api/2.5"
RISK_WORDS = re.compile(r"укритт|захисн.{0,3}споруд|генератор|когенерац|сітк|антидрон|свят|новорічн|ялинк|ілюмінац|озелен|благоустр|асфальт|дорожн|ремонт дор|відновлен|відбудов|бетон", re.I)

def pz_get(url):
    for k in range(5):
        r = requests.get(url, headers=H, timeout=30)
        if r.status_code == 429:
            time.sleep(3 * (k + 1)); continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("Prozorro 429")

def do_prozorro():
    store = {t["tenderID"]: t for t in load("prozorro.json", {"tenders": []})["tenders"]}
    offset = state.get("prozorro_offset") or (NOW - timedelta(hours=26)).timestamp()
    url = f"{PZ}/tenders?offset={offset}&limit=1000&opt_fields=procuringEntity,tenderID"
    cand, pages = [], 0
    while pages < 60:
        j = pz_get(url); pages += 1
        for t in j["data"]:
            reg = ((t.get("procuringEntity") or {}).get("address") or {}).get("region", "")
            tid = t.get("tenderID", "")
            if "Харків" in reg and tid[3:13] >= (NOW - timedelta(days=2)).strftime("%Y-%m-%d"):
                cand.append(t["id"])
        if len(j["data"]) < 1000:
            state["prozorro_offset"] = j["next_page"]["offset"]
            break
        url = j["next_page"]["uri"] if "uri" in j["next_page"] else f"{PZ}/tenders?offset={j['next_page']['offset']}&limit=1000&opt_fields=procuringEntity,tenderID"
        state["prozorro_offset"] = j["next_page"]["offset"]
    fetched = 0
    for tid in dict.fromkeys(cand):
        try:
            t = pz_get(f"{PZ}/tenders/{tid}")["data"]
        except Exception:
            continue
        time.sleep(0.3); fetched += 1
        pe = t.get("procuringEntity", {})
        cpv = ((t.get("items") or [{}])[0].get("classification") or {}).get("id", "")
        awards = [{"supplier": s.get("name"), "edrpou": (s.get("identifier") or {}).get("id"),
                   "amount": (a.get("value") or {}).get("amount"), "status": a.get("status")}
                  for a in t.get("awards", []) for s in a.get("suppliers", [])]
        store[t["tenderID"]] = {
            "tenderID": t["tenderID"], "url": f"https://prozorro.gov.ua/uk/tender/{t['tenderID']}",
            "title": t.get("title", ""), "entity": pe.get("name", ""), "edrpou": (pe.get("identifier") or {}).get("id"),
            "amount": (t.get("value") or {}).get("amount"), "method": t.get("procurementMethodType"),
            "status": t.get("status"), "date": t.get("date") or t.get("dateCreated"), "cpv": cpv,
            "cause": t.get("cause"), "cause_description": (t.get("causeDescription") or "")[:500],
            "tender_end": (t.get("tenderPeriod") or {}).get("endDate"), "awards": awards}
    # залишаємо 7 днів і рахуємо позначки
    cutoff = NOW - timedelta(days=7)
    tenders = [t for t in store.values() if (parse_dt(t["date"]) or NOW) >= cutoff]
    by_key = {}
    for t in tenders:
        by_key.setdefault((t["edrpou"], (t["cpv"] or "")[:5]), []).append(t["tenderID"])
    for t in tenders:
        f = []
        amt = t["amount"] or 0
        if amt >= 1_000_000: f.append("≥1 млн")
        # тепло, газ, вода, електроенергія, пошта — зазвичай монопольні постачальники, не позначаємо
        utility = (t["cpv"] or "")[:4] in ("0932", "0912", "6510", "0931", "6411", "2241")
        if t["method"] in ("negotiation", "negotiation.quick", "reporting") and amt >= 500_000 and not utility: f.append("без конкурсу")
        if t["method"] == "reporting" and 90_000 <= amt < 100_000: f.append("прямий договір під поріг 100 тис.")
        if RISK_WORDS.search(t["title"]): f.append("тема ризику")
        same = [x for x in by_key[(t["edrpou"], (t["cpv"] or "")[:5])] if x != t["tenderID"]]
        if same and amt >= 200_000: f.append("повтор за 7 днів: " + ", ".join(same[:3]))
        t["flags"] = f
    json.dump({"updated": iso(NOW), "tenders": sorted(tenders, key=lambda t: t["date"] or "", reverse=True)},
              open(os.path.join(OUT, "prozorro.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    return fetched


# ---------- Календар: сторінки днів в українській Вікіпедії ----------
MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"]
APOS = "'" * 2

def do_calendar():
    kyiv = timezone(timedelta(hours=2))
    out = []
    for k in range(0, 8):
        d = (NOW.astimezone(kyiv) + timedelta(days=k)).date()
        page = f"{d.day}_{MONTHS[d.month - 1]}"
        url = f"https://uk.wikipedia.org/w/api.php?action=parse&page={requests.utils.quote(page)}&prop=wikitext&format=json&formatversion=2"
        try:
            wt = get(url).json()["parse"]["wikitext"]
        except Exception:
            continue
        top, sub, entries = "", "", []
        for line in wt.splitlines():
            m = re.match(r"^(=+)\s*(.+?)\s*=+\s*$", line)
            if m:
                title = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", m.group(2))
                if len(m.group(1)) == 2:
                    top, sub = title, ""
                else:
                    sub = title
                continue
            if not line.startswith("*"):
                continue
            is_ukr = bool(re.search(r"\{\{UKR\}\}|Україн", line))
            text = re.sub(r"<ref[^>]*?/>|<ref.*?</ref>", "", line.lstrip("* "))
            text = re.sub(r"\{\{(?:прапор|ПрапорТекст|прапорТекст|flag|UNO)[^}]*\}\}", "", text, flags=re.I)
            text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
            text = re.sub(r"\{\{.*?\}\}", "", text)
            text = re.sub(r"<[^>]+>", "", text).replace("&nbsp;", " ").replace(APOS + "'", "").replace(APOS, "")
            text = re.sub(r"\s+", " ", text).strip(" :;")
            if re.search(r"свят|пам.ятн", top, re.I):
                # лише міжнародні дні та українські дати, без релігійних і чужих національних
                if sub.startswith("Міжнародн") or is_ukr:
                    entries.append({"section": "Свята і пам'ятні дні", "text": text[:400]})
            elif top in ("Події", "Народились", "Померли") and KW.search(text):
                entries.append({"section": top, "text": text[:400]})
        out.append({"date": d.isoformat(), "source": f"https://uk.wikipedia.org/wiki/{page}", "entries": entries[:60]})
    json.dump({"updated": iso(NOW), "days": out}, open(os.path.join(OUT, "calendar.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    return sum(len(x["entries"]) for x in out)

# ---------- запуск ----------
for src in cfg["sources"]:
    t0 = time.time()
    try:
        kind = src["kind"]
        if kind != "gdelt":
            u = src.get("url") or f"https://t.me/s/{src.get('channel')}"
            if not allowed(u):
                health.append({"source": src["name"], "ok": False, "error": "robots.txt забороняє"}); continue
        n = {"rss": do_rss, "list": do_list, "telegram": do_telegram, "gdelt": do_gdelt}[kind](src)
        health.append({"source": src["name"], "ok": True, "new": n, "sec": round(time.time() - t0)})
    except Exception as e:
        health.append({"source": src["name"], "ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"})
if NOW.hour < 6 or not os.path.exists(os.path.join(PREV, "calendar.json")):
    try:
        health.append({"source": "Календар (Вікіпедія)", "ok": True, "new": do_calendar()})
    except Exception as e:
        health.append({"source": "Календар (Вікіпедія)", "ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"})
else:
    import shutil
    shutil.copy(os.path.join(PREV, "calendar.json"), os.path.join(OUT, "calendar.json"))
try:
    n = do_prozorro()
    health.append({"source": "Prozorro", "ok": True, "new": n})
except Exception as e:
    health.append({"source": "Prozorro", "ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"})
    old = load("prozorro.json", None)
    if old:
        json.dump(old, open(os.path.join(OUT, "prozorro.json"), "w", encoding="utf-8"), ensure_ascii=False)

def fresh(i):
    p = parse_dt(i.get("published")) or parse_dt(i.get("first_seen")) or NOW
    return NOW - p <= timedelta(days=i.get("keep_days", 0)) or NOW - p <= KEEP
keep = sorted([i for i in items.values() if fresh(i)], key=lambda i: i.get("published") or i["first_seen"], reverse=True)
json.dump({"updated": iso(NOW), "items": keep}, open(os.path.join(OUT, "items.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=0)
# «Тиша»: джерело формально спрацювало, але за 72 год не дало жодного матеріалу
by_src = {}
for i in keep:
    by_src.setdefault(i["source"], []).append(i)
quiet_ok = {s["name"] for s in cfg["sources"] if s.get("quiet_ok")}
for h in health:
    got = by_src.get(h["source"], [])
    if h["source"] in ("Календар (Вікіпедія)", "Prozorro"):
        continue
    h["items_72h"] = len(got)
    h["last_item"] = max((i.get("published") or i["first_seen"] for i in got), default=None)
    h["short_texts"] = sum(1 for i in got if len(i.get("text") or "") < 400)
    if h.get("ok") and not got and h["source"] not in quiet_ok:
        h["warning"] = "мовчить 72 год — перевірте стрічку або фільтр"
    elif got and h["short_texts"] / len(got) > 0.7 and h["source"] and "Telegram" not in h["source"]:
        h["warning"] = "у більшості матеріалів лише анонс — повний текст не витягується"
json.dump(state, open(os.path.join(OUT, "state.json"), "w"))
json.dump({"updated": iso(NOW), "sources": health}, open(os.path.join(OUT, "health.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

kyiv = timezone(timedelta(hours=2))
L = [f"# Зібрано {NOW.astimezone(kyiv):%d.%m.%Y %H:%M} (Київ, UTC+2)", "",
     f"Матеріалів за 72 год: {len(keep)}. Джерела з помилкою: " +
     (", ".join(h["source"] for h in health if not h["ok"]) or "немає"),
     "Попередження: " + ("; ".join(f"{h['source']} — {h['warning']}" for h in health if h.get("warning")) or "немає"), ""]
cur = None
for i in sorted(keep, key=lambda i: (i["group"], i.get("published") or "")):
    if i["group"] != cur:
        cur = i["group"]; L += ["", f"## {cur}"]
    p = parse_dt(i.get("published"))
    L.append(f"- {p.astimezone(kyiv):%d.%m %H:%M} · {i['source']} · [{i['title'][:140]}]({i['url']})" if p
             else f"- ? · {i['source']} · [{i['title'][:140]}]({i['url']})")
open(os.path.join(OUT, "latest.md"), "w", encoding="utf-8").write("\n".join(L) + "\n")
print("\n".join(L[:3]))
