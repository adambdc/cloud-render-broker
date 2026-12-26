"""Every state change and its event are one transaction, also inside another one."""
import dataclasses
import sqlite3
import unittest
from decimal import Decimal

from helpers import BrokerCase

from broker.models import Attempt


class Atomic(BrokerCase):
    def setUp(self):
        super().setUp()
        self.job = self.plan()
        self.db_ledger = self.ledger()

    def attempt(self, number=1):
        return Attempt(id=f"a{number}", job_id=self.job, shot_id="s01", number=number, manifest_hash="m",
                       shot_hash="s", state="reserved", provider="fake", reserved_usd=Decimal(1), limit_seconds=100)

    def reserved(self, number=1):
        attempt = self.attempt(number)
        self.db_ledger.insert_reserved(attempt)
        return attempt

    def break_events(self):
        self.db_ledger.db.execute("CREATE TEMP TRIGGER broken BEFORE INSERT ON events "
                                  "BEGIN SELECT RAISE(ABORT, 'no event'); END")

    def rows(self):
        """As another process sees them, so nothing uncommitted counts."""
        db = self.ledger().db
        return [[tuple(r) for r in db.execute(f"SELECT * FROM {table}")]
                for table in ("jobs", "approvals", "attempts", "events")]

    def changes(self, attempt):
        """Every method that changes a state, as (name, call)."""
        ledger = self.db_ledger
        return [
            ("set_state", lambda: ledger.set_state(self.job, "running")),
            ("add_approval", lambda: ledger.add_approval(self.job, "approve", "m", Decimal(1), Decimal(5), "test")),
            ("insert_reserved", lambda: ledger.insert_reserved(self.attempt(2))),
            ("mark_submitted", lambda: ledger.mark_submitted(attempt, "r1", 5.0)),
            ("mark_unknown", lambda: ledger.mark_unknown(attempt, "lost")),
            ("close_attempt", lambda: ledger.close_attempt(attempt, "failed", Decimal("0.5"))),
        ]

    def test_a_failed_event_undoes_the_change(self):
        attempt = self.reserved()
        self.break_events()
        before, in_memory = self.rows(), dataclasses.replace(attempt)
        for name, change in self.changes(attempt):
            with self.subTest(name):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "no event"):
                    change()
                self.assertFalse(self.db_ledger.db.in_transaction)
                self.assertEqual(self.rows(), before)
                self.assertEqual(attempt, in_memory)

    def test_a_failed_event_undoes_only_its_own_change_in_an_outer_transaction(self):
        attempt = self.reserved()
        self.break_events()
        _, approvals, attempts, events = self.rows()
        for name, change in self.changes(attempt):
            with self.subTest(name):
                with self.db_ledger.transaction():
                    self.db_ledger.db.execute("UPDATE jobs SET reason=?", (name,))
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "no event"):
                        change()
                jobs, *others = self.rows()
                self.assertEqual((jobs[0][4], jobs[0][5]), ("planned", name))
                self.assertEqual(others, [approvals, attempts, events])

    def test_an_outer_transaction_commits_or_undoes_everything(self):
        attempt = self.reserved()
        before = self.rows()
        with self.assertRaisesRegex(RuntimeError, "outer"):
            with self.db_ledger.transaction():
                for _, change in self.changes(attempt):
                    change()
                self.assertEqual(self.rows(), before)  # nothing is committed early
                raise RuntimeError("outer")
        self.assertEqual(self.rows(), before)
        with self.db_ledger.transaction():
            for _, change in self.changes(attempt):
                change()
        jobs, approvals, attempts, events = self.rows()
        self.assertEqual((jobs[0][4], len(approvals), [a[6] for a in attempts]),
                         ("running", 1, ["failed", "reserved"]))
        self.assertEqual(len(events), len(before[3]) + 6)

    def test_a_failure_two_levels_down_undoes_the_whole_middle_level(self):
        with self.db_ledger.transaction():
            self.db_ledger.event(self.job, "outer")
            try:
                with self.db_ledger.transaction():
                    self.db_ledger.event(self.job, "middle")
                    with self.db_ledger.transaction():
                        raise RuntimeError("inner")
            except RuntimeError:
                pass  # the outer transaction goes on and commits
        kinds = [r[0] for r in self.db_ledger.db.execute("SELECT kind FROM events")]
        self.assertIn("outer", kinds)
        self.assertNotIn("middle", kinds)

    def test_an_attempt_cannot_be_closed_as_open(self):
        attempt = self.reserved()
        before = self.rows()
        for state in ("reserved", "submitted", "unknown", "nonsense"):
            with self.subTest(state), self.assertRaisesRegex(ValueError, "cannot be closed as"):
                self.db_ledger.close_attempt(attempt, state, None)
        self.assertEqual((self.rows(), attempt.state), (before, "reserved"))


if __name__ == "__main__":
    unittest.main()
