#!/usr/bin/env python3
"""
Postira Sales Agent: find -> analyze -> pitch -> find form -> submit -> log.

Setup (once):
    pip install requests beautifulsoup4 playwright
    playwright install chromium

Run:
    python postira_agent.py                 # dry run: does everything except submit
    python postira_agent.py --send          # submits pitches for real
    python postira_agent.py --send --cap 10 --city Dallas --state Texas

Results are saved to leads.json after every step.
"""
import argparse, json, os, random, re, time
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
import requests
from bs4 import BeautifulSoup

# ---------- EDIT THESE ----------
CFG = dict(
    city=os.environ.get("CITY","Austin"), state=os.environ.get("STATE","Texas"),   # US only
    categories=["restaurant", "cafe", "hotel", "clothes", "realestate", "salon"],
    sender_name=os.environ.get("SENDER_NAME","Your Name"),
    company="Postira",
    reply_email=os.environ.get("REPLY_EMAIL","you@postira.com"),   # a real inbox you read
    website=os.environ.get("WEBSITE","https://postira.com"),
    address=os.environ.get("ADDRESS","Your mailing address, City, ST 00000"),
    daily_cap=int(os.environ.get("DAILY_CAP","20")),
    min_score=35,                               # only pitch businesses scoring this or higher
    pause=(30, 90),                             # seconds between submissions
)
# --------------------------------

CATS = {"restaurant": ("amenity", "restaurant", "restaurant"), "cafe": ("amenity", "cafe", "cafe"),
        "hotel": ("tourism", "hotel", "hotel"), "clothes": ("shop", "clothes", "fashion store"),
        "realestate": ("office", "estate_agent", "real estate agency"), "salon": ("shop", "hairdresser", "salon")}
DEMO = {"restaurant": "a short reel of your signature dish with caption and hashtags, made from one menu photo",
        "cafe": "a week of latte-art and pastry posts made from three photos",
        "hotel": "a seasonal stay promotion with room photos and a booking call to action",
        "clothes": "a new-arrivals post series built from your product photos",
        "realestate": "a listing spotlight and just-sold announcement from your listing photos",
        "salon": "before-and-after style posts with a booking reminder"}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]
UA = {"User-Agent": "PostiraOutreach/1.0 (+https://postira.com; contact: see reply email)"}
LEADS, OPTOUT = Path("leads.json"), Path("optout.txt")   # optout.txt: one domain per line, never contacted

DB = os.environ.get("DATABASE_URL")   # on Render: leads are kept in a database so they survive between runs
def _cur():
    import psycopg2
    c = psycopg2.connect(DB); c.autocommit = True
    cur = c.cursor(); cur.execute("create table if not exists kv(k text primary key, v text)")
    return cur
def load():
    if DB:
        cur = _cur(); cur.execute("select v from kv where k='leads'"); r = cur.fetchone()
        return json.loads(r[0]) if r else []
    return json.loads(LEADS.read_text()) if LEADS.exists() else []
def save(leads):
    if DB:
        _cur().execute("insert into kv values('leads', %s) on conflict (k) do update set v = excluded.v", (json.dumps(leads),))
    else:
        LEADS.write_text(json.dumps(leads, indent=2))
def domain(u):
    return urlparse(u).netloc.lower().removeprefix("www.")

def discover(city, state, cat):
    k, v, _ = CATS[cat]
    q = f'''[out:json][timeout:90];
area["name"="{state}"]["admin_level"="4"]->.s;
area["name"="{city}"]["boundary"="administrative"](area.s)->.a;
nwr["{k}"="{v}"]["website"](area.a);
out tags 200;'''
    data = None
    for attempt in range(6):
        url = OVERPASS[attempt % len(OVERPASS)]
        try:
            r = requests.post(url, data={"data": q}, headers=UA, timeout=120)
            r.raise_for_status(); data = r.json(); break
        except Exception as e:
            print("  overpass retry:", url.split("/")[2], str(e)[:60]); time.sleep(10 * (attempt + 1))
    if data is None:
        raise RuntimeError("all Overpass servers busy, try again later")
    out = []
    for e in data.get("elements", []):
        t = e.get("tags", {})
        if not t.get("name") or t.get("brand"):      # skip chains
            continue
        site = t["website"] if t["website"].startswith("http") else "http://" + t["website"]
        out.append(dict(name=t["name"], cat=cat, city=city, state=state, site=site, status="found",
                        ig=bool(t.get("contact:instagram")), fb=bool(t.get("contact:facebook"))))
    return out

