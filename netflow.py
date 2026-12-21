"""Options net flow by trade (like Tradytics / Unusual Whales "net flow"), from the free Alpaca plan.

Every run (every minute in the US session, started by cron-job.org) takes the option trades of SPY / QQQ / DIA / GLD since the previous run, up to
16 min ago (the free plan gives no trades of the last 15 min), for the contracts that carry the flow: expiries in the next
7 days, strikes within +-5 % of the spot. Single-leg trades only (multi-leg / stock-option / compression trades left out).
The side of a trade is not in the data (and there are no historical quotes): the tick rule - a trade above the
contract's previous price = bought, below = sold, the same price = the side of the previous one.
Out: netflow.csv, one row per 1-minute bucket and ETF (5-minute rows of older days stay as they were):
  utc,und,spot,call_buy,call_sell,put_buy,put_sell,call_vol,put_vol,trades   (premium in $, volume in contracts)
Net call premium = call_buy - call_sell, net put premium = put_buy - put_sell; summed over the day they give the two
"net flow" lines. netflow_state.json keeps where each ETF stopped and each contract's last price / side.
Env: ALPACA_KEY_ID, ALPACA_SECRET; PREV_NETFLOW, PREV_STATE, PREV_HIST (files of the previous run); OUT (folder, default site)."""
import csv, io, json, os, sys, time, urllib.error, urllib.parse, urllib.request
import datetime as dt
from zoneinfo import ZoneInfo

UNDS = ["SPY", "QQQ", "DIA", "GLD"]
D = "https://data.alpaca.markets"
ET, UTC = ZoneInfo("America/New_York"), dt.timezone.utc
BUCKET = 60                # 1 min (runs every minute: the lines move a minute at a time)
DELAY = 16 * 60            # the free plan: nothing of the last 15 min
DAYS_KEPT = 6              # 5x the rows of 5-min buckets: about a week (the last session is always there)
DTE_MAX, BAND = 7, 0.05
MULTI_LEG = set("fghijklmnopqrstuv")   # OPRA trade types of multi-leg / stock-option / compression trades
COLS = ["utc", "und", "spot", "call_buy", "call_sell", "put_buy", "put_sell", "call_vol", "put_vol", "trades"]
KEY, SECRET = os.environ.get("ALPACA_KEY_ID", "").strip(), os.environ.get("ALPACA_SECRET", "").strip()


