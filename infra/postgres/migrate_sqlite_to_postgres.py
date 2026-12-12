"""T05: import two frozen SQLite copies into the PostgreSQL of one Compose project
(--project; default iacd-t05, the development cutover; iacd on the final deployment).

Uses only Python's standard library and psql in the existing Compose service.
No database port is published. Source databases are opened immutable/read-only.
The entire import is transactional. Existing tables are refused unless --empty-schema
is explicitly passed and all expected tables are empty.
"""
from __future__ import annotations

import argparse
import hashlib
import math
from contextlib import ExitStack, closing
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = Path(__file__).with_name("schema.sql")
DEFAULT_PROJECT = "iacd-t05"
BUS_TABLES = (
    "raw_payloads", "vehicle_observations", "route_stops", "route_geometry",
    "countdown_snapshots", "countdown_predictions", "line_disruptions",
    "vehicle_matches", "observed_arrivals",
)
API_TABLES = ("predictions", "alerts")
OPTIONAL = {"vehicle_matches", "observed_arrivals"}


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def open_snapshot(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValueError(f"Snapshot missing: {path}")
    # Only use frozen sqlite3.backup copies, not live files or copies of a WAL DB.
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(path) + suffix).exists():
            raise ValueError(f"SQLite sidecar found: {path}{suffix}; create a fresh backup")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def copy_field(value) -> str:
    """PostgreSQL COPY TEXT: distinguish NULL, empty text and literal backslashes."""
    if value is None:
        return r"\N"
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if not isinstance(value, (str, int, float)):
        raise ValueError(f"Unexpected SQLite value type: {type(value).__name__}")
    s = str(value)
    if "\x00" in s:
        raise ValueError("NUL in SQLite text cannot be imported into PostgreSQL")
    return (s.replace("\\", "\\\\").replace("\t", r"\t").replace("\n", r"\n")
             .replace("\r", r"\r"))


def schema_columns(schema: str) -> dict[str, list[str]]:
    """Read column names from our explicit, one-column-per-line schema file."""
    result = {}
    for match in re.finditer(r"CREATE TABLE public\.(\w+) \(\n(.*?)\n\);", schema, re.S):
        result[match[1]] = [line.strip().split()[0] for line in match[2].splitlines()
                            if line.strip() and not line.lstrip().startswith("UNIQUE(")]
    if set(result) != set(BUS_TABLES + API_TABLES):
        raise ValueError("Schema must contain exactly the eleven T05 tables")
    return result


def plan(conn: sqlite3.Connection, tables: tuple[str, ...], expected: dict) -> list[dict]:
    found = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found -= {name for name in found if name.startswith("sqlite_")}
    unexpected = found - set(tables)
    missing = set(tables) - found - OPTIONAL
    if unexpected or missing:
        raise ValueError(f"Unexpected tables: {sorted(unexpected)}; missing tables: {sorted(missing)}")
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite source contains orphan foreign keys")
    seq = dict(conn.execute("SELECT name, seq FROM sqlite_sequence")) if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else {}
    items = []
    for table in tables:
        pk = "observation_id" if table == "vehicle_matches" else "id"
        if table not in found:
            items.append(dict(table=table, columns=[], pk=pk, count=0, low=None, high=None, seq=0))
            continue
        columns = [r[1] for r in conn.execute(f"PRAGMA table_info({ident(table)})")]
        if set(columns) != set(expected[table]):
            raise ValueError(f"{table}: schema differs from d4d2d21. "
                             f"Missing={sorted(set(expected[table])-set(columns))}; "
                             f"extra={sorted(set(columns)-set(expected[table]))}")
        count, low, high = conn.execute(
            f"SELECT COUNT(*), MIN({ident(pk)}), MAX({ident(pk)}) FROM {ident(table)}").fetchone()
        items.append(dict(table=table, columns=expected[table], pk=pk, count=count,
                          low=low, high=high, seq=max(int(seq.get(table, 0) or 0), int(high or 0))))
    return items


def send(out, sql: str) -> None:
    out.write(sql.encode("utf-8"))