CAT_QUERY = {"restaurant": "restaurants", "cafe": "cafes", "hotel": "hotels", "clothes": "clothing stores",
             "realestate": "real estate agencies", "salon": "hair salons"}

CHAINS = ["tjmaxx", "bloomingdales", "eataly", "freepeople", "everlane", "uniqlo", "gu-global", "carhartt", "hilton", "marriott",
          "hyatt", "ihg.com", "wyndham", "choicehotels", "bestwestern", "starbucks", "dunkin", "mcdonalds", "blankstreet", "sephora",
          "zara.com", "hm.com", "nike.com", "adidas", "macys", "walmart", "cvs.com", "walgreens", "ralphlauren", "cos.com", "kith.com", "ragbone", "tatte"]

def discover_apify(city, state, cat):
    """Google Maps data bought through Apify (needs APIFY_TOKEN)."""
    actor = os.environ.get("APIFY_ACTOR", "compass~crawler-google-places")
    body = {"searchStringsArray": [CAT_QUERY[cat]], "locationQuery": f"{city.removeprefix('City of ')}, {state}, USA",
            "maxCrawledPlacesPerSearch": int(os.environ.get("APIFY_LIMIT") or "50"), "language": "en"}
    r = requests.post(f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items",
                      params={"token": os.environ["APIFY_TOKEN"]}, json=body, timeout=320)
    r.raise_for_status()
    rows = [p for p in r.json() if p.get("title") and p.get("website") and not p.get("permanentlyClosed")]
    def site_of(p):
        w = p["website"]; return w if w.startswith("http") else "http://" + w
    count = {}
    for p in rows:
        count[domain(site_of(p))] = count.get(domain(site_of(p)), 0) + 1
    return [dict(name=p["title"], cat=cat, city=city, state=state, site=site_of(p), status="found", ig=False, fb=False)
            for p in rows if count[domain(site_of(p))] < 3 and not any(c in domain(site_of(p)) for c in CHAINS)]     # same site 3+ times = chain, skipped

def get(url):
    try:
        r = requests.get(url, headers=UA, timeout=12)
        return r, BeautifulSoup(r.text, "html.parser")
    except Exception:
        return None, None

def allowed(url):
    try:
        rp = RobotFileParser(urljoin(url, "/robots.txt")); rp.read()
        return rp.can_fetch(UA["User-Agent"], url)
    except Exception:
        return True

def analyze(b):
    r, soup = get(b["site"])
    if not r:
        b["status"], b["score"] = "unreachable", 0
        return
    html = r.text.lower()
    b["ig"] = b["ig"] or "instagram.com/" in html
    b["fb"] = b["fb"] or "facebook.com/" in html
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)[^0-9]{0,25}((?:19|20)\d\d)", html)]
    score = 0
    score += 20 if not r.url.startswith("https") else 0
    score += 25 if not soup.find("meta", attrs={"name": "viewport"}) else 0   # not mobile-friendly
    score += 20 if years and max(years) < date.today().year - 1 else 0         # stale footer year
    score += 15 if not (b["ig"] or "instagram.com/" in html) else 0
    score += 10 if not (b["fb"] or "facebook.com/" in html) else 0
    score += 15 if "instagram.com/" not in html and "facebook.com/" not in html else 0
    b["score"], b["status"] = min(score, 100), "analyzed"

def find_form(b):
    r, soup = get(b["site"])
    if not soup:
        return
    pages = [b["site"]]
    for a in soup.find_all("a", href=True):
        if "contact" in a["href"].lower() or "contact" in a.get_text().lower():
            pages.append(urljoin(r.url, a["href"]))
            break
    for p in pages:
        if domain(p) != domain(b["site"]) or not allowed(p):
            continue
        rr, s = get(p)
        for f in (s.find_all("form") if s else []):
            if f.find("textarea"):
                b["form_url"] = p
                b["captcha"] = bool(re.search(r"recaptcha|hcaptcha|turnstile", str(f) + rr.text, re.I))
                b["status"] = "captcha" if b["captcha"] else "form_found"
                return
    b["status"] = "no_form"

