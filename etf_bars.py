"""1-minute bars of the ETFs (SPY / QQQ / DIA / GLD) from Alpaca's archive, for studying indicator signals offline
(QQQ moves as US100, SPY as US500, DIA as US30, GLD as gold). The consolidated tape (feed sip: allowed on the free
plan for anything older than 15 minutes), 9:00-16:30 New York only.
Out: etf_1m.csv.gz  t,und,o,h,l,c,v  (t: unix seconds of the bar's start)
Env: ALPACA_KEY_ID, ALPACA_SECRET; MONTHS (default 6), OUT (folder)."""
import csv, gzip, io, os, sys
import datetime as dt

import netflow as nf


def main():
    out_dir = os.environ.get("OUT", "site")
    os.makedirs(out_dir, exist_ok=True)
    months = int(os.environ.get("MONTHS", "6"))
    end = dt.datetime.now(nf.UTC) - dt.timedelta(minutes=20)
    start = end - dt.timedelta(days=31 * months)
    rows = []
    for und in nf.UNDS:
        tok, n = None, 0
        for _ in range(2000):
            p = {"timeframe": "1Min", "start": nf.iso(start.timestamp()), "end": nf.iso(end.timestamp()), "feed": "sip", "limit": 10000, "adjustment": "raw"}
            if tok:
                p["page_token"] = tok
            j = nf.get(f"/v2/stocks/{und}/bars", p, tries=12)
            for b in j.get("bars") or []:
                t = dt.datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                ny = t.astimezone(nf.ET)
                m = ny.hour * 60 + ny.minute
                if 540 <= m < 990:
                    rows.append((int(t.timestamp()), und, b["o"], b["h"], b["l"], b["c"], b["v"]))
                    n += 1
            tok = j.get("next_page_token")
            if not tok:
                break
        print(f"{und}: {n} bars", flush=True)
    rows.sort(key=lambda r: (r[1], r[0]))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["t", "und", "o", "h", "l", "c", "v"])
    w.writerows(rows)
    with gzip.open(os.path.join(out_dir, "etf_1m.csv.gz"), "wt") as f:
        f.write(buf.getvalue())
    print(f"etf_1m.csv.gz: {len(rows)} bars, {start:%Y-%m-%d} - {end:%Y-%m-%d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