def write_import(out, schema: str, sources: list, source_hashes: dict[Path, str],
                 empty_schema: bool = False) -> None:
    # psql ON_ERROR_STOP + explicit transaction. A disconnect before COMMIT rolls back.
    send(out, "BEGIN;\nSET LOCAL client_encoding TO 'UTF8';\nSET LOCAL lock_timeout = '5s';\n")
    if empty_schema:
        # Lock every expected table and refuse any nonempty destination before COPY.
        tables = BUS_TABLES + API_TABLES
        send(out, "LOCK TABLE " + ", ".join("public." + ident(t) for t in tables)
             + " IN ACCESS EXCLUSIVE MODE;\n")
        expected = schema_columns(schema)
        for table in tables:
            target = "public." + ident(table)
            cols = ", ".join("'" + c + "'" for c in expected[table])
            send(out, f"DO $$ BEGIN IF (SELECT array_agg(column_name::text ORDER BY ordinal_position) "
                      f"FROM information_schema.columns WHERE table_schema = 'public' AND table_name = '{table}') "
                      f"IS DISTINCT FROM ARRAY[{cols}]::text[] THEN RAISE EXCEPTION 'Unexpected schema for {table}'; "
                      f"END IF; IF EXISTS (SELECT 1 FROM {target}) THEN "
                      f"RAISE EXCEPTION 'Destination table {table} is not empty'; END IF; END $$;\n")
    else:
        # No IF NOT EXISTS: refuse a schema that has already been created.
        send(out, schema + "\n")
    for conn, items in sources:
        for item in items:
            table, cols, pk = item["table"], item["columns"], item["pk"]
            target = "public." + ident(table)
            if cols:
                columns = ", ".join(map(ident, cols))
                send(out, f"COPY {target} ({columns}) FROM STDIN;\n")
                cursor = conn.execute(f"SELECT {columns} FROM {ident(table)} ORDER BY {ident(pk)}")
                while rows := cursor.fetchmany(2000):
                    send(out, "".join("\t".join(map(copy_field, row)) + "\n" for row in rows))
                send(out, "\\.\n")
            if pk == "id":
                seq = item["seq"]
                # ALTER ... RESTART is transactional, unlike setval on existing sequences.
                send(out, f"ALTER TABLE {target} ALTER COLUMN id RESTART WITH {max(1, seq + 1)};\n")
            # Counts and ID range are checked inside the transaction, before COMMIT.
            low = "NULL" if item["low"] is None else str(int(item["low"]))
            high = "NULL" if item["high"] is None else str(int(item["high"]))
            send(out, f"DO $$ BEGIN IF (SELECT count(*) FROM {target}) <> {item['count']} "
                      f"OR (SELECT min({ident(pk)}) FROM {target}) IS DISTINCT FROM {low}::bigint "
                      f"OR (SELECT max({ident(pk)}) FROM {target}) IS DISTINCT FROM {high}::bigint "
                      f"THEN RAISE EXCEPTION 'Verification failed for {table}'; END IF; END $$;\n")
            send(out, f"SELECT '{table}' AS table_name, count(*) AS rows FROM {target};\n")
    for path, before in source_hashes.items():
        if digest(path) != before:
            raise ValueError(f"Snapshot changed during import: {path.name}")
    send(out, "COMMIT;\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-dir", required=True, type=Path,
                        help="directory containing frozen bus_data.db and predictions.db")
    parser.add_argument("--check-only", action="store_true", help="validate source files without Docker")
    parser.add_argument("--empty-schema", action="store_true",
                        help="load an already initialized, entirely empty T05 schema; stop all clients first")
    parser.add_argument("--project", default=DEFAULT_PROJECT,
                        help=f"Compose project whose postgres service receives the import "
                             f"(default {DEFAULT_PROJECT}); its volume must be <project>_postgres-data")
    args = parser.parse_args()
    project = args.project
    folder = args.snapshot_dir.resolve()
    schema = SCHEMA.read_text(encoding="utf-8")
    expected = schema_columns(schema)
    with ExitStack() as stack:
        sources, hashes = [], {}
        for filename, tables in (("bus_data.db", BUS_TABLES), ("predictions.db", API_TABLES)):
            path = folder / filename
            conn = stack.enter_context(closing(open_snapshot(path)))
            hashes[path] = digest(path)
            items = plan(conn, tables, expected)
            sources.append((conn, items))
            print(f"{filename} SHA-256: {hashes[path]}", flush=True)
            for item in items:
                print(f"  {item['table']}: {item['count']} rows", flush=True)
        print(f"Total: {sum(item['count'] for _, items in sources for item in items)} rows", flush=True)
        if args.check_only:
            print("Source checks passed; no PostgreSQL changes.")
            return 0
        # Guard against the unexpected globally named volume observed during setup.
        container_id = subprocess.check_output(
            ["docker", "compose", "-p", project, "ps", "-q", "postgres"], cwd=ROOT, text=True).strip()
        if not container_id or "\n" in container_id:
            raise ValueError(f"Expected exactly one running postgres service in {project}")
        mounts = subprocess.check_output(
            ["docker", "inspect", "--format", '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{println .Name}}{{end}}{{end}}', container_id],
            cwd=ROOT, text=True).strip()
        if mounts != f"{project}_postgres-data":
            raise ValueError(f"Refusing import: expected {project}_postgres-data, got {mounts!r}")
        cmd = ["docker", "compose", "-p", project, "exec", "-T", "postgres", "sh", "-c",
               'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -h 127.0.0.1 '
               '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f -']
        with subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.PIPE) as proc:
            try:
                write_import(proc.stdin, schema, sources, hashes, args.empty_schema)
                proc.stdin.close()
            except BaseException:
                # No COMMIT is sent on a source-side failure; psql connection closes.
                proc.kill()
                proc.wait()
                raise
            if proc.wait() != 0:
                raise RuntimeError("psql failed; inspect output before retrying")
        print("Import committed; row counts and primary-key ranges verified.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, sqlite3.Error, OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"T05 migration failed: {exc}", file=sys.stderr)
        sys.exit(1)
