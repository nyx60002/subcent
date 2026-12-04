"""Append-only guarantees for the semantic audit log (issue #6)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from subcent import Subcent


class AppendOnlyAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / "audit.db")
        self.guard = Subcent(max_per_tx=10.0, daily_budget=100.0, db_path=self.db_path)

        @self.guard.protect
        def pay(amount: float, recipient: str, rationale: str) -> str:
            return f"paid:{amount}"

        self.pay = pay
        self.pay(5.0, "stripe.com", "legitimate test payment")

    def _rows(self) -> list[tuple]:
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT id, timestamp, amount, recipient, rationale, status, reason "
                "FROM audit_logs ORDER BY id"
            ).fetchall()

    def _reject(self, sql: str, params: tuple = ()) -> None:
        with sqlite3.connect(self.db_path) as conn:
            with self.assertRaises(sqlite3.IntegrityError) as raised:
                conn.execute(sql, params)
            self.assertIn("subcent", str(raised.exception).lower())

    def test_delete_of_an_audit_row_is_rejected(self) -> None:
        self.assertEqual(len(self._rows()), 1)
        self._reject("DELETE FROM audit_logs WHERE id = ?", (1,))
        self.assertEqual(len(self._rows()), 1)

    def test_amount_edit_is_rejected(self) -> None:
        self._reject("UPDATE audit_logs SET amount = 999.0 WHERE id = 1")
        self.assertEqual(self._rows()[0][2], 5.0)

    def test_recipient_and_timestamp_edits_are_rejected(self) -> None:
        self._reject("UPDATE audit_logs SET recipient = 'attacker.test' WHERE id = 1")
        self._reject("UPDATE audit_logs SET timestamp = '1999-01-01T00:00:00Z' WHERE id = 1")
        self.assertEqual(self._rows()[0][3], "stripe.com")

    def test_status_cannot_be_rewritten_to_blocked(self) -> None:
        self._reject("UPDATE audit_logs SET status = 'BLOCKED' WHERE id = 1")
        self.assertEqual(self._rows()[0][5], "APPROVED")

    def test_legitimate_pending_to_approved_transition_still_works(self) -> None:
        row = self._rows()[0]
        self.assertEqual(row[5], "APPROVED")
        self.assertEqual(row[6], "OK")

    def test_legitimate_pending_to_failed_transition_still_works(self) -> None:
        @self.guard.protect
        def failing(amount: float, recipient: str, rationale: str) -> None:
            raise ValueError("synthetic failure")

        with self.assertRaises(ValueError):
            failing(3.0, "stripe.com", "synthetic failure for tests")

        statuses = [row[5] for row in self._rows()]
        self.assertEqual(statuses.count("FAILED"), 1)
        self.assertIn("ValueError", self._rows()[-1][6])

    def test_init_is_idempotent_on_an_existing_database(self) -> None:
        Subcent(max_per_tx=10.0, daily_budget=100.0, db_path=self.db_path)
        with sqlite3.connect(self.db_path) as conn:
            triggers = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                "AND tbl_name = 'audit_logs' ORDER BY name"
            ).fetchall()
        self.assertEqual(len(triggers), 2)

    def test_existing_database_without_triggers_is_upgraded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            legacy = str(Path(directory) / "legacy.db")
            with sqlite3.connect(legacy) as conn:
                conn.execute(
                    "CREATE TABLE audit_logs ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, "
                    "amount REAL NOT NULL, recipient TEXT NOT NULL, rationale TEXT NOT NULL, "
                    "status TEXT NOT NULL, reason TEXT NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO audit_logs "
                    "(timestamp, amount, recipient, rationale, status, reason) "
                    "VALUES ('2026-01-01T00:00:00Z', 1.0, 'legacy', 'old row', 'APPROVED', 'OK')"
                )
            Subcent(max_per_tx=10.0, daily_budget=100.0, db_path=legacy)
            with sqlite3.connect(legacy) as conn:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("DELETE FROM audit_logs WHERE id = 1")


if __name__ == "__main__":
    unittest.main()
