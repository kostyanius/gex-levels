"""Archive of the logs on the `data` branch (which is overwritten on every run and keeps only the last days of each log):
every new row of levels_log / node_arch / node_log / gvwap_log / flow_log / oi_log appended to archive/<log>/<YYYY-MM>.csv
on the `archive` branch - normal commits, never force-pushed, so nothing is lost. The first column is the time (ms or
'YYYY-MM-DD HH:MM' UTC); a row is new when its time is after the last one archived for that log."""
import csv, datetime as dt, io, os, sys, urllib.request

REPO = os.environ.get("REPO", "kostyanius/gex-levels")
LOGS = ["levels_log.csv", "node_arch.csv", "node_log.csv", "gvwap_log.csv", "flow_log.csv", "oi_log.csv"]


def ts(v):
    v = v.strip()
    if v.isdigit():
        return int(v)
    try:
        return int(dt.datetime.strptime(v, "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    except ValueError:
        return None


def main(root="."):
    added = 0
    for name in LOGS:
        try:
            txt = urllib.request.urlopen(f"https://raw.githubusercontent.com/{REPO}/data/{name}", timeout=60).read().decode()
        except Exception as e:  # noqa: BLE001
            print(f"{name}: not read ({e})"); continue
        lines = [x for x in txt.splitlines() if x.strip()]
        if len(lines) < 2:
            continue
        head, rows = lines[0], lines[1:]
        d = os.path.join(root, "archive", name[:-4]); os.makedirs(d, exist_ok=True)
        # the last archived time of this log: the newest month file's last row
        months = sorted(f for f in os.listdir(d) if f.endswith(".csv"))
        last = None
        for f in reversed(months):
            prev = [x for x in open(os.path.join(d, f), encoding="utf-8").read().splitlines()[1:] if x.strip()]
            if prev:
                last = ts(prev[-1].split(",", 1)[0]); break
        new = {}
        for r in rows:
            t = ts(r.split(",", 1)[0])
            if t is None or (last is not None and t <= last):
                continue
            m = dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).strftime("%Y-%m")
            new.setdefault(m, []).append(r)
        for m, rs in new.items():
            p = os.path.join(d, m + ".csv"); fresh = not os.path.exists(p)
            with open(p, "a", encoding="utf-8") as f:
                if fresh:
                    f.write(head + "\n")
                f.write("\n".join(rs) + "\n")
            added += len(rs)
        print(f"{name}: +{sum(len(v) for v in new.values())}")
    print("added", added)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
