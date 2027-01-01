"""Dark pool blocks (off-exchange prints) of the ETFs behind the app's indices and gold, from the free Alpaca plan.

Alpaca's SIP trades (free plan: older than 15 minutes) carry the venue; "D" is FINRA's trade reporting facility - trades
done away from the exchanges (dark pools, internalisers). A print of a large notional (size x price) is a level where
big size changed hands - no side, no direction (Skylit Academy, "Reading The Dark Pool Prints"). The app draws the
largest ones of the last N days as levels ("DP $2.2B · 5/15").

For each ETF and each trading day not in the file yet (going back DAYS days), every trade of the day is paged through
and the off-exchange prints of at least MIN_NOTIONAL are kept. Stops after MAX_MIN minutes (run again to go on).
Out: darkpool.csv  utc,sym,price,size,notional  (the last KEEP_DAYS days)
Env: ALPACA_KEY_ID, ALPACA_SECRET; PREV (the previous darkpool.csv); DAYS; MAX_MIN; OUT (folder, default site)."""
import csv, io, json, os, sys, time, urllib.error, urllib.parse, urllib.request
import datetime as dt
from zoneinfo import ZoneInfo

SYMS = {"SPY": 20e6, "QQQ": 20e6, "GLD": 5e6, "DIA": 5e6}   # the smallest notional kept per ETF
KEEP_DAYS = 200
PAUSE = 0.6   # seconds between pages (~100 requests / min at most)
ET, UTC = ZoneInfo("America/New_York"), dt.timezone.utc
KEY, SECRET = os.environ.get("ALPACA_KEY_ID", "").strip(), os.environ.get("ALPACA_SECRET", "").strip()
COLS = ["utc", "sym", "price", "size", "notional"]


def get(path, params, tries=4):
    url = "https://data.alpaca.markets" + path + "?" + urllib.parse.urlencode(params)
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(3 * (i + 1))
                continue
            raise
        except Exception:
            time.sleep(3 * (i + 1))
    raise RuntimeError("alpaca: no answer for " + path)


def day_blocks(sym, day, min_n, deadline):
    """The off-exchange prints of one ETF on one day (the whole day, 04:00-20:00 New York): (rows, trades, pages, done)."""
    start = dt.datetime.combine(day, dt.time(4, 0), ET).astimezone(UTC)
    end = dt.datetime.combine(day, dt.time(20, 0), ET).astimezone(UTC)
    p = {"symbols": sym, "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
         "limit": 10000, "feed": "sip"}
    rows, n, pages, tok = [], 0, 0, None
    while True:
        if time.time() > deadline:
            return rows, n, pages, False
        j = get("/v2/stocks/trades", {**p, **({"page_token": tok} if tok else {})})
        pages += 1
        time.sleep(PAUSE)   # the same Alpaca key serves the GEX job: stay well under the free plan's 200 requests / min
        for t in (j.get("trades") or {}).get(sym, []):
            n += 1
            if t.get("x") != "D":
                continue
            px, sz = float(t["p"]), float(t["s"])
            if px * sz >= min_n:
                rows.append({"utc": t["t"][:19].replace("T", " "), "sym": sym, "price": f"{px:.2f}", "size": str(int(sz)),
                             "notional": str(round(px * sz))})
        tok = j.get("next_page_token")
        if not tok:
            return rows, n, pages, True


def main():
    out_dir = os.environ.get("OUT", "site")
    os.makedirs(out_dir, exist_ok=True)
    days = int(os.environ.get("DAYS", "1") or 1)
    deadline = time.time() + float(os.environ.get("MAX_MIN", "300") or 300) * 60
    have, rows = set(), []
    try:
        for r in csv.DictReader(open(os.environ.get("PREV", ""))):
            rows.append(r)
    except OSError:
        pass
    try:
        have = set(json.load(open(os.environ.get("PREV_DONE", ""))))
    except (OSError, ValueError):
        have = set()
    # the trading days to do: from yesterday back (today's trades are not all in yet)
    todo, d = [], dt.datetime.now(ET).date() - dt.timedelta(days=1)
    while len(todo) < days:
        if d.weekday() < 5:
            todo.append(d)
        d -= dt.timedelta(days=1)
    for day in todo:
        for sym, min_n in SYMS.items():
            key = f"{day.isoformat()}:{sym}"
            if key in have:
                continue
            t0 = time.time()
            got, n, pages, done = day_blocks(sym, day, min_n, deadline)
            print(f"{day} {sym}: {n} trades in {pages} pages, {time.time() - t0:.0f} s, {len(got)} off-exchange blocks >= ${min_n / 1e6:.0f}M"
                  + ("" if done else " - stopped (time)"))
            if not done:
                break
            rows += got
            have.add(key)
            for r in sorted(got, key=lambda r: -float(r["notional"]))[:3]:
                print(f"    {r['utc']}  {r['price']} x {r['size']} = ${float(r['notional']) / 1e6:.1f}M")
        if time.time() > deadline:
            break
    cut = (dt.datetime.now(UTC) - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    uniq = {(r["utc"], r["sym"], r["price"], r["size"]): r for r in rows if r["utc"] >= cut}
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLS, lineterminator="\n")
    w.writeheader()
    w.writerows(uniq[k] for k in sorted(uniq))
    open(os.path.join(out_dir, "darkpool.csv"), "w").write(buf.getvalue())
    json.dump(sorted(k for k in have if k[:10] >= cut), open(os.path.join(out_dir, "darkpool_done.json"), "w"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
