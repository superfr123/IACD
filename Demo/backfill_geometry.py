"""One-off: repopulate route_geometry from cached TfL raw JSON."""
from pathlib import Path
import json
from collector import open_db, store_route_sequence

def main():
    conn = open_db()
    try:
        rows = conn.execute(
            """SELECT file_path, line_ref, direction, fetched_at
                 FROM raw_payloads
                WHERE source = 'tfl'
                ORDER BY id DESC"""
        ).fetchall()
        seen = set()
        for r in rows:
            key = (r["line_ref"], r["direction"])
            if key in seen:
                continue  # newer version already processed
            seen.add(key)
            path = Path(r["file_path"])
            if not path.exists():
                continue
            data = json.loads(path.read_bytes())
            n_stops, n_verts = store_route_sequence(
                conn, r["line_ref"], r["direction"], data, r["fetched_at"]
            )
            print(f"  {r['line_ref']}/{r['direction']}: "
                  f"{n_stops} stops, {n_verts} vertices")
    finally:
        conn.close()

if __name__ == "__main__":
    main()