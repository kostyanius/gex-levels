"""Options net flow of past days (the backfill of netflow.py's history), from the free Alpaca plan's archive.

The minute job (netflow.py) records the flow live from the day it started; the strategy tester needs months. This takes
the option trades of SPY / QQQ / DIA / GLD of past days from Alpaca's archive and sums them the same way:
  the contracts that carry the flow - expiries in the next 7 days, strikes within +-5 % of the ETF's open that day
  (built as OCC symbols for every weekday expiry and strike step, since the past contracts are no longer listed;
  a symbol that never existed simply has no trades), single-leg trades only, the side by the tick rule (above the
  contract's previous price = bought, below = sold, the same = the previous side), from 9:30 to 16:15 New York.
Out: netflow_bf.csv on its own branch "netflow-bf" (the minute job's files are not touched - no race with it), the same
columns as netflow.csv, in 5-minute buckets:
  utc,und,spot,call_buy,call_sell,put_buy,put_sell,call_vol,put_vol,trades
It goes back from the day before the oldest day already in the file (or from yesterday), DAYS trading days, and stops
in time (MAX_MIN) writing what it has - run again to go further back. With CHECK_DAYS it also does those days (ones
the minute job recorded live) and prints how close the archive's numbers come to the live ones.
Env: ALPACA_KEY_ID, ALPACA_SECRET; PREV_BF (the file so far), DAYS (default 20), MAX_MIN (default 300),
CHECK_DAYS (comma-separated dates, optional), LIVE (netflow_hist.csv / netflow.csv to compare with), OUT (folder)."""
import csv, io, math, os, sys, time
import datetime as dt

import netflow as nf

BUCKET = 300
# the archive is read in many more calls than the minute job makes: a 429 (200 calls / min) waits and tries again more
_get = nf.get
nf.get = lambda path, params=None, tries=12: _get(path, params, tries)
COLS = nf.COLS
GLD_HALF = {"GLD"}             # GLD also has half-dollar strikes near the money


def day_open(und, day):
    """The ETF's open that day (IEX daily bar); None: no session (a holiday / weekend)."""
    j = nf.get(f"/v2/stocks/{und}/bars", {"timeframe": "1Day", "start": day.isoformat(), "end": day.isoformat(), "feed": "iex", "limit": 5})
    bars = j.get("bars") or []
    return float(bars[0]["o"]) if bars else None


def symbols(und, spot, day):
    """OCC symbols of the weekday expiries in [day, day + 7] and strikes within +-5 % of the spot."""
    exps = [day + dt.timedelta(days=k) for k in range(0, nf.DTE_MAX + 1) if (day + dt.timedelta(days=k)).weekday() < 5]
    lo, hi = spot * (1 - nf.BAND), spot * (1 + nf.BAND)
    step = 0.5 if und in GLD_HALF else 1.0
    strikes = [s * step for s in range(math.ceil(lo / step), math.floor(hi / step) + 1)]
    return [f"{und}{e.strftime('%y%m%d')}{cp}{int(round(k * 1000)):08d}" for e in exps for cp in "CP" for k in strikes]


