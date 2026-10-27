"""
inspect_db.py — quick diagnostic dump of the SQLite DB populated by collector.py.

Run:  python inspect_db.py
Optionally:  python inspect_db.py --line 73
"""
import argparse
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent / "data" / "bus_data.db"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--line", default="38", help="Route to inspect (default 38)")
    args = ap.parse_args()

    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    line = args.line

    print(f"=== DB: {DB} ===")
    print()

    # 1) What columns does vehicle_observations actually have?
    print("--- Columns in vehicle_observations ---")
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(vehicle_observations)")]
    print("  ", cols)
    print()

    # 2) Row counts per table
    print("--- Row counts ---")
    for t in ["raw_payloads", "route_stops", "vehicle_observations"]:
        n = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:22s}: {n}")
    print()

    # 3) All observations for the requested line
    print(f"--- vehicle_observations where line_ref = '{line}' ---")
    rows = conn.execute(
        """SELECT vehicle_ref, line_ref, published_line_name, operator_ref,
                  direction_ref, recorded_at, latitude, longitude
             FROM vehicle_observations
            WHERE line_ref = ?
            ORDER BY vehicle_ref""",
        (line,),
    ).fetchall()
    for r in rows:
        print(f"  veh={r['vehicle_ref']!s:<10} "
              f"line={r['line_ref']!s:<4} "
              f"published={str(r['published_line_name']):<6} "
              f"dir={str(r['direction_ref']):<8} "
              f"lat={r['latitude']:.5f} lon={r['longitude']:.5f} "
              f"@{r['recorded_at']}")
    print(f"  total: {len(rows)} rows")
    print()

    # 4) Route bounds per direction (from TfL topology) — shows where route 38 ACTUALLY is
    print(f"--- route_stops bounds for line {line} ---")
    for direction in ("outbound", "inbound"):
        r = conn.execute(
            """SELECT MIN(latitude) AS min_lat, MAX(latitude) AS max_lat,
                      MIN(longitude) AS min_lon, MAX(longitude) AS max_lon,
                      COUNT(*) AS n
                 FROM route_stops WHERE line_ref = ? AND direction = ?""",
            (line, direction),
        ).fetchone()
        if r["n"]:
            print(f"  {direction:<9}: {r['n']:3d} stops | "
                  f"lat {r['min_lat']:.4f} – {r['max_lat']:.4f} | "
                  f"lon {r['min_lon']:.4f} – {r['max_lon']:.4f}")
    print()

    # 5) Distance check: for each vehicle, how far is it from the NEAREST route-38 stop?
    print(f"--- vehicle-to-route distance (sanity check) ---")
    stops = conn.execute(
        """SELECT latitude, longitude FROM route_stops WHERE line_ref = ?""",
        (line,),
    ).fetchall()
    if stops and rows:
        import math
        def hav(lat1, lon1, lat2, lon2):
            R = 6_371_000.0
            p1, p2 = math.radians(lat1), math.radians(lat2)
            dp = math.radians(lat2 - lat1)
            dl = math.radians(lon2 - lon1)
            a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
            return 2*R*math.asin(math.sqrt(a))
        for v in rows:  
            dmin = min(hav(v["latitude"], v["longitude"], s["latitude"], s["longitude"])
                       for s in stops)  
            status = "ON-ROUTE" if dmin < 500 else "OFF-ROUTE"
            print(f"  veh={v['vehicle_ref']!s:<10} "
                  f"min_dist_to_any_stop={dmin:8.1f}m  [{status}]")
    print()

    conn.close()

if __name__ == "__main__":
    main()