#!/usr/bin/env python3
"""Market alerts: hourly report, news alerts, calendar warnings, sharp-move alerts.

Runs every 15 minutes (see market.yml). Sends notifications through ntfy.sh.
Uses only the Python standard library.
"""
import email.utils
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------------- SETTINGS (safe to edit) ----------------
MY_TZ = ZoneInfo("America/Los_Angeles")
QUIET_HOURS = []          # local hours with no hourly report, e.g. [22, 23, 0, 1, 2, 3, 4]
SHARP_MOVE_PCT = 0.5      # alert if Nasdaq futures move this much in about 15-30 minutes
NEWS_MAX_AGE_MIN = 90     # ignore headlines older than this

QUOTES = [
    ("MNQ (Nasdaq)", "MNQ=F"), ("ES (S&P)", "ES=F"), ("YM (Dow)", "YM=F"),
    ("VIX (fear)", "^VIX"), ("10Y yield", "^TNX"),
    ("Bitcoin", "BTC-USD"), ("Ethereum", "ETH-USD"),
]
BIG_TECH = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "AVGO", "TSLA"]

FEEDS = {
    "Fed": "https://www.federalreserve.gov/feeds/press_all.xml",
    "CNBC": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "MarketWatch": "https://feeds.content.dowjones.io/public/rss/mw_bulletins",
    "Yahoo": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NQ=F&region=US&lang=en-US",
}
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

KEYWORDS = [
    r"fed", r"fomc", r"powell", r"federal reserve", r"rate (cut|hike|decision)s?",
    r"interest rates?", r"inflation", r"cpi", r"ppi", r"pce", r"jobs report",
    r"payrolls", r"jobless", r"unemployment", r"gdp", r"recession", r"retail sales",
    r"tariffs?", r"trade war", r"sanctions?", r"export (controls?|curbs?|ban)",
    r"government shutdown", r"debt ceiling", r"treasury yields?", r"downgrade",
    r"war", r"missiles?", r"invasion", r"attacks?", r"opec", r"oil prices?",
    r"nasdaq", r"futures", r"sell-?off", r"plunge[sd]?", r"surge[sd]?", r"halt(ed|s)?",
    r"nvidia", r"apple", r"microsoft", r"amazon", r"google", r"alphabet", r"meta",
    r"broadcom", r"tesla", r"semiconductors?", r"chips?", r"ai",
    r"bitcoin", r"crypto",
]
KEYWORD_RE = re.compile(r"\b(" + "|".join(KEYWORDS) + r")\b", re.IGNORECASE)
# ---------------------------------------------------------

