"""
backtest.py - rolling-origin backtest of four forecasts for Kalshi CPI m/m contracts,
plus a live mode for the next release.

Forecasts, for each contract (e.g. "core CPI m/m above 0.2%"):
  kalshi_raw   Kalshi price at 4 pm ET the day before the release
  kalshi_corr  Kalshi price after the longshot correction (paste paper 3's model into correct())
  model        nowcast + rounding model: P(printed value meets the strike), using a bias and
               error spread estimated ONLY from earlier releases (no look-ahead)
  blend        fixed 50/50 average of model and kalshi_corr (no weights fitted)

Scored with Brier and log loss; differences vs kalshi_raw get a bootstrap CI that resamples
whole releases (strikes within a release are correlated).

Backtest:  python backtest.py
Live:      python backtest.py --live --kind core --nowcast 0.21 --event KXCPICORE-26NOV
           (pulls current Kalshi bid/ask for that event; model uses ALL past errors)
"""
import argparse
import json
import math
import datetime as dt

import numpy as np
import pandas as pd

DATA = "data"
MIN_HISTORY = 8      # releases of past errors needed before the model forecasts
BIAS_SHRINK = 10     # bias = mean(error) * n / (n + BIAS_SHRINK): shrinks a noisy mean toward 0
SIGMA_FLOOR = 0.03   # pp; stops sigma collapsing on a short lucky run
MAX_SPREAD = 10      # cents; wider quotes fall back to last trade, else the contract is dropped
KEEP_SERIES = {"KXCPI": "headline", "KXCPICORE": "core", "CPI": "headline", "CPICORE": "core"}
BLEND_W = 0.5
CLIP = (0.002, 0.998)  # technical floor; 0.01 would hide the correction on 1-3 cent contracts
N_BOOT = 5000
SEED = 7


# ------------------------------------------------------------ longshot correction
def correct(p, spr):
    """Paper 3 prospect-theory correction, sports-fitted parameters, NOT refit on CPI.
    Each threshold contract is treated as a two-way event (yes at p, no at 1 - p), the same
    shape as the two-way sports games the model was fitted on. Returns (capped, uncapped)."""
    from substack_cpi_model import apply
    p = np.clip(np.asarray(p, float), *CLIP)
    spr = np.asarray(spr, float)
    n = len(p)
    D = pd.DataFrame({"event": np.repeat(np.arange(n), 2), "side": np.tile([1, 0], n),
                      "p": np.column_stack([p, 1 - p]).ravel(),
                      "spr": np.repeat(spr, 2)})
    R = apply(D).sort_values(["event", "side"], ascending=[True, False])
    yes = R[R.side == 1]
    return (np.clip(yes.q_model_cap.values, *CLIP), np.clip(yes.q_model.values, *CLIP))


# ------------------------------------------------------------ rounding model
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bounds(strike_type, floor, cap):
    """Contract condition on the PRINTED one-decimal value -> interval on the unrounded value.
    printed > k  <=> printed >= k+0.1 <=> unrounded >= k+0.05, etc."""
    h = 0.05
    if strike_type == "greater":
        return floor + h, math.inf
    if strike_type == "greater_or_equal":
        return floor - h, math.inf
    if strike_type == "less":
        return -math.inf, cap - h
    if strike_type == "less_or_equal":
        return -math.inf, cap + h
    if strike_type == "between":
        return floor - h, cap + h
    return None


def model_prob(mu, sigma, lo, hi):
    a = 0.0 if lo == -math.inf else ncdf((lo - mu) / sigma)
    b = 1.0 if hi == math.inf else ncdf((hi - mu) / sigma)
    return float(np.clip(b - a, *CLIP))


def error_params(errors):
    e = np.asarray(errors, float)
    n = len(e)
    bias = e.mean() * n / (n + BIAS_SHRINK)
    sigma = max(e.std(ddof=1), SIGMA_FLOOR)
    return bias, sigma


def printed_meets(strike_type, floor, cap, printed):
    if strike_type == "greater":
        return printed > floor + 1e-9
    if strike_type == "greater_or_equal":
        return printed >= floor - 1e-9
    if strike_type == "less":
        return printed < cap - 1e-9
    if strike_type == "less_or_equal":
        return printed <= cap + 1e-9
    if strike_type == "between":
        return floor - 1e-9 <= printed <= cap + 1e-9
    return None


