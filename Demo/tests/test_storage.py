"""T05 adapter tests. No network or PostgreSQL required for unit tests."""
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage


class StorageTest(unittest.TestCase):
    def test_row_contract(self):
        row = storage.Row(("id", "value"), (17, "London"))
        self.assertEqual(row[0], 17)
        self.assertEqual(row["value"], "London")
        self.assertEqual(tuple(row), (17, "London"))
        self.assertEqual(dict(row), {"id": 17, "value": "London"})
        self.assertEqual(len(row), 2)
        with self.assertRaises(KeyError):
            row["missing"]

    def test_default_and_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(storage.postgres_enabled())
        with mock.patch.dict(os.environ, {"IACD_DB_BACKEND": "postgres"}):
            self.assertTrue(storage.postgres_enabled())

    def test_sqlite_insert_and_rollback(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, value TEXT)")
        self.assertEqual(storage.insert_id(conn, "INSERT INTO t(value) VALUES (?)", ("x?",)), 1)
        self.assertIs(storage.recover_connection(conn), conn)
        self.assertEqual(conn.execute("SELECT count(*) FROM t").fetchone()[0], 0)

    def test_postgres_parameters_and_returning(self):
        raw = mock.Mock()
        raw.execute.return_value.fetchone.return_value = (42,)
        conn = storage.PostgresConnection(raw)
        self.assertTrue(storage.is_postgres(conn))
        result = storage.insert_id(conn, "INSERT INTO t(value) VALUES (?)", ("London? %",))
        self.assertEqual(result, 42)
        raw.execute.assert_called_once_with("INSERT INTO t(value) VALUES (%s) RETURNING id", ("London? %",))
        conn.executemany("INSERT INTO t(value) VALUES (?)", [("a",), ("b",)])
        raw.cursor.return_value.executemany.assert_called_once_with(
            "INSERT INTO t(value) VALUES (%s)", [("a",), ("b",)])
        self.assertIsNone(storage.recover_connection(conn))
        raw.close.assert_called_once()

    def test_postgres_connection_settings(self):
        driver = mock.Mock()
        with mock.patch.dict(sys.modules, {"psycopg": driver}), mock.patch.dict(
                os.environ, {"POSTGRES_HOST": "postgres", "POSTGRES_PASSWORD": "pass:@/"}):
            conn = storage.connect_postgres(readonly=True)
        self.assertTrue(storage.is_postgres(conn))
        self.assertEqual(driver.connect.call_args.kwargs["password"], "pass:@/")
        self.assertTrue(driver.connect.return_value.read_only)


if __name__ == "__main__":
    unittest.main()
