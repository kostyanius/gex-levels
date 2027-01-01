#!/usr/bin/env python3
"""
GEX levels for My Trading Terminal.

Same calculation as the GexCore class in the ATAS SMC indicator (Smc.cs) / MT5 / Quantower versions:
options from CBOE (delayed quotes, US) or Deribit (crypto, live) -> Call / Put walls, Gamma Flip,
Max Pain, nearest-expiry (0DTE) levels, 1D Min / Max, extra GEX strikes.

Output (site/): levels.txt - one line per instrument, loaded by the app,
                index.html - the same with a copy button, status.json - run status.
Line format: KEY1,KEY2|@=<underlying spot>=<UTC ms the spot refers to (0 = use the current price)>|Name=<price>=0|...
The levels are in the underlying's prices (GLD, DIA, QQQ, SPX, ETH...); the app multiplies
them by (chart close at that moment / spot), exactly like the ATAS version does.

Optional: New Relic custom events (env NR_LICENSE_KEY, NR_REGION=US|EU): "GexRun" per instrument, "GexJob" per run.
"""
import datetime as dt
import html
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import vol
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
VOLX = {}
VOL_HIST = {}   # vol.json: the 30-day IV per day per underlying (PREV_VOLHIST), for the IV rank
UTC = dt.timezone.utc

# keys (matched against the chart symbol, comma separated), source, underlying, days window, band, include today's expiry
INSTRUMENTS = [
    ("US30,DJ30,DJI,WS30,YM1,MYM", "ALPACA", "DIA", 45, 0.08, False),
    ("US100,NAS100,USTEC,NDX,NQ1,MNQ", "ALPACA", "QQQ", 45, 0.08, False),
    ("US500,SPX500,SP500,SPX,ES1,MES", "ALPACA", "SPY", 45, 0.08, False),
    ("XAUUSD,GOLD,GC1,MGC", "ALPACA", "GLD", 45, 0.08, False),
    ("ETH", "DERIBIT", "ETH", 45, 0.12, False),
    ("BTC", "DERIBIT", "BTC", 45, 0.12, False),
]
SHOW_NEAR, SHOW_RANGE, BOX_FILTER, GEX_SIGN, TOP_N = True, True, True, True, 2
SHOW_VOL = True   # volatility context: 1W Min / Max (weekly expected move) + 25-delta call / put strikes with skew
PROFILE_BARS = 15   # profile strikes in the line ("#GEX n +=price=length"), same as GexLevelsEA


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def num(d, name):
    v = d.get(name)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return 0.0
    return 0.0


def bs_gamma(S, K, T, iv):
    if iv <= 0 or T <= 0 or S <= 0 or K <= 0:
        return 0.0
    v = iv * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / v
    return math.exp(-0.5 * d1 * d1) / (math.sqrt(2 * math.pi) * S * v)


def bs_vanna(S, K, T, iv):
    """dDelta / dIV (per 1.0 of IV), the same for a call and a put."""
    if iv <= 0 or T <= 0 or S <= 0 or K <= 0:
        return 0.0
    v = iv * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / v
    return -math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) * (d1 - v) / iv


