"""One-off probe: does the free Alpaca plan give historical option trades (for a net flow by trade)?
Prints, for the most traded QQQ / SPY contracts of the last session: number of trades, the fields, a few samples."""
import json, os, sys, urllib.request, urllib.error, datetime as dt
K, S = os.environ["ALPACA_KEY_ID"].strip(), os.environ["ALPACA_SECRET"].strip()
def get(url):
    req = urllib.request.Request(url, headers={"APCA-API-KEY-ID": K, "APCA-API-SECRET-KEY": S, "accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, e.read().decode(errors="replace")[:300]
D = "https://data.alpaca.markets"
for und in ["QQQ", "SPY"]:
    code, snap = get(f"{D}/v1beta1/options/snapshots/{und}?feed=indicative&limit=1000")
    print(und, "snapshots:", code, (len(snap.get("snapshots", {})) if isinstance(snap, dict) else snap))
    if code != 200: continue
    vols = sorted(((v.get("dailyBar") or {}).get("v", 0), s, (v.get("dailyBar") or {}).get("t")) for s, v in snap["snapshots"].items())[-4:]
    print("  top by volume:", vols)
    day = (vols[-1][2] or "")[:10]
    syms = ",".join(s for _, s, _ in vols)
    for feed in ["", "&feed=indicative", "&feed=opra"]:
        code, tr = get(f"{D}/v1beta1/options/trades?symbols={syms}&start={day}T14:30:00Z&end={day}T21:00:00Z&limit=10000{feed}")
        if code != 200: print(f"  trades{feed or ' (default)'}: HTTP {code} {tr}"); continue
        t = tr.get("trades", {})
        print(f"  trades{feed or ' (default)'}: 200, per symbol:", {s: len(v) for s, v in t.items()}, "next page:", bool(tr.get("next_page_token")))
        for s, v in list(t.items())[:1]:
            print("   sample", s, v[:3], "...", v[-2:])
    code, q = get(f"{D}/v1beta1/options/quotes?symbols={vols[-1][1]}&start={day}T15:00:00Z&end={day}T15:01:00Z&limit=5")
    print("  historical quotes:", code, str(q)[:200])
    code, b = get(f"{D}/v1beta1/options/bars?symbols={vols[-1][1]}&timeframe=5Min&start={day}T14:30:00Z&end={day}T21:00:00Z&limit=100")
    print("  5-min bars:", code, (len(b.get("bars", {}).get(vols[-1][1], [])) if isinstance(b, dict) else b))
