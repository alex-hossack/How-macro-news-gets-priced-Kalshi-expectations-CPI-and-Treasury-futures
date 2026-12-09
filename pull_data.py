"""
pull_data.py - pulls the data the CPI backtest needs. Run this on your own machine.

Outputs (in ./data):
  kalshi_markets.csv   one row per Kalshi CPI month-over-month contract (headline + core), with result
  kalshi_prices.csv    each contract's price at 4:00 pm ET the day before its CPI release
  first_release.csv    real-time (first-release) m/m % change for CPI and core CPI, from ALFRED

Setup:
  pip install requests pandas
  export FRED_API_KEY=...   (free key: https://fred.stlouisfed.org/docs/api/api_key.html)

The Cleveland Fed nowcast history is NOT pulled here. Put it in data/nowcast_history.csv
with columns: target_month (YYYY-MM), asof_date (YYYY-MM-DD), headline_mom, core_mom
(percent, e.g. 0.21). Use the file from your Stage 1 work.

Run:  python pull_data.py              (auto-discovers Kalshi CPI series and prints them)
      python pull_data.py --series KXCPI KXCPICORE   (override discovery)
"""
import argparse
import os
import re
import time
import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
FRED = "https://api.stlouisfed.org/fred"
ET = ZoneInfo("America/New_York")
OUT = "data"
START = "2021-01-01"
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
FALLBACK_SERIES = ["KXCPI", "KXCPICORE", "CPI", "CPICORE"]

S = requests.Session()
S.headers["User-Agent"] = "cpi-backtest/0.1"


def get(url, params=None, tries=4):
    """GET JSON; returns None on 404, retries on 429/5xx."""
    for i in range(tries):
        r = S.get(url, params=params, timeout=30)
        if r.status_code == 404:
            return None
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 * (i + 1))
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return None


def num(d, key):
    """Kalshi returns cents as ints (key) or dollars as strings (key_dollars). Return cents."""
    if not d:
        return None
    if d.get(key) is not None:
        return float(d[key])
    if d.get(key + "_dollars") is not None:
        return float(d[key + "_dollars"]) * 100
    return None


# ---------------------------------------------------------------- Kalshi
def classify(title):
    t = (title or "").lower()
    if "pce" in t or any(w in t for w in ("year", "yoy", "annual", "12-month", "12 month")):
        return None
    if "cpi" not in t and "consumer price" not in t:
        return None
    return "core" if "core" in t else "headline"


def discover_series():
    found = {}
    for params in ({"category": "Economics"}, None):
        js = get(f"{KALSHI}/series", params) or {}
        for s in js.get("series", []):
            kind = classify(s.get("title"))
            if kind:
                found[s["ticker"]] = kind
        if found:
            break
    for t in FALLBACK_SERIES:  # make sure the usual tickers are checked
        if t not in found:
            js = get(f"{KALSHI}/series/{t}")
            if js and js.get("series"):
                kind = classify(js["series"].get("title"))
                if kind:
                    found[t] = kind
    return found


def list_markets(series_ticker):
    rows = {}
    for base in (f"{KALSHI}/markets", f"{KALSHI}/historical/markets"):
        cursor = None
        while True:
            p = {"series_ticker": series_ticker, "limit": 1000}
            if cursor:
                p["cursor"] = cursor
            js = get(base, p)
            if not js:
                break
            for m in js.get("markets", []):
                rows[m["ticker"]] = m
            cursor = js.get("cursor")
            if not cursor:
                break
    return list(rows.values())


def target_month(event_ticker):
    m = re.search(r"-(\d{2})([A-Z]{3})", event_ticker or "")
    if not m or m.group(2) not in MONTHS:
        return None
    return f"{2000 + int(m.group(1))}-{MONTHS[m.group(2)]:02d}"


def price_at(series_ticker, ticker, ts):
    """Hourly candle ending at/just before ts: yes bid, ask, last. Falls back to last trade."""
    out = {"bid": None, "ask": None, "last": None, "src": None}
    for url in (f"{KALSHI}/series/{series_ticker}/markets/{ticker}/candlesticks",
                f"{KALSHI}/historical/markets/{ticker}/candlesticks"):
        js = get(url, {"start_ts": ts - 12 * 3600, "end_ts": ts, "period_interval": 60})
        c = (js or {}).get("candlesticks") or []
        c = [x for x in c if x.get("end_period_ts", 0) <= ts]
        if c:
            x = c[-1]
            out.update(bid=num(x.get("yes_bid"), "close"), ask=num(x.get("yes_ask"), "close"),
                       last=num(x.get("price"), "close"), src="candle")
            if out["last"] is None:  # no trade that hour: last trade in the window
                for y in reversed(c):
                    v = num(y.get("price"), "close")
                    if v is not None:
                        out["last"] = v
                        break
            return out
    js = get(f"{KALSHI}/markets/trades", {"ticker": ticker, "max_ts": ts, "limit": 1})
    tr = (js or {}).get("trades") or []
    if tr:
        out.update(last=num(tr[0], "yes_price"), src="trade")
    return out