# ------------------------------------------------------------ data
def load():
    mk = pd.read_csv(f"{DATA}/kalshi_markets.csv")
    px = pd.read_csv(f"{DATA}/kalshi_prices.csv")
    fr = pd.read_csv(f"{DATA}/first_release.csv")
    nc = pd.read_csv(f"{DATA}/nowcast_history.csv")
    nc["asof_date"] = pd.to_datetime(nc["asof_date"])
    fr["release_date"] = pd.to_datetime(fr["release_date"])

    # nowcast as it stood the day before each release
    rel = []
    for r in fr.itertuples():
        col = "core_mom" if r.kind == "core" else "headline_mom"
        cut = r.release_date - pd.Timedelta(days=1)
        sub = nc[(nc.target_month == r.target_month) & (nc.asof_date <= cut)]
        if sub.empty or pd.isna(sub.sort_values("asof_date")[col].iloc[-1]):
            continue
        n = sub.sort_values("asof_date")[col].iloc[-1]
        rel.append({"kind": r.kind, "target_month": r.target_month, "release_date": r.release_date,
                    "nowcast": n, "actual": r.mom_first, "error": r.mom_first - n})
    rel = pd.DataFrame(rel).sort_values("release_date")

    # Units are decided per EVENT (whole ladder), never per contract: a 1-cent longshot in
    # cents (max 1.0) is indistinguishable from $1.00 on its own. A real ladder always has
    # rungs well above 1 cent, so an event whose max price is <= 1.0 was returned in dollars.
    px["event"] = px.ticker.str.rsplit("-", n=1).str[0]
    ev_max = px.groupby("event")[["bid", "ask", "last"]].max().max(axis=1)
    px["unit_k"] = px.event.map(lambda e: 100.0 if ev_max.get(e, np.nan) <= 1.0 else 1.0)

    def usable_price(r):
        vals = [v for v in (r.bid, r.ask, r["last"]) if pd.notna(v)]
        if not vals:
            return pd.Series({"p_kalshi": np.nan, "spr": np.nan})
        k = r.unit_k
        bid, ask, last = (r.bid * k if pd.notna(r.bid) else np.nan,
                          r.ask * k if pd.notna(r.ask) else np.nan,
                          r["last"] * k if pd.notna(r["last"]) else np.nan)
        if pd.notna(bid) and pd.notna(ask) and 0 <= ask - bid <= MAX_SPREAD:
            return pd.Series({"p_kalshi": (bid + ask) / 200, "spr": (ask - bid) / 100})
        if pd.notna(last):
            return pd.Series({"p_kalshi": last / 100, "spr": np.nan})
        return pd.Series({"p_kalshi": np.nan, "spr": np.nan})

    mk = mk[mk.series_ticker.isin(KEEP_SERIES)]
    pr = px.apply(usable_price, axis=1)
    px["p_kalshi"], px["spr"] = pr["p_kalshi"].values, pr["spr"].values
    px["spr"] = px.spr.fillna(px.spr.median())   # last-trade fallbacks: typical spread
    df = mk.merge(px[["ticker", "p_kalshi", "spr"]], on="ticker", how="inner")
    df = df[df.result.isin(["yes", "no"]) & df.p_kalshi.notna()]
    df["y"] = (df.result == "yes").astype(int)
    # duplicate listings of the same contract (old vs KX series): keep the most traded
    df = (df.sort_values("volume", ascending=False)
            .drop_duplicates(["kind", "target_month", "strike_type", "floor_strike", "cap_strike"]))
    df = df.merge(rel, on=["kind", "target_month"], how="inner")
    return df, rel


# ------------------------------------------------------------ bottom-up model (bottom_up.py)
BU_FILE = f"{DATA}/bottom_up_forecasts.csv"