def get(path, params=None, tries=3):
    url = D + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for k in range(tries):
        req = urllib.request.Request(url, headers={"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET, "accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and k < tries - 1:   # 200 requests / min on the free plan
                time.sleep(15)
                continue
            raise RuntimeError(f"{path}: HTTP {e.code} {e.read().decode(errors='replace')[:200]}")
    return {}


def iso(ts):
    return dt.datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def contracts(und, spot, today):
    """Option symbols of the next 7 days' expiries within +-5 % of the spot."""
    params = {"feed": "indicative", "limit": 1000, "expiration_date_lte": (today + dt.timedelta(days=DTE_MAX)).isoformat(),
              "strike_price_gte": f"{spot * (1 - BAND):.2f}", "strike_price_lte": f"{spot * (1 + BAND):.2f}"}
    out, tok = [], None
    for _ in range(10):
        j = get(f"/v1beta1/options/snapshots/{und}", {**params, **({"page_token": tok} if tok else {})})
        out += list((j.get("snapshots") or {}).keys())
        tok = j.get("next_page_token")
        if not tok:
            break
    return sorted(out)


def trades(symbols, start, end):
    """All trades of these contracts in [start, end), oldest first: (symbol, ts, price, size, cond)."""
    out = []
    for i in range(0, len(symbols), 100):
        tok = None
        for _ in range(200):
            p = {"symbols": ",".join(symbols[i:i + 100]), "start": iso(start), "end": iso(end), "limit": 10000}
            if tok:
                p["page_token"] = tok
            j = get("/v1beta1/options/trades", p)
            for sym, arr in (j.get("trades") or {}).items():
                for t in arr:
                    ts = dt.datetime.fromisoformat(t["t"][:26].rstrip("Z") + "+00:00").timestamp()
                    out.append((sym, ts, float(t["p"]), float(t["s"]), t.get("c", "")))
            tok = j.get("next_page_token")
            if not tok:
                break
    out.sort(key=lambda x: x[1])
    return out


def session_open(day):
    return dt.datetime.combine(day, dt.time(9, 30), ET).timestamp()


def main():
    out_dir = os.environ.get("OUT", "site")
    os.makedirs(out_dir, exist_ok=True)
    try:
        state = json.load(open(os.environ.get("PREV_STATE", "")))
    except (OSError, ValueError):
        state = {}
    rows = []
    try:
        with open(os.environ.get("PREV_NETFLOW", "")) as f:
            rows = [r for r in csv.DictReader(f)]
    except OSError:
        pass
    now = time.time()
    today = dt.datetime.now(ET).date()
    if os.environ.get("NETFLOW_DAY"):                     # a past day at once (backfill / test)
        today = dt.date.fromisoformat(os.environ["NETFLOW_DAY"])
    open_ts = session_open(today)
    close_ts = dt.datetime.combine(today, dt.time(16, 15), ET).timestamp()   # ETF options trade until 16:15
    end = min((int(now) - DELAY) // BUCKET * BUCKET, int(close_ts))           # whole buckets only
    if today.weekday() >= 5 or end <= open_ts:
        print("no session (weekend / before the first complete bucket): nothing to do")
        end = 0
    for und in UNDS:
        st = state.get(und) or {}
        start = st.get("end", 0)
        if start < open_ts:                                # a new day: from the open, contracts' last prices forgotten
            start, st = open_ts, {"last": {}}
        if not end or end <= start:
            continue
        try:
            snap = get(f"/v2/stocks/{und}/snapshot", {"feed": "iex"})
            spot = float(((snap.get("latestTrade") or {}).get("p")) or ((snap.get("dailyBar") or {}).get("c")) or 0)
            if spot <= 0:
                raise RuntimeError("no spot")
            syms = contracts(und, spot, today)
            tr = trades(syms, start, end)
        except Exception as e:                             # this ETF waits for the next run, the others go on
            print(f"{und}: {e}")
            continue
        last = st.get("last") or {}
        agg = {}
        n_used = 0
        for sym, ts, px, sz, cond in tr:
            if cond and cond[0] in MULTI_LEG:
                continue
            prev = last.get(sym)                           # [price, side]
            if prev is None:
                side = 0
            elif px > prev[0]:
                side = 1
            elif px < prev[0]:
                side = -1
            else:
                side = prev[1]
            last[sym] = [px, side]
            if side == 0:
                continue
            put = sym[len(sym) - 9] == "P"
            b = agg.setdefault(int(ts) // BUCKET * BUCKET, [0.0] * 6 + [0])
            prem = px * sz * 100
            b[(2 if put else 0) + (0 if side > 0 else 1)] += prem
            b[5 if put else 4] += sz
            b[6] += 1
            n_used += 1
        for bt in range(int(start) // BUCKET * BUCKET, end, BUCKET):
            v = agg.get(bt, [0.0] * 6 + [0])
            rows.append({"utc": dt.datetime.fromtimestamp(bt, UTC).strftime("%Y-%m-%d %H:%M"), "und": und, "spot": f"{spot:.2f}",
                         **{c: str(round(x)) for c, x in zip(COLS[3:], v)}})
        state[und] = {"end": end, "last": last}
        print(f"{und}: spot {spot:.2f}, {len(syms)} contracts, {len(tr)} trades ({n_used} single-leg with a side) {iso(start)} - {iso(end)}")
    cut = (dt.datetime.now(UTC) - dt.timedelta(days=DAYS_KEPT)).strftime("%Y-%m-%d")
    old = [r for r in rows if r["utc"] < cut]
    rows = [r for r in rows if r["utc"] >= cut]
    # the days dropped from netflow.csv go to netflow_hist.csv (the app's strategy tester reads it; the chart keeps
    # loading the small netflow.csv every minute) - the history grows instead of being thrown away
    hist = {}
    try:
        with open(os.environ.get("PREV_HIST", "")) as f:
            for r in csv.DictReader(f):
                if r.get("utc") and r.get("und"):
                    hist[(r["utc"], r["und"])] = r
    except OSError:
        pass
    for r in old:
        hist[(r["utc"], r["und"])] = r
    hbuf = io.StringIO()
    hw = csv.DictWriter(hbuf, fieldnames=COLS, lineterminator="\n", extrasaction="ignore")
    hw.writeheader()
    hw.writerows(hist[k] for k in sorted(hist))
    open(os.path.join(out_dir, "netflow_hist.csv"), "w").write(hbuf.getvalue())
    if old:
        print(f"history: {len(old)} rows of the days before {cut} archived, {len(hist)} rows in netflow_hist.csv")
    rows.sort(key=lambda r: (r["utc"], r["und"]))
    by = {}
    for r in rows:                                         # a bucket written twice (a retried run): the later one
        by[(r["utc"], r["und"])] = r
    uniq = [by[k] for k in sorted(by)]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLS, lineterminator="\n")
    w.writeheader()
    w.writerows(uniq)
    open(os.path.join(out_dir, "netflow.csv"), "w").write(buf.getvalue())
    json.dump(state, open(os.path.join(out_dir, "netflow_state.json"), "w"), separators=(",", ":"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