def bs_delta(S, K, T, iv, cp):
    """Black-Scholes delta (no rates): call N(d1), put N(d1) - 1"""
    if iv <= 0 or T <= 0 or S <= 0 or K <= 0:
        return 0.0
    d1 = (math.log(S / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    n = 0.5 * (1.0 + math.erf(d1 / math.sqrt(2.0)))
    return n if cp > 0 else n - 1.0


def vol_ctx(rows, spot, iv30):
    """Volatility context, the same in all four versions (Python / MT5 / Quantower / ATAS):
    ivF  = at-the-money IV of the front expiry (>= 1 day): mean of the call and put IV at the strike nearest spot
    ivM  = 30-day IV: the source's iv30 if it has one, else the ATM IV of the expiry nearest 30 days
    term = ivF / ivM  (> 1 = inverted term structure = stress)
    25-delta call / put of the expiry nearest 30 days (>= 7 days): strike + IV, skew = IV put - IV call (vol points)"""
    rs = [r for r in rows if r.IV > 0 and r.D >= 1.0]
    if not rs:
        return None

    def atm(exp_rows):
        k = min(exp_rows, key=lambda r: abs(r.K - spot)).K
        ivs = [r.IV for r in exp_rows if r.K == k]
        return sum(ivs) / len(ivs)

    front = min(r.Ex for r in rs)
    ivF = atm([r for r in rs if r.Ex == front])
    m30 = [r for r in rs if r.D >= 7.0] or rs
    e30 = min({r.Ex: r.D for r in m30}.items(), key=lambda x: abs(x[1] - 30.0))[0]
    r30 = [r for r in m30 if r.Ex == e30]
    ivM = iv30 if iv30 > 0 else atm(r30)
    c = min((r for r in r30 if r.CP > 0), key=lambda r: abs(bs_delta(spot, r.K, r.D / 365.0, r.IV, 1) - 0.25), default=None)
    p = min((r for r in r30 if r.CP < 0), key=lambda r: abs(bs_delta(spot, r.K, r.D / 365.0, r.IV, -1) + 0.25), default=None)
    return {"ivF": ivF, "ivM": ivM, "term": ivF / ivM if ivM > 0 else 0.0,
            "kc": c.K if c else 0.0, "ivc": c.IV if c else 0.0,
            "kp": p.K if p else 0.0, "ivp": p.IV if p else 0.0}


def anchor_utc(ext):
    """UTC moment the 15-min delayed US price refers to. ext: ETFs quote 04:00-20:00 ET, indices 09:30-16:00."""
    utc = dt.datetime.now(UTC)
    et = utc.astimezone(ET)
    mins = et.hour * 60 + et.minute + et.second / 60
    open_, close_, close_h = (255, 1215, 20) if ext else (585, 975, 16)
    wd = et.weekday() < 5
    day = et.date()
    if wd and open_ <= mins <= close_:
        c = dt.datetime.combine(day, dt.time(close_h), ET).astimezone(UTC)
        d = utc - dt.timedelta(minutes=15)
        return min(d, c)
    if not (wd and mins > close_):
        day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return (dt.datetime.combine(day, dt.time(close_h), ET) - dt.timedelta(minutes=1)).astimezone(UTC)


class Row:
    __slots__ = ("K", "OI", "G", "IV", "D", "M", "CP", "Ex")

    def __init__(self, K, OI, G, IV, D, CP, Ex, M=0.0):
        self.K, self.OI, self.G, self.IV, self.D, self.CP, self.Ex, self.M = K, OI, G, IV, D, CP, Ex, M


ALPACA_DATA = "https://data.alpaca.markets"
ALPACA_TRADING = [os.environ.get("ALPACA_TRADING_URL", "").rstrip("/") or "https://paper-api.alpaca.markets",
                  "https://api.alpaca.markets"]


def alpaca_get(url, key, secret):
    req = urllib.request.Request(url, headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                                               "accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def load_alpaca(und, days, band, s):
    """ETF option chain from Alpaca (free Basic plan): open interest from the contracts endpoint,
    gamma / implied volatility from the indicative snapshots, underlying price from the IEX snapshot."""
    key, secret = os.environ.get("ALPACA_KEY_ID", "").strip(), os.environ.get("ALPACA_SECRET", "").strip()
    if not key or not secret:
        s["error"] = "ALPACA_KEY_ID / ALPACA_SECRET are not set"
        return [], 0.0
    snap = alpaca_get(f"{ALPACA_DATA}/v2/stocks/{und}/snapshot?feed=iex", key, secret)
    lt = snap.get("latestTrade") or {}
    spot = float(lt.get("p") or 0)
    prev = float((snap.get("prevDailyBar") or {}).get("c") or 0)
    if spot <= 0:
        s["error"] = "Alpaca: no underlying price"
        return [], 0.0
    try:
        t = dt.datetime.fromisoformat(str(lt.get("t")).replace("Z", "+00:00"))
        s["anchor_ms"] = int(t.timestamp() * 1000)
    except Exception:
        s["anchor_ms"] = int(dt.datetime.now(UTC).timestamp() * 1000)
    s["spot"], s["ext"] = spot, True
    lo, hi = spot * (1 - band - 0.02), spot * (1 + band + 0.02)
    last = (dt.date.today() + dt.timedelta(days=days + 1)).isoformat()
    first = dt.date.today().isoformat()
    flt = f"expiration_date_gte={first}&expiration_date_lte={last}&strike_price_gte={lo:.2f}&strike_price_lte={hi:.2f}"

    # open interest
    oi, errs, sample = {}, [], None
    for base in ALPACA_TRADING:
        try:
            token, pages = "", 0
            while pages < 40:
                u = f"{base}/v2/options/contracts?underlying_symbols={und}&limit=10000&{flt}" + (
                    "&page_token=" + urllib.parse.quote(token) if token else "")
                d = alpaca_get(u, key, secret)
                for c in d.get("option_contracts") or []:
                    sample = sample or c
                    oi[c.get("symbol", "")] = num(c, "open_interest")
                token, pages = d.get("next_page_token") or "", pages + 1
                if not token:
                    break
            break
        except urllib.error.HTTPError as e:
            errs.append(f"{base}: HTTP {e.code}")
            if e.code not in (401, 403):
                raise
    if not oi:
        s["error"] = "Alpaca contracts: no data (" + "; ".join(errs) + ")" + (
            f" fields: {sorted(sample)}" if sample else "")
        return [], prev

    # gamma / IV
    snaps, token, pages, ssample = {}, "", 0, None
    while pages < 80:
        u = (f"{ALPACA_DATA}/v1beta1/options/snapshots/{und}?feed=indicative&limit=1000&{flt}" +
             ("&page_token=" + urllib.parse.quote(token) if token else ""))
        d = alpaca_get(u, key, secret)
        for sym, v in (d.get("snapshots") or {}).items():
            ssample = ssample or (sym, v)
            snaps[sym] = v
        token, pages = d.get("next_page_token") or "", pages + 1
        if not token:
            break

    now = dt.datetime.now(ET).replace(tzinfo=None)
    rows = []
    for sym, o in oi.items():
        v = snaps.get(sym)
        if o <= 0 or v is None or len(sym) < 16:
            continue
        tail = sym[len(sym) - 15:]
        try:
            k = float(tail[7:15]) / 1000.0
            ex = dt.datetime.strptime(tail[:6], "%y%m%d")
        except ValueError:
            continue
        dd = (ex + dt.timedelta(hours=16) - now).total_seconds() / 86400.0
        if k <= 0 or dd <= 0:
            continue
        g = num(v.get("greeks") or {}, "gamma")
        iv = num(v, "impliedVolatility")
        rows.append(Row(k, o, g, iv, max(dd, 0.02), 1 if tail[6] == "C" else -1, ex))
    # contracts without greeks / IV (illiquid wings): take the IV of the nearest strike of the same expiry
    by_ex = {}
    for r in rows:
        if r.IV > 0:
            by_ex.setdefault(r.Ex, []).append(r)
    filled = 0
    for r in rows:
        if r.G <= 0 and r.IV <= 0 and by_ex.get(r.Ex):
            r.IV = min(by_ex[r.Ex], key=lambda x: abs(x.K - r.K)).IV
            filled += 1
    # option flow of the day (volume, premium, delta-weighted volume) from the same snapshots; direction of the trades is unknown,
    # so this is only a sentiment estimate: more put volume / negative delta flow = more defensive positioning
    fl = {"call_vol": 0.0, "put_vol": 0.0, "call_prem": 0.0, "put_prem": 0.0, "delta_flow": 0.0,
          "call_vol_7d": 0.0, "put_vol_7d": 0.0, "delta_flow_7d": 0.0, "contracts": 0}
    for sym, v in snaps.items():
        if len(sym) < 16:
            continue
        tail = sym[len(sym) - 15:]
        try:
            ex = dt.datetime.strptime(tail[:6], "%y%m%d")
        except ValueError:
            continue
        db = v.get("dailyBar") or {}
        vol = num(db, "v")
        if vol <= 0:
            continue
        px = num(db, "vw") or num(db, "c")
        delta = num(v.get("greeks") or {}, "delta")
        cp = 1 if tail[6] == "C" else -1
        near = (ex + dt.timedelta(hours=16) - now).total_seconds() / 86400.0 <= 7
        fl["contracts"] += 1
        fl["call_vol" if cp > 0 else "put_vol"] += vol
        fl["call_prem" if cp > 0 else "put_prem"] += vol * px * 100
        fl["delta_flow"] += vol * delta * 100
        if near:
            fl["call_vol_7d" if cp > 0 else "put_vol_7d"] += vol
            fl["delta_flow_7d"] += vol * delta * 100
    s["flow"] = {k: round(x) for k, x in fl.items()}
    s["oi"] = {"call_oi": round(sum(r.OI for r in rows if r.CP > 0)), "put_oi": round(sum(r.OI for r in rows if r.CP < 0)),
               "call_oi_7d": round(sum(r.OI for r in rows if r.CP > 0 and r.D <= 7)),
               "put_oi_7d": round(sum(r.OI for r in rows if r.CP < 0 and r.D <= 7))}
    cs = [r for r in rows if r.CP > 0]
    ps = [r for r in rows if r.CP < 0]
    s["diag"] = {"contracts_oi": len(oi), "snapshots": len(snaps), "rows": len(rows),
                 "call_rows": len(cs), "put_rows": len(ps),
                 "call_oi": round(sum(r.OI for r in cs)), "put_oi": round(sum(r.OI for r in ps)),
                 "iv_filled": filled, "call_gamma0": sum(1 for r in cs if r.G <= 0), "put_gamma0": sum(1 for r in ps if r.G <= 0),
                 "snap_sample": (list(ssample[1].keys()) if ssample else [])}
    if not rows:
        s["error"] = (f"Alpaca: {len(oi)} contracts with OI, {len(snaps)} snapshots, 0 joined; "
                      f"contract fields {sorted(sample) if sample else '-'}; snapshot {ssample[0] if ssample else '-'} "
                      f"fields {sorted(ssample[1]) if ssample else '-'}")
    return rows, prev


def load(src, und, days, band, today):
    s = {"source": f"{src}:{und}", "spot": 0.0, "live": False, "ext": False, "levels": [], "profile": [], "error": "",
         "net": 0.0, "win_oi": 0.0, "move": 0.0, "anchor_ms": 0}
    rows = []
    yr, base_close, mult, iv30 = 252.0, 0.0, 100.0, 0.0
    if src == "CBOE":
        sym = "_" + und if und in ("SPX", "NDX", "RUT", "VIX") else und
        d = get_json(f"https://cdn.cboe.com/api/global/delayed_quotes/options/{sym}.json")["data"]
        s["spot"] = num(d, "current_price") or num(d, "close")
        s["ext"] = d.get("security_type") != "index"
        iv30 = num(d, "iv30") / 100.0
        base_close = num(d, "prev_day_close")
        et_now = dt.datetime.now(ET).replace(tzinfo=None)
        p_key, p_cp, p_oi, p_row = "", 0, 0.0, None
        for op in d.get("options", []):
            occ = op.get("option", "")
            L = len(occ)
            if L < 16:
                continue
            tail = occ[L - 15:]
            k = float(tail[7:15]) / 1000.0
            cp = 1 if tail[6] == "C" else -1
            oi = num(op, "open_interest")
            # call and put of one strike+expiry are adjacent: the smaller OI is the "matched" part
            key = occ[:L - 9] + tail[7:15]
            mt = 0.0
            if key == p_key and cp != p_cp:
                mt = min(oi, p_oi)
                if p_row is not None:
                    p_row.M = mt
            p_key, p_cp, p_oi, p_row = key, cp, oi, None
            ex = dt.datetime.strptime(tail[:6], "%y%m%d")
            dd = (ex + dt.timedelta(hours=16) - et_now).total_seconds() / 86400.0   # options stop at 16:00 New York
            if k <= 0 or dd <= 0 or oi <= 0:
                continue
            p_row = Row(k, oi, num(op, "gamma"), num(op, "iv"), max(dd, 0.02), cp, ex, mt)
            rows.append(p_row)
        s["anchor_ms"] = int(anchor_utc(s["ext"]).timestamp() * 1000)
    elif src == "ALPACA":
        rows, base_close = load_alpaca(und, days, band, s)
        if s["error"]:
            return s
    elif src == "DERIBIT":
        res = get_json(f"https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={und}&kind=option")["result"]
        months = "JANFEBMARAPRMAYJUNJULAUGSEPOCTNOVDEC"
        now = dt.datetime.now(UTC).replace(tzinfo=None)
        for op in res:
            a = op.get("instrument_name", "").split("-")
            if len(a) != 4:
                continue
            if s["spot"] <= 0:
                s["spot"] = num(op, "estimated_delivery_price") or num(op, "underlying_price")
            n = len(a[1])
            mi = months.find(a[1][n - 5:n - 2])
            if mi < 0:
                continue
            ex = dt.datetime(2000 + int(a[1][n - 2:]), mi // 3 + 1, int(a[1][:n - 5]), 8, 0, 0)
            k, oi = float(a[2]), num(op, "open_interest")
            dd = (ex - now).total_seconds() / 86400.0
            if k <= 0 or dd <= 0 or oi <= 0:
                continue
            rows.append(Row(k, oi, 0.0, num(op, "mark_iv") / 100.0, max(dd, 0.02), 1 if a[3] == "C" else -1, ex))
        s["live"] = True
        # the moment the spot refers to: the app scales the levels by (chart price at that moment / spot);
        # 0 ("use the current price") let the levels drift with the price between two runs
        ts = max((int(op.get("creation_timestamp") or 0) for op in res), default=0)
        s["anchor_ms"] = ts or int(dt.datetime.now(UTC).timestamp() * 1000)
        yr, mult = 365.0, 1.0
    else:
        s["error"] = "unknown source " + src
        return s
    if s["spot"] <= 0:
        s["error"] = "no underlying price"
        return s
    if not rows:
        s["error"] = "no options with open interest"
        return s
    compute(s, rows, days, band, today, mult, yr, base_close, iv30)
    # volatility for the app (vol.json): the smile, the term structure, realized vol, IV rank - never fails the levels
    try:
        closes = []
        try:
            closes = vol.daily_closes(src, und, os.environ.get("ALPACA_KEY_ID", "").strip(), os.environ.get("ALPACA_SECRET", "").strip(), ALPACA_DATA)
        except Exception as e:
            s["vol_err"] = f"closes: {type(e).__name__}: {e}"
        s["volx"] = vol.build(src, und, rows, s["spot"], iv30, yr, VOL_HIST, closes, dt.datetime.now(ET).strftime("%Y-%m-%d"))
    except Exception as e:
        s["vol_err"] = f"{type(e).__name__}: {e}"
    return s


def compute(s, rows, days, band, today, mult, yr, base_close, iv30):
    spot = s["spot"]
    unit = mult * spot * spot * 0.01
    first = min(rows, key=lambda r: r.Ex)
    first_exp, first_d = first.Ex, first.D
    # index options carry financing trades (boxes, synthetics): matched call+put, left out of the walls away from the money
    box = BOX_FILTER and not s["ext"] and not s["live"]
    cg, pg, c0, p0, pf = {}, {}, {}, {}, {}

    def add(d, k, v):
        d[k] = d.get(k, 0.0) + v

    def win(r):
        return r.D <= days and (today or not (r.Ex == first_exp and first_d < 1.0))

    # (profile_exp.txt) net GEX by strike for groups of expiries, as Skylit's expiry filter: F = the front expiry,
    # W = to Friday of the front's week, M = to the monthly OPEX (3rd Friday), A = every expiry of the window
    fd = first_exp.date()
    fri = fd + dt.timedelta(days=(4 - fd.weekday()) % 7)
    def third_fri(y, m):
        d1 = dt.date(y, m, 1)
        return d1 + dt.timedelta(days=(4 - d1.weekday()) % 7 + 14)
    opx = third_fri(fd.year, fd.month)
    if opx < fd:
        opx = third_fri(fd.year + (fd.month == 12), fd.month % 12 + 1)
    pfx = {"F": {}, "W": {}, "M": {}, "A": {}}
    vfx = {"F": {}, "W": {}, "M": {}, "A": {}}
    hx = {}   # (heat.txt) net GEX by strike and expiry date - Skylit's heatmap grid   # (vex_exp.txt) the same groups, vanna exposure: $ of delta per 1 vol point
    for r in rows:
        g = r.G if r.G > 0 else bs_gamma(spot, r.K, r.D / 365.0, r.IV)
        e = g * r.OI * unit
        if abs(r.K / spot - 1) <= band and r.D <= max(days, 1):
            ed = r.Ex.date()
            ve = bs_vanna(spot, r.K, r.D / 365.0, r.IV) * r.OI * mult * spot * 0.01 if r.IV > 0 else 0.0
            for gk, ok in (("F", r.Ex == first_exp), ("W", ed <= fri), ("M", ed <= opx), ("A", True)):
                if ok:
                    add(pfx[gk], r.K, r.CP * e)
                    if ve:
                        add(vfx[gk], r.K, ve)
            add(hx.setdefault(ed.isoformat(), {}), r.K, r.CP * e)
        s["net"] += r.CP * e
        near, w = r.Ex == first_exp, win(r)
        if w:
            s["win_oi"] += r.OI
        if abs(r.K / spot - 1) > band or (not w and not near):
            continue
        ew = g * max(r.OI - r.M, 0) * unit if (box and abs(r.K / spot - 1) > 0.01) else e
        add(pf, r.K, r.CP * e)
        add(cg, r.K, 0.0)
        add(pg, r.K, 0.0)
        if w:
            add(cg if r.CP > 0 else pg, r.K, ew)
        if near:
            add(c0 if r.CP > 0 else p0, r.K, ew)

    up = sorted([(k, v) for k, v in cg.items() if k > spot and v > 0], key=lambda x: -x[1])
    dn = sorted([(k, v) for k, v in pg.items() if k < spot and v > 0], key=lambda x: -x[1])
    if not up or not dn:
        s["error"] = "no strikes with gamma on both sides of spot"
        return

    # gamma flip on the whole chain: zero crossing nearest to spot
    flip, prev_t, prev_s = 0.0, 0.0, 0.0
    iv_rows = [r for r in rows if r.IV > 0]
    for gi in range(41):
        S = spot * (0.90 + 0.005 * gi)
        t = 0.0
        for r in iv_rows:
            t += r.CP * r.OI * mult * S * S * 0.01 * bs_gamma(S, r.K, r.D / 365.0, r.IV)
        if gi > 0 and prev_t * t < 0:
            x = prev_s - prev_t * (S - prev_s) / (t - prev_t)
            if flip == 0 or abs(x - spot) < abs(flip - spot):
                flip = x
        prev_t, prev_s = t, S

    def max_pain(sel, strikes):
        sset = [r for r in rows if sel(r)]
        best, mp = float("inf"), 0.0
        for k in sorted(strikes):
            pain = 0.0
            for r in sset:
                pain += r.OI * max(k - r.K if r.CP > 0 else r.K - k, 0.0)
            if pain < best:
                best, mp = pain, k
        return mp

    mp_win = max_pain(win, [k for k in cg if cg[k] + pg[k] > 0])
    mp_near = max_pain(lambda r: r.Ex == first_exp, set(c0) | set(p0))

    L = s["levels"]

    def lv(n, px):
        L.append((n, px))

    lv("Call Wall", up[0][0])
    lv("Put Wall", dn[0][0])
    if len(up) > 1:
        lv(f"Call Wall 2 ({100 * up[1][1] / up[0][1]:.0f}%)", up[1][0])
    if len(dn) > 1:
        lv(f"Put Wall 2 ({100 * dn[1][1] / dn[0][1]:.0f}%)", dn[1][0])
    if flip > 0:
        lv("Gamma Flip", flip)
    else:
        # no zero crossing near the price (put-heavy chain): "Gamma Mid" = the strike where the cumulative net GEX
        # (from the lowest strike up) reaches half of the total, i.e. the middle of the gamma mass
        tot = sum(pf.values())
        if len(pf) >= 3 and tot != 0:
            cum = 0.0
            for k in sorted(pf):
                cum += pf[k]
                if cum / tot >= 0.5:
                    lv("Gamma Mid", k)
                    break
    if mp_win > 0:
        lv("Max Pain", mp_win)
    if SHOW_NEAR and first_d <= days:
        tag = "0DTE" if first_d < 1.0 else "Next exp"
        nu = max([(k, v) for k, v in c0.items() if k > spot and v > 0], key=lambda x: x[1], default=None)
        nd = max([(k, v) for k, v in p0.items() if k < spot and v > 0], key=lambda x: x[1], default=None)
        if nu and nu[0] != up[0][0]:
            lv(tag + " Call", nu[0])
        if nd and nd[0] != dn[0][0]:
            lv(tag + " Put", nd[0])
        if mp_near > 0 and mp_near != mp_win:
            lv(tag + " Pain", mp_near)
    if SHOW_RANGE:
        iv = iv30
        if iv <= 0:
            cand = [r for r in rows if r.IV > 0 and r.D >= 1.0]
            if cand:
                iv = min(cand, key=lambda r: abs(r.K / spot - 1) * 100 + r.D / 30.0).IV
        if iv > 0:
            m = iv * math.sqrt(1.0 / yr)
            b = base_close if base_close > 0 else spot
            s["move"] = m
            lv("1D Max", b * (1 + m))
            lv("1D Min", b * (1 - m))
    if SHOW_VOL:
        v = vol_ctx(rows, spot, iv30)
        if v and v["ivM"] > 0:
            b = base_close if base_close > 0 else spot
            w = v["ivM"] * math.sqrt(5.0 / yr)
            s["vol"] = v
            lv(f"1W Max (IV {100 * v['ivM']:.1f}% term {v['term']:.2f})", b * (1 + w))
            lv("1W Min", b * (1 - w))
            if v["kc"] > 0 and v["kp"] > 0:
                lv(f"25D Call (IV {100 * v['ivc']:.1f}%)", v["kc"])
                lv(f"25D Put (IV {100 * v['ivp']:.1f}% skew {100 * (v['ivp'] - v['ivc']):+.1f})", v["kp"])
    # GEX ranks: 1 = largest |net gamma| in the profile
    ranked = sorted(pf.items(), key=lambda x: -abs(x[1]))
    used = {up[0][0], dn[0][0]}
    if len(up) > 1:
        used.add(up[1][0])
    if len(dn) > 1:
        used.add(dn[1][0])
    n = 0
    for rank, (k, v) in enumerate(ranked, start=1):
        if n >= TOP_N:
            break
        if k in used or v == 0:
            continue
        lv(f"GEX {rank}" + ((" +" if v > 0 else " -") if GEX_SIGN else ""), k)
        n += 1
    # profile: (strike, net gamma, rank), sorted by strike
    rank_of = {k: i for i, (k, _) in enumerate(ranked, start=1)}
    s["profile"] = sorted((k, v, rank_of[k]) for k, v in pf.items())
    s["vx_exp"] = vfx
    s["gvwap"] = gvwap_of(pfx, vfx)
    s["heat"] = hx
    s["pf_exp"], s["pf_exp_dates"] = pfx, {"F": fd.isoformat(), "W": fri.isoformat(), "M": opx.isoformat()}


def fmt(x):
    return f"{x:.2f}".rstrip("0").rstrip(".")


def line_for(keys, s):
    """Same string as GexLevelsEA writes (levels merged by price, then the profile bars),
    except the prices stay in the underlying's scale and "@=spot=time" tells the app how to scale them."""
    parts = [keys, f"@={fmt(s['spot'])}={s['anchor_ms']}"]
    merged = []                                    # levels sorted by price; same price -> one merged name
    for n, px in sorted(s["levels"], key=lambda x: x[1]):
        if merged and abs(merged[-1][1] - px) < 1e-9:
            merged[-1][0] += " / " + n
        else:
            merged.append([n, px])
    parts += [f"{n}={fmt(px)}=0" for n, px in merged]
    pmx = max((abs(v) for _, v, _ in s.get("profile", [])), default=0)
    if pmx > 0:
        for k, v, r in s["profile"]:
            if r <= PROFILE_BARS:
                parts.append(f"#GEX {r} {'+' if v >= 0 else '-'}={fmt(k)}={max(round(100 * math.sqrt(abs(v) / pmx)), 3)}")
    return "|".join(parts)


def send_new_relic(events):
    """New Relic Event API with a License (Ingest) key; never breaks the job."""
    key = os.environ.get("NR_LICENSE_KEY", "").strip()
    if not key:
        print("New Relic: skipped, secret NR_LICENSE_KEY is not set")
        return
    # EU-region license keys start with "eu01"; NR_REGION (EU / US) overrides the guess
    region = os.environ.get("NR_REGION", "").strip().upper() or ("EU" if key.lower().startswith("eu") else "US")
    host = "insights-collector.eu01.nr-data.net" if region == "EU" else "insights-collector.newrelic.com"
    print(f"New Relic: sending {len(events)} events to {region} ({host}), key {key[:4]}...{key[-4:]}")
    req = urllib.request.Request(f"https://{host}/v1/accounts/events", data=json.dumps(events).encode(),
                                 headers={"Content-Type": "application/json", "Api-Key": key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print("New Relic:", r.status, r.read().decode(errors="replace")[:200])
    except urllib.error.HTTPError as e:
        print("New Relic error:", e.code, e.read().decode(errors="replace")[:300])
    except Exception as e:  # monitoring must never break the job
        print("New Relic error:", e)


FLOW_COLS = ["call_vol", "put_vol", "call_prem", "put_prem", "delta_flow", "call_vol_7d", "put_vol_7d", "delta_flow_7d", "contracts"]


OI_COLS = ["call_oi", "put_oi", "call_oi_7d", "put_oi_7d"]


def write_flow_log(inst, prev_path, out="site", keep=20000, key="flow", cols=None, fname="flow_log.csv", min_gap=None):
    """Append one row per instrument to flow_log.csv (previous file is fetched from the data branch).
    A row identical to the previous one of the same instrument (weekend, closed market) is not added, and neither is
    one within min_gap minutes of that instrument's last row (FLOW_LOG_MIN, 25 by default): the levels / profile can be
    recomputed every few minutes while the log keeps its old pace (and its 20 000 rows still cover months)."""
    rows = []
    try:
        with open(prev_path) as f:
            rows = [x.rstrip("\n") for x in f if x.strip()]
    except OSError:
        pass
    cols = cols or FLOW_COLS
    head = "utc,instrument," + "spot," + ",".join(cols)
    if not rows or not rows[0].startswith("utc,"):
        rows = [head] + [x for x in rows if not x.startswith("utc,")]
    last, last_t = {}, {}
    for x in rows[1:]:
        c = x.split(",")
        if len(c) > 2:
            last[c[1]] = ",".join(c[2:])
            last_t[c[1]] = c[0]
    if min_gap is None:
        try:
            min_gap = float(os.environ.get("FLOW_LOG_MIN", "25"))
        except ValueError:
            min_gap = 25.0
    now_dt = dt.datetime.now(UTC)
    now = now_dt.strftime("%Y-%m-%d %H:%M")

    def too_soon(name):
        t = last_t.get(name)
        if not t or min_gap <= 0:
            return False
        try:
            prev = dt.datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        except ValueError:
            return False
        return (now_dt - prev).total_seconds() < min_gap * 60
    for i in inst:
        f = i.get(key) or {}
        if not f or not i["spot"]:
            continue
        name = i["source"].split(":")[-1]
        tail = ",".join([f"{i['spot']:.2f}"] + [str(f[c]) for c in cols])
        if last.get(name) == tail or too_soon(name):
            continue
        rows.append(f"{now},{name},{tail}")
    rows = rows[:1] + rows[1:][-keep:]
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, fname), "w") as f:
        f.write("\n".join(rows) + "\n")


def write_site(lines, status, out="site"):
    os.makedirs(out, exist_ok=True)
    txt = "\n".join(lines)
    with open(os.path.join(out, "levels.txt"), "w") as f:
        f.write(txt + "\n")
    with open(os.path.join(out, "status.json"), "w") as f:
        json.dump(status, f, indent=1)
    rows = "".join(
        f"<tr><td>{html.escape(i['keys'].split(',')[0])}</td><td>{html.escape(i['source'])}</td>"
        f"<td>{fmt(i['spot']) if i['spot'] else '-'}</td><td>{i['levels']}</td>"
        f"<td class='{'err' if i['error'] else 'ok'}'>{html.escape(('STALE (last good levels kept) ' if i.get('stale') else '') + (i['error'] or 'ok'))}</td></tr>"
        for i in status["instruments"])
    page = f"""<!doctype html><html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GEX levels</title>
<style>
:root{{--bg:#11161d;--fg:#e3e8ee;--mut:#93a0ae;--pan:#171e27;--ln:#2a3441;--ac:#2962ff;--ok:#3fbf86;--er:#ef5350}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px system-ui,sans-serif}}
.w{{max-width:900px;margin:0 auto;padding:16px;display:grid;gap:12px}}
h1{{font-size:1.2rem;margin:0}} .m{{color:var(--mut);font-size:.85rem}}
button{{font:600 1rem system-ui;background:var(--ac);color:#fff;border:0;border-radius:8px;padding:12px 20px;cursor:pointer}}
pre{{background:var(--pan);border:1px solid var(--ln);border-radius:8px;padding:12px;white-space:pre-wrap;word-break:break-all;font-size:12px;margin:0}}
table{{border-collapse:collapse;font-size:.85rem}} td,th{{border-bottom:1px solid var(--ln);padding:4px 10px;text-align:left}}
.ok{{color:var(--ok)}} .err{{color:var(--er)}}
</style></head><body><div class="w">
<h1>GEX levels</h1>
<p class="m">Updated {status['updated_utc']} UTC. </p>
<div><button id="b">Copy all</button> <span id="s" class="m"></span></div>
<pre id="t">{html.escape(txt)}</pre>
<table><tr><th>Key</th><th>Source</th><th>Spot</th><th>Levels</th><th>Status</th></tr>{rows}</table>
</div><script>
document.getElementById('b').onclick=async()=>{{const t=document.getElementById('t').textContent,s=document.getElementById('s');
try{{await navigator.clipboard.writeText(t);s.textContent='copied';}}catch(e){{const r=document.createRange();r.selectNodeContents(document.getElementById('t'));
const x=getSelection();x.removeAllRanges();x.addRange(r);document.execCommand('copy');s.textContent='copied';}}}};
</script></body></html>"""
    with open(os.path.join(out, "index.html"), "w") as f:
        f.write(page)


HIST_STRIKES = 30   # strikes in profile.txt (largest net GEX now / at the day's start / at the previous update)


def read_hist(path):
    """gex_hist.json from the data branch: {underlying: {day, sod: {strike: net}, sod_t, last: {...}, last_t}}."""
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def profile_line(keys, src, und, s, hist, now_ms):
    """Net GEX by strike now, at the start of the day (the first run of the day) and at the previous update, in $M per
    1 % move - the "GOAT" view: where the dealers' gamma grows or melts during the day. The open interest is the
    day's (published once a day), so intraday changes come from the price and the implied volatility (the greeks)."""
    cur = {float(k): v for k, v, _ in s.get("profile", [])}
    if not cur:
        return None
    # the "day" starts at the session open (US: 9:30 New York, crypto: 8:00 UTC, the Deribit expiry), so the
    # start-of-day snapshot is the first run after the open - with the new open interest and live prices - not a
    # pre-market run on yesterday's open interest
    now = dt.datetime.now(UTC if src == "DERIBIT" else ET)
    day = (now - (dt.timedelta(hours=8) if src == "DERIBIT" else dt.timedelta(hours=9, minutes=30))).strftime("%Y-%m-%d")
    h = hist.get(und) or {}
    prev, prev_t = {float(k): v for k, v in (h.get("last") or {}).items()}, h.get("last_t", 0)
    if h.get("day") != day:                      # the first run of the day: the start-of-day snapshot
        sod, sod_t = dict(cur), now_ms
    else:
        sod, sod_t = {float(k): v for k, v in (h.get("sod") or {}).items()}, h.get("sod_t", 0)
    hist[und] = {"day": day, "sod": {fmt(k): v for k, v in sod.items()}, "sod_t": sod_t,
                 "last": {fmt(k): v for k, v in cur.items()}, "last_t": now_ms}
    ks = sorted(set(cur) | set(sod) | set(prev), key=lambda k: -max(abs(cur.get(k, 0)), abs(sod.get(k, 0)), abs(prev.get(k, 0))))[:HIST_STRIKES]
    m = lambda d, k: f"{d[k] / 1e6:.3f}".rstrip("0").rstrip(".") if k in d else ""
    parts = [keys, f"@={fmt(s['spot'])}={s['anchor_ms']}", f"T={now_ms}", f"S={sod_t}", f"P={prev_t}"]
    parts += [f"{fmt(k)}={m(cur, k)}={m(sod, k)}={m(prev, k)}" for k in sorted(ks)]
    return "|".join(parts)


EXP_STRIKES = 40   # strikes per line of profile_exp.txt (the largest |net GEX| of any group)


def exp_line(keys, s, now_ms, src="pf_exp"):
    """profile_exp.txt: keys|@=spot|T=now|D=front,friday,opex|strike=F=W=M=A ($M per 1 % move; F front expiry,
    W to Friday, M to the monthly OPEX, A all the window) - the app's expiry switch (as Skylit's Front / To Friday /
    To OPEX / All)."""
    px = s.get(src) or {}
    if not px.get("A"):
        return None
    ks = set().union(*[set(d) for d in px.values()])
    ks = sorted(ks, key=lambda k: -max(abs(px[g].get(k, 0)) for g in "FWMA"))[:EXP_STRIKES]
    m = lambda d, k: f"{d[k] / 1e6:.3f}".rstrip("0").rstrip(".") if k in d else ""
    dd = s.get("pf_exp_dates") or {}
    parts = [keys, f"@={fmt(s['spot'])}", f"T={now_ms}", f"D={dd.get('F', '')},{dd.get('W', '')},{dd.get('M', '')}"]
    parts += [f"{fmt(k)}=" + "=".join(m(px[g], k) for g in "FWMA") for k in sorted(ks)]
    return "|".join(parts)


def gvwap_of(pfx, vfx):
    """GEX / VEX VWAP (as Skylit's, our own weighting - theirs is not published): the centre = the strikes' average
    weighted by |exposure|, the upper / lower = the same average over the strikes above / below the centre; for the front
    expiry (F) and all (A), all nodes (0) or the nodes of at least 20 % of the largest (20).
    -> {"GF0": (c, up, lo), ...}"""
    out = {}
    for m, src in (("G", pfx), ("V", vfx)):
        for g in ("F", "A"):
            d = src.get(g) or {}
            mx = max((abs(v) for v in d.values()), default=0)
            for f in (0, 20):
                w = [(k, abs(v)) for k, v in d.items() if mx and abs(v) >= mx * f / 100]
                sw = sum(x for _, x in w)
                if not sw:
                    continue
                c = sum(k * x for k, x in w) / sw
                a = [(k, x) for k, x in w if k > c]
                b = [(k, x) for k, x in w if k < c]
                up = sum(k * x for k, x in a) / sum(x for _, x in a) if a else c
                lo = sum(k * x for k, x in b) / sum(x for _, x in b) if b else c
                out[f"{m}{g}{f}"] = (c, up, lo)
    return out


GV_KEEP_H = 30


def write_gvwap_log(prev_path, rows_now, now_ms, out="site"):
    """gvwap_log.csv: t,und,spot,KEY=c/up/lo;... per underlying per run, the last GV_KEEP_H hours (the same line as the
    underlying's previous one - a closed market - not added)"""
    rows = []
    try:
        rows = [x.rstrip("\n") for x in open(prev_path, encoding="utf-8") if x.strip() and not x.startswith("t,")]
    except OSError:
        pass
    last = {}
    for x in rows:
        c = x.split(",", 3)
        if len(c) == 4:
            last[c[1]] = c[3]
    for und, spot, gv in rows_now:
        tail = ";".join(f"{k}={v[0]:.2f}/{v[1]:.2f}/{v[2]:.2f}" for k, v in sorted(gv.items()))
        if not tail or last.get(und) == tail:
            continue
        rows.append(f"{now_ms},{und},{spot:.2f},{tail}")
    cut = now_ms - GV_KEEP_H * 3600 * 1000
    rows = [x for x in rows if x.split(",", 1)[0].isdigit() and int(x.split(",", 1)[0]) >= cut]
    with open(os.path.join(out, "gvwap_log.csv"), "w") as f:
        f.write("\n".join(["t,und,spot,vals"] + rows) + "\n")


LV_KEEP_D = 400   # levels_log.csv: the main levels of every run kept 400 days (the walls' history for the backtests)
LV_NAMES = ("Call Wall", "Put Wall", "Gamma Flip", "Max Pain", "Zero Gamma", "HVL")


def write_levels_log(prev_path, rows_now, now_ms, out="site"):
    """levels_log.csv: t,und,spot,Name=px;... - the main GEX levels of each run, a line only when they changed"""
    rows = []
    try:
        rows = [x.rstrip("\n") for x in open(prev_path, encoding="utf-8") if x.strip() and not x.startswith("t,")]
    except OSError:
        pass
    last = {}
    for x in rows:
        c = x.split(",", 3)
        if len(c) == 4:
            last[c[1]] = c[3]
    for und, spot, lvls in rows_now:
        tail = ";".join(f"{n}={px:.2f}" for n, px in sorted(lvls) if n in LV_NAMES)
        if not tail or last.get(und) == tail:
            continue
        rows.append(f"{now_ms},{und},{spot:.2f},{tail}")
        last[und] = tail
    cut = now_ms - LV_KEEP_D * 86400 * 1000
    rows = [x for x in rows if x.split(",", 1)[0].isdigit() and int(x.split(",", 1)[0]) >= cut]
    with open(os.path.join(out, "levels_log.csv"), "w") as f:
        f.write("\n".join(["t,und,spot,levels"] + rows) + "\n")


HEAT_EXP, HEAT_STRIKES = 8, 40   # heat.txt: the nearest 8 expiries, the 40 strikes of the largest |net GEX| in any of them


def heat_line(keys, s, now_ms):
    """heat.txt: keys|@=spot|T=now|E=exp1,exp2...|strike=v1=v2... ($M per 1 % move, one value per expiry, '' = none)"""
    hx = s.get("heat") or {}
    exps = sorted(hx)[:HEAT_EXP]
    if not exps:
        return None
    ks = set().union(*[set(hx[e]) for e in exps])
    ks = sorted(ks, key=lambda k: -max(abs(hx[e].get(k, 0)) for e in exps))[:HEAT_STRIKES]
    m = lambda d, k: f"{d[k] / 1e6:.3f}".rstrip("0").rstrip(".") if k in d else ""
    parts = [keys, f"@={fmt(s['spot'])}", f"T={now_ms}", "E=" + ",".join(exps)]
    parts += [f"{fmt(k)}=" + "=".join(m(hx[e], k) for e in exps) for k in sorted(ks)]
    return "|".join(parts)


NODE_TOP = 6          # nodes per row of node_log.csv (the largest |net GEX| now)
NODE_ARCH_D = 150   # node_arch.csv: days kept
NODE_KEEP_H = 30      # node_log.csv keeps the last 30 h (the app draws today's "rolling" King Node from it)


def write_node_log(prev_path, rows_now, now_ms, out="site"):
    """node_log.csv: one row per underlying per run - t_ms,und,spot,k:v;k:v... (the NODE_TOP largest |net GEX| strikes,
    $M per 1 % move), the last NODE_KEEP_H hours. With the levels recomputed every few minutes, the app draws how the
    King Node and the big nodes moved during the day (Skylit's "rolling king nodes"). A row equal to the previous one of
    the same underlying (closed market) is not added."""
    head = "t,und,spot,nodes"
    rows = []
    try:
        rows = [x.rstrip("\n") for x in open(prev_path, encoding="utf-8") if x.strip() and not x.startswith("t,")]
    except OSError:
        pass
    last = {}
    for x in rows:
        c = x.split(",", 3)
        if len(c) == 4:
            last[c[1]] = c[2] + "," + c[3]
    for und, spot, nodes in rows_now:
        tail = f"{spot:.2f}," + ";".join(f"{fmt(k)}:{v / 1e6:.3f}".rstrip("0").rstrip(".") for k, v in nodes)
        if last.get(und) == tail:
            continue
        rows.append(f"{now_ms},{und},{tail}")
    cut = now_ms - NODE_KEEP_H * 3600 * 1000
    rows = [x for x in rows if x.split(",", 1)[0].isdigit() and int(x.split(",", 1)[0]) >= cut]
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "node_log.csv"), "w") as f:
        f.write("\n".join([head] + rows) + "\n")
    # node_arch.csv: the same rows kept NODE_ARCH_D days - the history to test strategies on the King / nodes (IB30 with a
    # King filter ...); the app reads only the small node_log.csv
    arch = []
    try:
        arch = [x.rstrip("\n") for x in open(os.environ.get("PREV_NODE_ARCH", ""), encoding="utf-8") if x.strip() and not x.startswith("t,")]
    except OSError:
        pass
    seen = set(arch)
    arch += [x for x in rows if x not in seen]
    acut = now_ms - NODE_ARCH_D * 86400 * 1000
    arch = sorted((x for x in arch if x.split(",", 1)[0].isdigit() and int(x.split(",", 1)[0]) >= acut), key=lambda x: int(x.split(",", 1)[0]))
    with open(os.path.join(out, "node_arch.csv"), "w") as f:
        f.write("\n".join([head] + arch) + "\n")


def read_prev(path):
    """Previous published levels.txt: {keys: line}. Used to keep the last good line of an instrument whose source failed."""
    out = {}
    try:
        for ln in open(path, encoding="utf-8").read().splitlines():
            if "|" in ln:
                out[ln.split("|", 1)[0]] = ln
    except OSError:
        pass
    return out


def main():
    t0 = time.time()
    lines, inst, events = [], [], []
    try:
        with open(os.environ.get("PREV_VOLHIST", "") or "/nonexistent") as f:
            VOL_HIST.update(json.load(f) or {})
    except Exception:
        pass
    prev_lines = read_prev(os.environ.get("PREV_LEVELS", ""))
    hist, plines, now_ms = read_hist(os.environ.get("PREV_HIST", "")), [], int(time.time() * 1000)
    prev_prof = read_prev(os.environ.get("PREV_PROFILE", ""))
    node_rows = []
    elines = []
    vlines = []
    hlines = []
    gv_rows = []
    lv_rows = []
    for keys, src, und, days, band, today in INSTRUMENTS:
        t1 = time.time()
        try:
            s = load(src, und, days, band, today)
        except Exception as e:
            s = {"source": f"{src}:{und}", "spot": 0.0, "levels": [], "error": f"{type(e).__name__}: {e}"}
        ok = not s["error"]
        stale = False
        if s.get("volx"):
            VOLX[und] = s["volx"]
        if s.get("vol_err"):
            print(f"{src}:{und:4} vol: {s['vol_err']}")
        if ok:
            lines.append(line_for(keys, s))
            pl = profile_line(keys, src, und, s, hist, now_ms)
            if pl:
                plines.append(pl)
            el = exp_line(keys, s, now_ms)
            if el:
                elines.append(el)
            vl = exp_line(keys, s, now_ms, "vx_exp")
            if vl:
                vlines.append(vl)
            if s.get("gvwap") and s.get("spot"):
                gv_rows.append((und, s["spot"], s["gvwap"]))
            if s.get("levels") and s.get("spot"):
                lv_rows.append((und, s["spot"], [(n, px) for n, px in s["levels"]]))
            hl = heat_line(keys, s, now_ms)
            if hl:
                hlines.append(hl)
            pf = [(float(k), v) for k, v, _ in s.get("profile", [])]
            if pf and s.get("spot"):
                node_rows.append((und, s["spot"], sorted(sorted(pf, key=lambda x: -abs(x[1]))[:NODE_TOP])))
        else:
            # source failed: keep the last good lines instead of dropping the instrument - both the levels and the
            # profile (the levels' fallback stood after the profile's in one elif chain: with a profile kept, the levels
            # were dropped - all the instruments' levels gone on 1 Jan 2027 while Alpaca answered 429)
            if keys in prev_prof:
                plines.append(prev_prof[keys])
            if keys in prev_lines:
                lines.append(prev_lines[keys])
                stale = True
        print(f"{src}:{und:4} spot={s['spot']:.2f} levels={len(s['levels'])} {s['error'] or 'ok'}")
        inst.append({"keys": keys, "source": s["source"], "spot": s["spot"], "levels": len(s["levels"]), "error": s["error"],
                     "stale": stale, "diag": s.get("diag", {}), "flow": s.get("flow", {}), "oi": s.get("oi", {})})
        if s.get("flow"):
            f = s["flow"]
            events.append({"eventType": "GexFlow", "instrument": und, "spot": s["spot"], "pcVol": round(f["put_vol"] / max(f["call_vol"], 1), 3),
                           "callVol": f["call_vol"], "putVol": f["put_vol"], "callPrem": f["call_prem"], "putPrem": f["put_prem"],
                           "deltaFlow": f["delta_flow"], "callVol7d": f["call_vol_7d"], "putVol7d": f["put_vol_7d"],
                           "deltaFlow7d": f["delta_flow_7d"], "contracts": f["contracts"],
                           "netPrem": f["call_prem"] - f["put_prem"],   # > 0: more money into calls than puts
                           **{k: v for k, v in {"callOi": (s.get("oi") or {}).get("call_oi"), "putOi": (s.get("oi") or {}).get("put_oi")}.items() if v is not None}})
        events.append({"eventType": "GexRun", "instrument": und, "source": src, "ok": 1 if ok else 0,
                       "status": "ok" if ok else "error", "error": s["error"][:250],
                       "levels": len(s["levels"]), "spot": s["spot"], "durationSec": round(time.time() - t1, 2)})
    status = {"updated_utc": dt.datetime.now(UTC).strftime("%Y-%m-%d %H:%M"), "duration_sec": round(time.time() - t0, 1),
              "instruments": inst}
    write_site(lines, status)
    with open(os.path.join("site", "profile.txt"), "w") as f:
        f.write("\n".join(plines) + "\n")
    with open(os.path.join("site", "gex_hist.json"), "w") as f:
        json.dump(hist, f, separators=(",", ":"))
    write_node_log(os.environ.get("PREV_NODES", ""), node_rows, now_ms)
    with open(os.path.join("site", "profile_exp.txt"), "w") as f:
        f.write("\n".join(elines) + ("\n" if elines else ""))
    with open(os.path.join("site", "vex_exp.txt"), "w") as f:
        f.write("\n".join(vlines) + ("\n" if vlines else ""))
    write_gvwap_log(os.environ.get("PREV_GVWAP", ""), gv_rows, now_ms)
    write_levels_log(os.environ.get("PREV_LEVELS_LOG", ""), lv_rows, now_ms)
    with open(os.path.join("site", "heat.txt"), "w") as f:
        f.write("\n".join(hlines) + ("\n" if hlines else ""))
    # volatility (vol.json) and its daily IV history (vol_hist.json, carried over from the last run)
    vj = {"updated_utc": status["updated_utc"], "und": {}}
    for keys, src, und, *_ in INSTRUMENTS:
        x = VOLX.get(und)
        if x:
            vj["und"][und] = {"keys": keys, "src": src, **x}
    with open(os.path.join("site", "vol.json"), "w") as f:
        json.dump(vj, f, separators=(",", ":"))
    with open(os.path.join("site", "vol_hist.json"), "w") as f:
        json.dump(VOL_HIST, f, separators=(",", ":"))
    write_flow_log(inst, os.environ.get("PREV_FLOW", ""))
    write_flow_log(inst, os.environ.get("PREV_OI", ""), key="oi", cols=OI_COLS, fname="oi_log.csv")
    run = os.environ.get("GITHUB_RUN_ID", "")
    events.append({"eventType": "GexJob", "ok": 1 if lines else 0, "instrumentsOk": sum(1 for i in inst if not i["error"]),
                   "instrumentsTotal": len(INSTRUMENTS), "durationSec": status["duration_sec"],
                   "trigger": os.environ.get("GITHUB_EVENT_NAME", "local"), "runId": run,
                   "runUrl": f"https://github.com/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{run}" if run else ""})
    for e in events:
        e["job"] = "gex-levels"
    send_new_relic(events)
    # the job fails only when nothing at all could be calculated
    return 0 if lines else 1


if __name__ == "__main__":
    sys.exit(main())