def pitch(b):
    gap = "could post more consistently" if b["ig"] or b["fb"] else "doesn't appear to have active social accounts yet"
    return f"""Hi {b['name']} team,

I'm {CFG['sender_name']} from {CFG['company']}. I'm contacting you openly as {CFG['company']}, not as a customer.

{CFG['company']} creates social media content for local businesses without weekly filming. I came across {b['name']} in {b['city'].removeprefix('City of ')}, {b['state'][:2] if len(b['state'])==2 else b['state']} and noticed it {gap}. Steady content helps nearby customers find a {CATS[b['cat']][2]} like yours.

For example, we could make {DEMO[b['cat']]}. We're happy to prepare a free sample from your own photos so you can judge it yourself.

If you're interested, reply to {CFG['reply_email']} or visit {CFG['website']}.

{CFG['sender_name']}, {CFG['company']}
{CFG['address']}
Not interested? Reply "no thanks" and we won't contact you again."""

def submit(page, b, msg):
    page.goto(b["form_url"], timeout=30000)
    form = next((f for f in page.query_selector_all("form") if f.query_selector("textarea") and f.is_visible()), None)
    if not form:
        return "no_form"
    def fill(sels, val):
        for s in sels:
            el = form.query_selector(s)
            if el and el.is_visible():
                el.fill(val); return
    fill(["input[autocomplete=name]", "input[name*=name i]", "input[placeholder*=name i]"], f"{CFG['sender_name']} ({CFG['company']})")
    fill(["input[type=email]", "input[name*=email i]"], CFG["reply_email"])
    fill(["input[name*=subject i]", "input[placeholder*=subject i]"], f"Social media content for {b['name']} (from {CFG['company']})")
    fill(["input[name*=company i]", "input[name*=business i]"], CFG["company"])
    form.query_selector("textarea").fill(msg)
    btn = form.query_selector("button[type=submit], input[type=submit], button:not([type])")
    if not btn:
        return "no_button"
    btn.click(); page.wait_for_timeout(5000)
    body = page.inner_text("body").lower()
    return "submitted" if any(w in body for w in ["thank", "received", "success", "message has been sent", "be in touch"]) else "unconfirmed"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true", default=os.environ.get("SEND", "").strip().lower() in ("1", "yes", "true"), help="actually submit (default is dry run)")
    ap.add_argument("--cap", type=int, default=CFG["daily_cap"])
    ap.add_argument("--city", default=CFG["city"]); ap.add_argument("--state", default=CFG["state"])
    a = ap.parse_args()
    print("Searching", a.city, a.state, "| send =", a.send, "| cap =", a.cap)

    leads = load()
    seen = {domain(l["site"]) for l in leads}
    blocked = set(OPTOUT.read_text().split()) if OPTOUT.exists() else set()
    sent_today = sum(1 for l in leads if l.get("sent_on") == str(date.today()))

    for cat in CFG["categories"]:
        found = None
        if os.environ.get("APIFY_TOKEN"):
            try:
                found = discover_apify(a.city, a.state, cat)
            except Exception as e:
                print("apify failed, using OpenStreetMap:", cat, str(e)[:80])
        if found is None:
            try:
                found = discover(a.city, a.state, cat)
            except Exception as e:
                print("discover failed:", cat, e); continue
        for b in found:
            d = domain(b["site"])
            if d in seen or d in blocked:
                continue
            seen.add(d); leads.append(b)
        print(f"{cat}: {len(found)} found"); time.sleep(5)
    save(leads)

    pw = browser = page = None
    if a.send:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start(); browser = pw.chromium.launch(headless=True); page = browser.new_page()

    for b in leads:
        if b["status"] == "found":
            analyze(b); save(leads); print("analyzed", b["name"], b.get("score"))
        if b["status"] == "analyzed" and b["score"] >= CFG["min_score"]:
            find_form(b); save(leads); print("form:", b["name"], b["status"])
        if b["status"] in ("form_found", "ready_dry_run"):
            b["pitch"] = pitch(b)
            print("--- PITCH for", b["name"], "|", b["form_url"], "\n" + b["pitch"] + "\n---")
            if not a.send:
                b["status"] = "ready_dry_run"; save(leads); continue
            if sent_today >= a.cap:
                print("Daily cap reached."); break
            try:
                b["status"] = submit(page, b, b["pitch"])
            except Exception as e:
                b["status"] = "error"; b["error"] = str(e)[:120]
            if b["status"] in ("submitted", "unconfirmed"):
                b["sent_on"] = str(date.today()); sent_today += 1
            save(leads); print("submit:", b["name"], b["status"])
            time.sleep(random.uniform(*CFG["pause"]))
    if browser:
        browser.close(); pw.stop()

    from collections import Counter
    print(dict(Counter(l["status"] for l in leads)))

if __name__ == "__main__":
    main()