def add_bottom_up(res):
    """Adds bottom-up forecasts if bottom_up.py has been run. Contracts without a bottom-up
    forecast for their month are dropped from ALL rows, so every forecast is scored on the
    same contracts."""
    import os
    if not os.path.exists(BU_FILE):
        return []
    bu = pd.read_csv(BU_FILE)
    m = res.merge(bu, on=["kind", "target_month"], how="left")
    keep = m[["mu_bu", "sigma_bu", "mu_bu_nc", "sigma_bu_nc"]].notna().all(axis=1).values
    dropped = (~keep).sum()
    for v in ("bu", "bu_nc"):
        res[v] = [model_prob(a, s, lo, hi) if k else np.nan for a, s, lo, hi, k in
                  zip(m[f"mu_{v}"], m[f"sigma_{v}"], m.lo, m.hi, keep)]
    res["blend_bu"] = BLEND_W * res.bu + (1 - BLEND_W) * res.kalshi_corr
    res.drop(res.index[~keep], inplace=True)
    if dropped:
        print(f"(bottom-up: dropped {dropped} contracts with no bottom-up forecast for their month)")
    return ["bu", "bu_nc", "blend_bu"]


# ------------------------------------------------------------ backtest
def run_backtest():
    df, rel = load()
    out = []
    for (kind, tm), g in df.groupby(["kind", "target_month"]):
        rd = g.release_date.iloc[0]
        past = rel[(rel.kind == kind) & (rel.release_date < rd)]
        if len(past) < MIN_HISTORY:
            continue
        bias, sigma = error_params(past.error)
        mu = g.nowcast.iloc[0] + bias
        printed = round(g.actual.iloc[0] + 1e-9, 1)
        for r in g.itertuples():
            b = bounds(r.strike_type, r.floor_strike, r.cap_strike)
            if b is None:
                continue
            check = printed_meets(r.strike_type, r.floor_strike, r.cap_strike, printed)
            pm = model_prob(mu, sigma, *b)
            out.append({"kind": kind, "target_month": tm, "release_date": rd.date(),
                        "ticker": r.ticker, "y": r.y, "kalshi_raw": np.clip(r.p_kalshi, *CLIP),
                        "spr": r.spr, "model": pm, "lo": b[0], "hi": b[1],
                        "mu": mu, "sigma": sigma, "result_matches_print": check == bool(r.y)})
    res = pd.DataFrame(out)
    if res.empty:
        raise SystemExit("No scorable contracts. Check data files and MIN_HISTORY.")
    res["kalshi_corr"], res["kalshi_corr_nocap"] = correct(res.kalshi_raw.values, res.spr.values)
    res["blend"] = BLEND_W * res.model + (1 - BLEND_W) * res.kalshi_corr
    extra = add_bottom_up(res)
    res.to_csv("backtest_contracts.csv", index=False)

    mism = 1 - res.result_matches_print.mean()
    print(f"\nSanity: Kalshi result disagrees with rounded first-release print on {mism:.1%} "
          f"of contracts (should be ~0%; if not, the strike mapping is off).")

    fc = ["kalshi_raw", "kalshi_corr", "kalshi_corr_nocap", "model", "blend"] + extra
    res["rel_id"] = res.kind + "_" + res.target_month
    for f in fc:
        res[f"brier_{f}"] = (res[f] - res.y) ** 2
        res[f"log_{f}"] = -(res.y * np.log(res[f]) + (1 - res.y) * np.log(1 - res[f]))

    rng = np.random.default_rng(SEED)
    ids = res.rel_id.unique()
    print(f"\n{len(ids)} releases, {len(res)} contracts "
          f"({res.kind.value_counts().to_dict()})\n")
    print(f"{'forecast':<18}{'Brier':>8}{'log loss':>10}   Brier vs raw Kalshi [95% CI, by release]")
    # cluster bootstrap by release, vectorised: per-release sums of Brier differences and counts
    g = res.groupby("rel_id")
    cnt = g.size().values
    pick = rng.integers(0, len(ids), size=(N_BOOT, len(ids)))
    boots = {}
    for f in fc:
        dsum = g.apply(lambda x: (x[f"brier_{f}"] - x["brier_kalshi_raw"]).sum()).values
        boots[f] = dsum[pick].sum(1) / cnt[pick].sum(1)
    for f in fc:
        d = res[f"brier_{f}"].mean() - res["brier_kalshi_raw"].mean()
        lo, hi = np.percentile(boots[f], [2.5, 97.5])
        extra = "" if f == "kalshi_raw" else f"   {d:+.4f} [{lo:+.4f}, {hi:+.4f}]"
        print(f"{f:<18}{res[f'brier_{f}'].mean():>8.4f}{res[f'log_{f}'].mean():>10.4f}{extra}")
    for kind, k in res.groupby("kind"):
        line = "  ".join(f"{f} {k[f'brier_{f}'].mean():.4f}" for f in fc)
        print(f"  {kind}: {line}")
    print("\nNegative = better than raw Kalshi. Per-contract results: backtest_contracts.csv")

    per = res.groupby(["kind", "target_month"])[[f"brier_{f}" for f in fc]].mean()
    per.to_csv("backtest_by_release.csv")
    hits = (per["brier_blend"] < per["brier_kalshi_raw"]).mean()
    print(f"Blend beats raw Kalshi on {hits:.0%} of releases.")


