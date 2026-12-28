"""Volatility for My Trading Terminal (vol.json on the data branch), from the option rows gex.py already loads:
- skew: the IV smile of the expiry nearest 30 days (>= 7 days), out-of-the-money puts below spot, calls above:
  points [moneyness %, IV %]; plus the IV at 10 / 25 delta of each side and at the money, risk reversal and butterfly
- term: ATM IV of each expiry (dte, IV %)
- rv: realized volatility (close to close, annualized) over 10 / 20 / 30 days; vrp = IV 30 d - RV 20 d
  (> 0: options are priced above what the market has been moving - the premium a seller harvests)
- ivr / ivp: IV rank and percentile of the 30-day IV over the kept daily history (vol_hist.json, up to a year)"""
import datetime as dt
import json
import math
import urllib.request

KEEP_DAYS = 260


def _d1(S, K, T, iv):
    return (math.log(S / K) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))


def delta(S, K, T, iv, cp):
    if iv <= 0 or T <= 0 or S <= 0 or K <= 0:
        return 0.0
    n = 0.5 * (1 + math.erf(_d1(S, K, T, iv) / math.sqrt(2)))
    return n if cp > 0 else n - 1


def _atm(rows, spot):
    k = min(rows, key=lambda r: abs(r.K - spot)).K
    ivs = [r.IV for r in rows if r.K == k and r.IV > 0]
    return sum(ivs) / len(ivs) if ivs else 0.0


def smile(rows, spot):
    rs = [r for r in rows if r.IV > 0 and r.D >= 1.0]
    if not rs:
        return None
    m = [r for r in rs if r.D >= 7.0] or rs
    ex = min({r.Ex: r.D for r in m}.items(), key=lambda x: abs(x[1] - 30.0))[0]
    e = [r for r in m if r.Ex == ex]
    T = e[0].D / 365.0
    otm = {}
    for r in e:
        if (r.CP < 0 and r.K < spot) or (r.CP > 0 and r.K >= spot):
            otm[r.K] = r.IV
    pts = [[round((k / spot - 1) * 100, 2), round(iv * 100, 2)] for k, iv in sorted(otm.items())]

    def at(cp, d):
        side = [r for r in e if r.CP == cp]
        if not side:
            return 0.0
        r = min(side, key=lambda r: abs(delta(spot, r.K, T, r.IV, cp) - d))
        return r.IV

    atm = _atm(e, spot)
    p25, c25, p10, c10 = at(-1, -0.25), at(1, 0.25), at(-1, -0.10), at(1, 0.10)
    return {"exp": ex.strftime("%Y-%m-%d"), "dte": round(e[0].D, 1), "pts": pts,
            "atm": round(atm * 100, 2), "p25": round(p25 * 100, 2), "c25": round(c25 * 100, 2),
            "p10": round(p10 * 100, 2), "c10": round(c10 * 100, 2),
            # risk reversal (calls over puts, < 0: puts dearer - the usual fear premium) and butterfly (the wings' curvature)
            "rr25": round((c25 - p25) * 100, 2) if c25 and p25 else None,
            "bf25": round(((c25 + p25) / 2 - atm) * 100, 2) if c25 and p25 and atm else None}


def term(rows, spot, n=8):
    rs = [r for r in rows if r.IV > 0 and r.D >= 0.5]
    out = []
    for ex in sorted({r.Ex for r in rs})[:n]:
        e = [r for r in rs if r.Ex == ex]
        iv = _atm(e, spot)
        if iv > 0:
            out.append([round(e[0].D, 1), round(iv * 100, 2)])
    return out


def realized(closes, yr):
    """closes oldest first -> {rv10, rv20, rv30} in %, annualized, close to close"""
    lr = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    out = {}
    for n in (10, 20, 30):
        if len(lr) >= n:
            x = lr[-n:]
            mu = sum(x) / n
            out[f"rv{n}"] = round(math.sqrt(sum((v - mu) ** 2 for v in x) / (n - 1) * yr) * 100, 2)
    return out


def _get(url, headers=None):
    req = urllib.request.Request(url, headers={"accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def daily_closes(src, und, key="", secret="", data="https://data.alpaca.markets"):
    today = dt.date.today()
    if src == "DERIBIT":
        end = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
        j = _get(f"https://www.deribit.com/api/v2/public/get_tradingview_chart_data?instrument_name={und}-PERPETUAL"
                 f"&start_timestamp={end - 70 * 86400000}&end_timestamp={end}&resolution=1D")
        c = (j.get("result") or {}).get("close") or []
        return [float(x) for x in c[:-1]]   # the forming day left out
    start = (today - dt.timedelta(days=70)).isoformat()
    # the consolidated tape (sip): the real closes; the free plan has it for all but the last 15 min (today is left out
    # anyway). IEX alone (its own trades only) as the fallback - its last trade of the day can be off the real close
    bars = []
    for feed in ("sip", "iex"):
        try:
            j = _get(f"{data}/v2/stocks/{und}/bars?timeframe=1Day&start={start}&end={today.isoformat()}&limit=100&feed={feed}&adjustment=all",
                     {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
            bars = j.get("bars") or []
            if bars:
                break
        except Exception:
            if feed == "iex":
                raise
    return [float(b["c"]) for b in bars if str(b.get("t", ""))[:10] < today.isoformat()]


def rank(hist, iv):
    """IV rank (where today's IV sits between the year's low and high) and percentile (days below it), in %"""
    xs = [v for _, v in hist]
    if len(xs) < 20 or iv <= 0:
        return None, None
    lo, hi = min(xs), max(xs)
    ivr = round((iv - lo) / (hi - lo) * 100, 1) if hi > lo else None
    ivp = round(sum(1 for v in xs if v < iv) / len(xs) * 100, 1)
    return ivr, ivp


def add_hist(hist, und, iv, day):
    h = [x for x in hist.get(und, []) if x[0] != day]
    if iv > 0:
        h.append([day, round(iv, 2)])
    hist[und] = sorted(h)[-KEEP_DAYS:]
    return hist[und]


def build(src, und, rows, spot, iv30, yr, hist, closes, day):
    sm = smile(rows, spot)
    iv = iv30 * 100 if iv30 > 0 else (sm["atm"] if sm else 0.0)
    out = {"spot": round(spot, 4), "iv30": round(iv, 2), "smile": sm, "term": term(rows, spot)}
    out.update(realized(closes, yr))
    if iv > 0 and out.get("rv20"):
        out["vrp"] = round(iv - out["rv20"], 2)
    h = add_hist(hist, und, iv, day)
    out["ivr"], out["ivp"] = rank(h, iv)
    out["histDays"] = len(h)
    return out