# ---------------------------------------------------------------- ALFRED
def first_release(series_id, key):
    vd = get(f"{FRED}/series/vintagedates", {"series_id": series_id, "api_key": key,
                                              "file_type": "json", "realtime_start": START})
    rows = []
    for d in vd["vintage_dates"]:
        obs_start = (pd.Timestamp(d) - pd.DateOffset(months=5)).strftime("%Y-%m-01")
        js = get(f"{FRED}/series/observations", {
            "series_id": series_id, "api_key": key, "file_type": "json",
            "realtime_start": d, "realtime_end": d, "observation_start": obs_start})
        obs = [o for o in js["observations"] if o["value"] not in (".", "")]
        time.sleep(0.6)  # FRED limit: 120 requests/minute
        if len(obs) < 2:
            continue
        last, prev = obs[-1], obs[-2]
        t, p = pd.Timestamp(last["date"]), pd.Timestamp(prev["date"])
        if (t.year - p.year) * 12 + t.month - p.month != 1:
            continue  # gap (e.g. the 2025 shutdown month): no clean m/m
        rows.append({"release_date": d, "target_month": last["date"][:7],
                     "mom_first": (float(last["value"]) / float(prev["value"]) - 1) * 100})
    df = pd.DataFrame(rows).sort_values("release_date")
    # later vintages for the same month are revisions; keep the first
    return df.drop_duplicates("target_month", keep="first")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--series", nargs="*", help="Kalshi series tickers (skip discovery)")
    a, _ = ap.parse_known_args()
    key = os.environ.get("FRED_API_KEY")
    if not key:
        raise SystemExit("Set FRED_API_KEY first.")
    os.makedirs(OUT, exist_ok=True)

    print("ALFRED first-release prints...")
    fr = []
    for sid, kind in (("CPIAUCSL", "headline"), ("CPILFESL", "core")):
        df = first_release(sid, key)
        df["kind"] = kind
        fr.append(df)
        print(f"  {sid}: {len(df)} releases")
    fr = pd.concat(fr)
    fr.to_csv(f"{OUT}/first_release.csv", index=False)
    rel_date = {(r.kind, r.target_month): r.release_date for r in fr.itertuples()}

    if a.series:
        series = {t: classify((get(f"{KALSHI}/series/{t}") or {}).get("series", {}).get("title"))
                  or ("core" if "CORE" in t else "headline") for t in a.series}
    else:
        series = discover_series()
    print("Kalshi series used (check these are m/m CPI, not YoY):")
    for t, k in series.items():
        print(f"  {t}: {k}")

    mrows, prows = [], []
    for st, kind in series.items():
        mk = list_markets(st)
        print(f"  {st}: {len(mk)} markets")
        for m in mk:
            tm = target_month(m.get("event_ticker"))
            row = {"series_ticker": st, "kind": kind, "ticker": m["ticker"],
                   "event_ticker": m.get("event_ticker"), "target_month": tm,
                   "title": m.get("title"), "subtitle": m.get("yes_sub_title") or m.get("subtitle"),
                   "strike_type": m.get("strike_type"), "floor_strike": m.get("floor_strike"),
                   "cap_strike": m.get("cap_strike"), "status": m.get("status"),
                   "result": m.get("result"), "volume": m.get("volume"),
                   "close_time": m.get("close_time")}
            mrows.append(row)
            rd = rel_date.get((kind, tm))
            if not rd or m.get("result") not in ("yes", "no"):
                continue
            ts_dt = dt.datetime.combine(pd.Timestamp(rd).date() - dt.timedelta(days=1),
                                        dt.time(16, 0), ET)
            px = price_at(st, m["ticker"], int(ts_dt.timestamp()))
            prows.append({"ticker": m["ticker"], "price_ts": ts_dt.isoformat(), **px})
            time.sleep(0.1)
    pd.DataFrame(mrows).to_csv(f"{OUT}/kalshi_markets.csv", index=False)
    pd.DataFrame(prows).to_csv(f"{OUT}/kalshi_prices.csv", index=False)
    print(f"Saved {len(mrows)} markets, {len(prows)} prices to {OUT}/")


if __name__ == "__main__":
    main()