# ------------------------------------------------------------ live
def target_month_from_event(event):
    import re
    mon = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    m = re.search(r"-(\d{2})([A-Z]{3})", event or "")
    return f"{2000 + int(m.group(1))}-{mon.index(m.group(2)) + 1:02d}" if m else None


def run_live(kind, nowcast, event):
    import requests
    _, rel = load()
    past = rel[rel.kind == kind]
    bias, sigma = error_params(past.error)
    mu = nowcast + bias
    import os
    bu_live = None
    if os.path.exists(BU_FILE):
        bu = pd.read_csv(BU_FILE)
        tm = target_month_from_event(event)
        sel = bu[(bu.kind == kind) & (bu.target_month == tm)]
        if len(sel):
            bu_live = sel.iloc[0]
            print(f"bottom-up {tm}: mu {bu_live.mu_bu:.3f} (sd {bu_live.sigma_bu:.3f}); "
                  f"with nowcast {bu_live.mu_bu_nc:.3f} (sd {bu_live.sigma_bu_nc:.3f})")
    js = requests.get("https://api.elections.kalshi.com/trade-api/v2/markets",
                      params={"event_ticker": event, "limit": 200}, timeout=30).json()
    rows = []
    for m in js.get("markets", []):
        b = bounds(m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike"))
        if b is None:
            continue
        def cents(key):
            if m.get(key) is not None:
                return float(m[key])
            return float(m[key + "_dollars"]) * 100
        bid, ask = cents("yes_bid"), cents("yes_ask")
        q = (bid + ask) / 200
        pm = model_prob(mu, sigma, *b)
        pc = float(correct([q], [(ask - bid) / 100])[0][0])
        bu_cols = {}
        if bu_live is not None:
            for v in ("bu", "bu_nc"):
                bu_cols[v] = round(model_prob(bu_live[f"mu_{v}"], bu_live[f"sigma_{v}"], *b), 3)
        rows.append({**bu_cols, "ticker": m["ticker"], "strike": m.get("yes_sub_title"), "bid": bid, "ask": ask,
                     "kalshi_mid": round(q, 3), "kalshi_corr": round(pc, 3), "model": round(pm, 3),
                     "blend": round(BLEND_W * pm + (1 - BLEND_W) * pc, 3)})
    stamp = dt.datetime.now().isoformat(timespec="minutes")
    print(f"\n{kind} CPI, nowcast {nowcast:.2f}, bias {bias:+.3f}, sigma {sigma:.3f} "
          f"(from {len(past)} past releases), as of {stamp}\n")
    print(pd.DataFrame(rows).to_string(index=False))
    with open(f"live_{event}.json", "w") as f:
        json.dump({"asof": stamp, "kind": kind, "nowcast": nowcast, "bias": bias, "sigma": sigma,
                   "n_past": len(past), "params": {"MIN_HISTORY": MIN_HISTORY,
                   "BIAS_SHRINK": BIAS_SHRINK, "SIGMA_FLOOR": SIGMA_FLOOR, "BLEND_W": BLEND_W},
                   "rows": rows}, f, indent=2)
    print(f"\nSaved live_{event}.json (commit it before the release as the pre-registration).")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--kind", choices=["core", "headline"])
    ap.add_argument("--nowcast", type=float)
    ap.add_argument("--event")
    a, _ = ap.parse_known_args()
    if a.live:
        run_live(a.kind, a.nowcast, a.event)
    else:
        run_backtest()