STATE_FILE = "state.json"
AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"
errors = []


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def get_quote(symbol):
    """Price, change since previous close, change over 1 hour and 20 minutes."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?interval=5m&range=1d")
    try:
        res = json.loads(fetch(url))["chart"]["result"][0]
        meta = res["meta"]
        price = meta["regularMarketPrice"]
        prev = meta.get("previousClose") or meta.get("chartPreviousClose")
        closes = res["indicators"]["quote"][0].get("close", [])
        bars = [(t, c) for t, c in zip(res.get("timestamp", []), closes) if c is not None]
        last_time = meta.get("regularMarketTime") or (bars[-1][0] if bars else 0)

        def change_over(minutes):
            target = last_time - minutes * 60
            older = [c for t, c in bars if t <= target and t >= target - 900]
            return (price / older[-1] - 1) * 100 if older else None

        return {
            "price": price,
            "day": (price / prev - 1) * 100 if prev else None,
            "hour": change_over(60),
            "recent": change_over(20),
            "time": last_time,
        }
    except Exception as e:
        errors.append(f"{symbol}: {e}")
        return None


def parse_feed(raw, source):
    items = []
    for item in ET.fromstring(raw).iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        try:
            when = email.utils.parsedate_to_datetime(item.findtext("pubDate"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if title:
            items.append({"title": title, "link": link, "when": when, "source": source})
    return items


def new_headlines(state, now):
    seen = state.setdefault("seen", {})
    found = []
    for source, url in FEEDS.items():
        try:
            items = parse_feed(fetch(url), source)
        except Exception as e:
            errors.append(f"{source} news: {e}")
            continue
        for it in items:
            key = re.sub(r"\W+", "", it["title"].lower())[:80]
            age = now - it["when"]
            if key in seen or age > timedelta(minutes=NEWS_MAX_AGE_MIN):
                continue
            # Every Fed release matters; other sources must match a keyword.
            if source == "Fed" or KEYWORD_RE.search(it["title"]):
                seen[key] = now.isoformat()
                found.append(it)
    cutoff = (now - timedelta(days=2)).isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v > cutoff}
    return sorted(found, key=lambda i: i["when"], reverse=True)


def calendar_events(state, now):
    """High-impact US events this week. Re-downloaded at most once an hour."""
    cache = state.get("calendar", {})
    if now.timestamp() - cache.get("fetched", 0) > 3600:
        try:
            data = json.loads(fetch(CALENDAR_URL))
            events = [{"title": e["title"], "date": e["date"], "forecast": e.get("forecast", ""),
                       "previous": e.get("previous", "")}
                      for e in data if e.get("country") == "USD" and e.get("impact") == "High"]
            cache = {"fetched": now.timestamp(), "events": events}
            state["calendar"] = cache
        except Exception as e:
            errors.append(f"calendar: {e}")
    return [dict(e, when=datetime.fromisoformat(e["date"])) for e in cache.get("events", [])]


def clock(dt):
    return dt.astimezone(MY_TZ).strftime("%I:%M %p").lstrip("0")


def describe(e):
    extra = []
    if e["forecast"]:
        extra.append(f"forecast {e['forecast']}")
    if e["previous"]:
        extra.append(f"previous {e['previous']}")
    return f"{clock(e['when'])} {e['title']}" + (f" ({', '.join(extra)})" if extra else "")


def futures_open(now):
    ny = now.astimezone(ZoneInfo("America/New_York"))
    day, hour = ny.weekday(), ny.hour      # Monday = 0
    if day == 5 or (day == 6 and hour < 18) or (day == 4 and hour >= 17):
        return False
    return hour != 17


def pct(value):
    return "n/a" if value is None else f"{value:+.2f}%"


def build_report(quotes, events, now):
    lines = []
    if not futures_open(now):
        lines.append("Futures are CLOSED. Last prices shown.")
    for name, symbol in QUOTES:
        q = quotes.get(symbol)
        if not q:
            lines.append(f"{name}: unavailable")
            continue
        line = f"{name}: {q['price']:,.2f}  {pct(q['day'])}"
        if q["hour"] is not None and now.timestamp() - q["time"] < 1800:
            line += f"  (1h {pct(q['hour'])})"
        elif now.timestamp() - q["time"] >= 1800:
            line += f"  (as of {clock(datetime.fromtimestamp(q['time'], timezone.utc))})"
        lines.append(line)

    movers = []
    for symbol in BIG_TECH:
        q = get_quote(symbol)
        if q and q["day"] is not None and now.timestamp() - q["time"] < 1800:
            movers.append((symbol, q["day"]))
    if movers:
        movers.sort(key=lambda m: abs(m[1]), reverse=True)
        lines.append("Big tech movers: " + ", ".join(f"{s} {pct(d)}" for s, d in movers[:3]))

    today = now.astimezone(MY_TZ).date()
    upcoming = [e for e in events if e["when"] > now and e["when"].astimezone(MY_TZ).date() == today]
    if upcoming:
        lines.append("Still to come today:")
        lines += ["- " + describe(e) for e in sorted(upcoming, key=lambda e: e["when"])]

    nq = quotes.get("MNQ=F")
    title = f"Market {clock(now)}"
    if nq and nq["day"] is not None:
        title += f" | Nasdaq futures {pct(nq['day'])}"
    return title, "\n".join(lines)


def send(title, body, priority=3, link=None):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print(f"--- {title} (priority {priority})\n{body}\n")
        return True
    payload = {"topic": topic, "title": title, "message": body[:3500], "priority": priority}
    if link:
        payload["click"] = link
    try:
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
        return True
    except Exception as e:
        print(f"Notification failed: {e}", file=sys.stderr)
        return False


def run(now, force_report=False):
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    sent_ok = True

    quotes = {symbol: get_quote(symbol) for _, symbol in QUOTES}

    # 1. Sharp Nasdaq move (at most once an hour)
    nq = quotes.get("MNQ=F")
    if (nq and nq["recent"] is not None and abs(nq["recent"]) >= SHARP_MOVE_PCT
            and now.timestamp() - nq["time"] < 1800
            and now.timestamp() - state.get("last_move_alert", 0) > 3600):
        direction = "UP" if nq["recent"] > 0 else "DOWN"
        sent_ok &= send(f"SHARP MOVE {direction}: MNQ {pct(nq['recent'])}",
                        f"MNQ {nq['price']:,.2f}, {pct(nq['day'])} on the day.", 5)
        state["last_move_alert"] = now.timestamp()

    # 2. High-impact events starting soon
    events = calendar_events(state, now)
    warned = state.setdefault("warned", [])
    soon = [e for e in events
            if timedelta(0) < e["when"] - now <= timedelta(minutes=40)
            and e["date"] + e["title"] not in warned]
    if soon:
        sent_ok &= send("HIGH IMPACT soon", "\n".join(describe(e) for e in soon), 5)
        warned += [e["date"] + e["title"] for e in soon]
        state["warned"] = warned[-50:]

    # 3. News
    news = new_headlines(state, now)
    if news:
        body = "\n\n".join(f"[{n['source']}] {n['title']}" for n in news[:6])
        sent_ok &= send(f"Market news ({len(news[:6])})", body, 4, news[0]["link"])

    # 4. Hourly report: first run of each hour
    hour_key = now.astimezone(MY_TZ).strftime("%Y-%m-%d %H")
    due = state.get("last_report") != hour_key and now.astimezone(MY_TZ).hour not in QUIET_HOURS
    if due or force_report:
        title, body = build_report(quotes, events, now)
        if errors:
            body += f"\n({len(errors)} data source(s) failed this run)"
        if send(title, body):
            state["last_report"] = hour_key
        else:
            sent_ok = False

    with open(STATE_FILE, "w") as f:
        json.dump(state, f)
    for e in errors:
        print("WARNING:", e, file=sys.stderr)
    # A failed run makes GitHub email you, so problems don't go unnoticed.
    return 0 if sent_ok and any(quotes.values()) else 1


if __name__ == "__main__":
    sys.exit(run(datetime.now(timezone.utc), force_report=os.environ.get("FORCE_REPORT") == "true"))