def day_rows(und, day):
    spot = day_open(und, day)
    if not spot:
        return None, 0
    open_ts = nf.session_open(day)
    close_ts = dt.datetime.combine(day, dt.time(16, 15), nf.ET).timestamp()
    tr = nf.trades(symbols(und, spot, day), open_ts, close_ts)
    last, agg = {}, {}
    for sym, ts, px, sz, cond in tr:                       # the same rule as the live job (netflow.py)
        if cond and cond[0] in nf.MULTI_LEG:
            continue
        prev = last.get(sym)
        side = 0 if prev is None else 1 if px > prev[0] else -1 if px < prev[0] else prev[1]
        last[sym] = [px, side]
        if side == 0:
            continue
        put = sym[len(sym) - 9] == "P"
        b = agg.setdefault(int(ts) // BUCKET * BUCKET, [0.0] * 6 + [0])
        b[(2 if put else 0) + (0 if side > 0 else 1)] += px * sz * 100
        b[5 if put else 4] += sz
        b[6] += 1
    rows = []
    for bt in range(int(open_ts) // BUCKET * BUCKET, int(close_ts), BUCKET):
        v = agg.get(bt, [0.0] * 6 + [0])
        rows.append({"utc": dt.datetime.fromtimestamp(bt, nf.UTC).strftime("%Y-%m-%d %H:%M"), "und": und, "spot": f"{spot:.2f}",
                     **{c: str(round(x)) for c, x in zip(COLS[3:], v)}})
    return rows, len(tr)


def read(path):
    out = {}
    try:
        with open(path) as f:
            for r in csv.DictReader(f):
                if r.get("utc") and r.get("und"):
                    out[(r["utc"], r["und"])] = r
    except OSError:
        pass
    return out


def ny_day(utc_txt):
    t = dt.datetime.strptime(utc_txt, "%Y-%m-%d %H:%M").replace(tzinfo=nf.UTC)
    return t.astimezone(nf.ET).date()


def compare(bf, live, days):
    """Per day and ETF: the day's bulls - bears premium and the correlation of the 5-min net flow, archive vs live."""
    for d in days:
        for und in nf.UNDS:
            a, b = {}, {}
            for (u, n), r in bf.items():
                if n == und and ny_day(u) == d:
                    a[u] = (float(r["call_buy"]) + float(r["put_sell"])) - (float(r["call_sell"]) + float(r["put_buy"]))
            for (u, n), r in live.items():
                if n == und and ny_day(u) == d:
                    t = dt.datetime.strptime(u, "%Y-%m-%d %H:%M")
                    k = (t - dt.timedelta(minutes=t.minute % 5)).strftime("%Y-%m-%d %H:%M")
                    b[k] = b.get(k, 0) + (float(r["call_buy"]) + float(r["put_sell"])) - (float(r["call_sell"]) + float(r["put_buy"]))
            ks = sorted(set(a) & set(b))
            if len(ks) < 10:
                print(f"check {d} {und}: too few common buckets ({len(ks)})")
                continue
            x, y = [a[k] for k in ks], [b[k] for k in ks]
            mx, my = sum(x) / len(x), sum(y) / len(y)
            sx = math.sqrt(sum((v - mx) ** 2 for v in x)) or 1
            sy = math.sqrt(sum((v - my) ** 2 for v in y)) or 1
            corr = sum((p - mx) * (q - my) for p, q in zip(x, y)) / sx / sy
            print(f"check {d} {und}: day net archive {sum(x) / 1e6:+.1f}M vs live {sum(y) / 1e6:+.1f}M, 5-min correlation {corr:.2f} ({len(ks)} buckets)")


def main():
    out_dir = os.environ.get("OUT", "site")
    os.makedirs(out_dir, exist_ok=True)
    t0 = time.time()
    max_s = float(os.environ.get("MAX_MIN", "300")) * 60
    want = int(os.environ.get("DAYS", "20"))
    bf = read(os.environ.get("PREV_BF", ""))
    have = {ny_day(u) for (u, _) in bf}
    check = [dt.date.fromisoformat(x) for x in os.environ.get("CHECK_DAYS", "").split(",") if x.strip()]
    live = read(os.environ.get("LIVE", ""))
    live_days = {ny_day(u) for (u, _) in live}
    # back from the day before the oldest one already archived, or before the oldest the live job has (those days
    # are its own, recorded live), or from yesterday
    first = min(have) if have else min(live_days) if live_days else dt.datetime.now(nf.ET).date()
    start = first - dt.timedelta(days=1)
    todo = list(dict.fromkeys(check)) + [start - dt.timedelta(days=k) for k in range(0, want * 2 + 10)]
    done = 0
    for day in todo:
        if day.weekday() >= 5 or (day not in check and (day in have or day in live_days)):
            continue
        if day not in check and done >= want:
            break
        if time.time() - t0 > max_s:
            print(f"time is up after {done} days: the rest next run")
            break
        got = False
        for und in nf.UNDS:
            try:
                rows, n = day_rows(und, day)
            except Exception as e:
                print(f"{day} {und}: {e}")
                continue
            if rows is None:
                break                                      # no session that day
            got = True
            for r in rows:
                bf[(r["utc"], r["und"])] = r
            print(f"{day} {und}: {n} trades, {sum(1 for r in rows if r['trades'] != '0')} buckets with trades", flush=True)
        if got and day not in check:
            done += 1
    if check:
        compare(bf, live, check)
        for k in [k for k in bf if ny_day(k[0]) in set(check)]:   # the checked days stay out of the archive file
            del bf[k]                                               # (the live records cover them)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLS, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(bf[k] for k in sorted(bf))
    open(os.path.join(out_dir, "netflow_bf.csv"), "w").write(buf.getvalue())
    days = sorted({ny_day(u) for (u, _) in bf})
    print(f"netflow_bf.csv: {len(bf)} rows, {len(days)} days" + (f" ({days[0]} - {days[-1]})" if days else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
