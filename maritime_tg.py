#!/usr/bin/env python3
"""
Dubai Maritime City -> Telegram transaction notifier.

Source: Dubai Land Department (DLD) official open data - the same registry
data Bayut, Property Finder & co. show on their "transactions" pages.
Endpoint: https://gateway.dubailand.gov.ae/open-data/transactions

Polls DLD every N minutes, keeps only Dubai Maritime City deals (DLD uses two
area names for it: "DUBAI MARITIME CITY" and "Madinat Dubai Almelaheyah"),
and sends one Telegram message per new transaction (sales, off-plan sales,
mortgages, gifts). Already-sent deals are remembered in state.json.

Standard library only - no pip install needed.

Usage:
  python3 maritime_tg.py --once           # one poll, then exit (good for cron)
  python3 maritime_tg.py                  # loop forever (default every 5 min)
  python3 maritime_tg.py --dry-run --once # print instead of sending
  python3 maritime_tg.py --backfill 3     # also send deals from the last 3 days on first run

Config (env vars or a .env file next to this script):
  TG_BOT_TOKEN   token from @BotFather
  TG_CHAT_ID     your user id, group id (-100...) or @channelname
  POLL_MINUTES   optional, default 5
  LOOKBACK_DAYS  optional, default 3 (DLD sometimes publishes deals late)
  GROUPS         optional, comma list of Sales,Mortgage,Gifts (default all)
  MIN_PRICE      optional, ignore deals below this AED value (default 0)
"""
import argparse
import datetime as dt
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
DLD_URL = "https://gateway.dubailand.gov.ae/open-data/transactions"
AREA_NAMES = {"DUBAI MARITIME CITY", "MADINAT DUBAI ALMELAHEYAH"}
DUBAI_TZ = dt.timezone(dt.timedelta(hours=4))
PAGE_SIZE = 1000
SQM_TO_SQFT = 10.7639
AED_PER_USD = 3.6725  # AED is pegged to the dollar
HISTORY_FILE = os.path.join(HERE, "docs", "deals.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"


# ---------------------------------------------------------------- config
def load_env():
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def log(msg):
    ts = dt.datetime.now(DUBAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print("[%s] %s" % (ts, msg), flush=True)


# ---------------------------------------------------------------- DLD
def http_json(url, payload=None, headers=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_dld(days):
    """All DLD transactions registered in the last `days` days (all areas)."""
    today = dt.datetime.now(DUBAI_TZ).date()
    return fetch_dld_range(today - dt.timedelta(days=days), today)


def fetch_dld_range(start, today):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://dubailand.gov.ae",
        "Referer": "https://dubailand.gov.ae/",
        "User-Agent": UA,
    }
    rows, skip = [], 0
    while True:
        payload = {
            "P_FROM_DATE": start.strftime("%m/%d/%Y"),
            "P_TO_DATE": today.strftime("%m/%d/%Y"),
            "P_GROUP_ID": "", "P_IS_OFFPLAN": "", "P_IS_FREE_HOLD": "",
            "P_AREA_ID": "", "P_USAGE_ID": "", "P_PROP_TYPE_ID": "",
            "P_TAKE": str(PAGE_SIZE), "P_SKIP": str(skip),
            "P_SORT": "TRANSACTION_NUMBER_DESC",
        }
        for attempt in range(4):
            try:
                body = http_json(DLD_URL, payload, headers)
                break
            except (urllib.error.URLError, OSError, ValueError) as e:
                if attempt == 3:
                    raise
                log("DLD request failed (%s), retrying..." % e)
                time.sleep(5 * (attempt + 1))
        page = (body.get("response") or {}).get("result") or []
        rows.extend(page)
        total = page[0].get("TOTAL", 0) if page else 0
        skip += PAGE_SIZE
        if not page or skip >= total:
            return rows


def is_maritime(r):
    return (r.get("AREA_EN") or "").strip().upper() in AREA_NAMES


def tx_key(r):
    # TRANSACTION_NUMBER alone is not unique (e.g. lease-to-own has a Sales
    # and a Mortgage row with the same number).
    return "|".join(str(r.get(k) or "") for k in ("TRANSACTION_NUMBER", "GROUP_EN", "PROCEDURE_EN"))


# ---------------------------------------------------------------- formatting
def fmt_aed(v):
    try:
        v = float(v)
        return "AED {:,.0f} (${:,.0f})".format(v, v / AED_PER_USD)
    except (TypeError, ValueError):
        return "n/a"


def format_msg(r):
    e = lambda s: html.escape(str(s)) if s not in (None, "") else "-"
    group = r.get("GROUP_EN") or ""
    icon = {"Sales": "🏠", "Mortgage": "🏦", "Gifts": "🎁"}.get(group, "📄")
    value = r.get("TRANS_VALUE")
    sqm = r.get("ACTUAL_AREA") or r.get("PROCEDURE_AREA")
    size_line, psf_line = "-", ""
    try:
        sqm = float(sqm)
        sqft = sqm * SQM_TO_SQFT
        size_line = "{:,.0f} sqft ({:,.1f} m²)".format(sqft, sqm)
        if value and sqft:
            psf = float(value) / sqft
            psf_line = "\n💲 <b>{:,.0f} AED/sqft</b> (${:,.0f}/sqft)".format(psf, psf / AED_PER_USD)
    except (TypeError, ValueError):
        pass

    prop = " ".join(x for x in [r.get("ROOMS_EN") if r.get("ROOMS_EN") not in ("NA", None) else "",
                                r.get("PROP_SB_TYPE_EN") or r.get("PROP_TYPE_EN") or ""] if x)
    when = (r.get("INSTANCE_DATE") or "").replace("T", " ")[:16]

    lines = [
        "%s <b>%s</b> · %s" % (icon, e(r.get("PROCEDURE_EN")), e(r.get("IS_OFFPLAN_EN"))),
        "📍 <b>%s</b>" % e(r.get("PROJECT_EN") or r.get("MASTER_PROJECT_EN")),
        "🏙 Dubai Maritime City",
        "🛏 %s" % e(prop),
        "📐 %s" % e(size_line),
        "💰 <b>%s</b>%s" % (fmt_aed(value), psf_line),
    ]
    if r.get("PARKING"):
        lines.append("🚗 Parking: %s" % e(r.get("PARKING")))
    lines.append("🕒 %s (Dubai)" % e(when))
    lines.append("🔖 <code>%s</code>" % e(r.get("TRANSACTION_NUMBER")))
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram
def tg_send(token, chat_id, text):
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = {}
            try:
                body = json.loads(e.read().decode())
            except ValueError:
                pass
            retry = (body.get("parameters") or {}).get("retry_after")
            if e.code == 429 and retry:
                log("Telegram rate limit, sleeping %ss" % retry)
                time.sleep(int(retry) + 1)
                continue
            raise RuntimeError("Telegram error %s: %s" % (e.code, body.get("description", body)))
        except (urllib.error.URLError, OSError) as e:
            log("Telegram network error (%s), retrying..." % e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("Telegram: giving up after retries")


# ---------------------------------------------------------------- state
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return None


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- history (dashboard data)
def compact(r):
    def num(x):
        try:
            return round(float(x), 2)
        except (TypeError, ValueError):
            return None
    return {
        "k": tx_key(r),
        "n": r.get("TRANSACTION_NUMBER"),
        "d": (r.get("INSTANCE_DATE") or "")[:16],
        "g": r.get("GROUP_EN"),
        "p": r.get("PROCEDURE_EN"),
        "o": r.get("IS_OFFPLAN_EN"),
        "proj": r.get("PROJECT_EN") or r.get("MASTER_PROJECT_EN"),
        "rooms": r.get("ROOMS_EN"),
        "type": r.get("PROP_SB_TYPE_EN") or r.get("PROP_TYPE_EN"),
        "sqm": num(r.get("ACTUAL_AREA") or r.get("PROCEDURE_AREA")),
        "aed": num(r.get("TRANS_VALUE")),
    }


def update_history(rows):
    """Merge Maritime City deals into docs/deals.json (read by the dashboard)."""
    hist = {}
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE) as f:
            old_deals = json.load(f)["deals"]
            hist = {d["k"]: d for d in old_deals}
    else:
        old_deals = []
    before = len(hist)
    for r in rows:
        if is_maritime(r):
            hist[tx_key(r)] = compact(r)
    deals = sorted(hist.values(), key=lambda d: d["d"], reverse=True)
    if os.path.exists(HISTORY_FILE) and deals == old_deals:
        return 0  # nothing changed: don't touch the file (avoids a site rebuild)
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    out = {"updated": dt.datetime.now(DUBAI_TZ).strftime("%Y-%m-%d %H:%M"),
           "aed_per_usd": AED_PER_USD, "deals": deals}
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, separators=(",", ":"), ensure_ascii=False)
    os.replace(tmp, HISTORY_FILE)
    return len(hist) - before


def build_history(days):
    """One-off: load the last `days` days of DLD data, a month at a time."""
    today = dt.datetime.now(DUBAI_TZ).date()
    end = today
    while end > today - dt.timedelta(days=days):
        start = max(end - dt.timedelta(days=30), today - dt.timedelta(days=days))
        rows = fetch_dld_range(start, end)
        added = update_history(rows)
        log("History %s..%s: %d rows, +%d Maritime deals" % (start, end, len(rows), added))
        end = start - dt.timedelta(days=1)


# ---------------------------------------------------------------- main loop
def poll(args, cfg):
    state = load_state()
    first_run = state is None
    if first_run:
        state = {"seen": {}}
    seen = state["seen"]

    lookback = max(cfg["lookback"], args.backfill if first_run else 0)
    rows = fetch_dld(lookback)
    if not args.dry_run:
        update_history(rows)
    deals = [r for r in rows if is_maritime(r)]
    if cfg["groups"]:
        deals = [r for r in deals if (r.get("GROUP_EN") or "").lower() in cfg["groups"]]
    deals = [r for r in deals if float(r.get("TRANS_VALUE") or 0) >= cfg["min_price"]]
    deals.sort(key=lambda r: r.get("INSTANCE_DATE") or "")  # oldest first

    new = [r for r in deals if tx_key(r) not in seen]
    log("DLD: %d rows in last %d days, %d Maritime City, %d new" % (len(rows), lookback, len(deals), len(new)))

    if first_run and not args.backfill:
        # Don't flood the chat on first start: just remember what exists now.
        for r in new:
            seen[tx_key(r)] = r.get("INSTANCE_DATE")
        log("First run: marked %d existing deals as seen (use --backfill N to send them)." % len(new))
        new = []
    elif first_run:
        # --backfill N: send only deals from the last N days, mark older ones seen.
        since = (dt.datetime.now(DUBAI_TZ).date() - dt.timedelta(days=args.backfill - 1)).isoformat()
        for r in new:
            if (r.get("INSTANCE_DATE") or "") < since:
                seen[tx_key(r)] = r.get("INSTANCE_DATE")
        new = [r for r in new if (r.get("INSTANCE_DATE") or "") >= since]

    for r in new:
        text = format_msg(r)
        if args.dry_run:
            print("-" * 40 + "\n" + text)
        else:
            tg_send(cfg["token"], cfg["chat_id"], text)
            time.sleep(3.1)  # stay under Telegram's ~20 msgs/min limit for groups
        seen[tx_key(r)] = r.get("INSTANCE_DATE")
        if not args.dry_run:
            save_state(state)  # save after each send so a crash never re-sends

    # forget keys older than 60 days so the file stays small
    cutoff = (dt.datetime.now(DUBAI_TZ) - dt.timedelta(days=60)).strftime("%Y-%m-%d")
    state["seen"] = {k: v for k, v in seen.items() if (v or "9999") >= cutoff}
    if not args.dry_run:
        save_state(state)
    return len(new)


def main():
    load_env()
    p = argparse.ArgumentParser(description="Dubai Maritime City DLD transactions -> Telegram")
    p.add_argument("--once", action="store_true", help="poll once and exit")
    p.add_argument("--dry-run", action="store_true", help="print messages, don't send or save state")
    p.add_argument("--backfill", type=int, default=0, metavar="DAYS",
                   help="on first run, send deals from the last DAYS days instead of skipping them")
    p.add_argument("--build-history", type=int, default=0, metavar="DAYS",
                   help="fill docs/deals.json with the last DAYS days of deals, then exit")
    args = p.parse_args()
    if args.build_history:
        build_history(args.build_history)
        return

    cfg = {
        "token": os.environ.get("TG_BOT_TOKEN", ""),
        "chat_id": os.environ.get("TG_CHAT_ID", ""),
        "interval": float(os.environ.get("POLL_MINUTES", "5")),
        "lookback": int(os.environ.get("LOOKBACK_DAYS", "3")),
        "groups": {g.strip().lower() for g in os.environ.get("GROUPS", "").split(",") if g.strip()},
        "min_price": float(os.environ.get("MIN_PRICE", "0")),
    }
    if not args.dry_run and not (cfg["token"] and cfg["chat_id"]):
        sys.exit("Set TG_BOT_TOKEN and TG_CHAT_ID (env or .env file), or use --dry-run.")

    while True:
        try:
            poll(args, cfg)
        except Exception as e:  # keep the loop alive on transient errors
            log("ERROR: %s" % e)
            if args.once:
                sys.exit(1)
        if args.once:
            return
        time.sleep(cfg["interval"] * 60)


if __name__ == "__main__":
    main()
