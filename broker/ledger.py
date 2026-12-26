"""SQLite ledger. Holds the record of every job, approval, attempt and dollar."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from .models import (FAILED, KILLED, OPEN_STATES, RESERVED, SUBMITTED, SUCCEEDED, UNKNOWN, Attempt,
                     UsageError, redact, redact_json, usd_str)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, client_ref TEXT NOT NULL, source_path TEXT NOT NULL,
  manifest_hash TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS manifests (
  job_id TEXT NOT NULL REFERENCES jobs(id), hash TEXT NOT NULL, frozen_dir TEXT NOT NULL,
  estimate_usd TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (job_id, hash));
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
  kind TEXT NOT NULL CHECK (kind IN ('approve', 'resume')), manifest_hash TEXT NOT NULL,
  estimate_usd TEXT NOT NULL, cap_usd TEXT NOT NULL, method TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), shot_id TEXT NOT NULL,
  number INTEGER NOT NULL, manifest_hash TEXT NOT NULL, shot_hash TEXT NOT NULL, state TEXT NOT NULL,
  provider TEXT NOT NULL, provider_ref TEXT, reserved_usd TEXT NOT NULL, actual_usd TEXT,
  limit_seconds REAL NOT NULL, created_at REAL NOT NULL, submitted_at REAL, output_path TEXT,
  output_sha256 TEXT, error TEXT, live INTEGER NOT NULL DEFAULT 0, UNIQUE (job_id, shot_id, number));
CREATE TABLE IF NOT EXISTS qa_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL REFERENCES attempts(id),
  kind TEXT NOT NULL CHECK (kind IN ('auto', 'human')), passed INTEGER NOT NULL,
  details TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, kind TEXT NOT NULL, details TEXT NOT NULL,
  created_at REAL NOT NULL);
"""


def crb_home() -> Path:
    return Path(os.environ.get("CRB_HOME") or "~/.cloud-render-broker").expanduser().resolve()


# Takes the cost three times. One that is unreadable, or lower than what was recorded before, changes nothing.
_COST = "actual_usd=CASE WHEN ? IS NULL OR CAST(? AS REAL) < CAST(actual_usd AS REAL) THEN actual_usd ELSE ? END"


class Ledger:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.home / "ledger.sqlite3", isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA synchronous = FULL")
        self.db.executescript(_SCHEMA)
        if "live" not in {r["name"] for r in self.db.execute("PRAGMA table_info(attempts)")}:  # made before live runs
            self.db.execute("ALTER TABLE attempts ADD COLUMN live INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        """All or nothing. Inside another transaction it is a savepoint, which that one commits or rolls back."""
        if self.db.in_transaction:
            self._savepoints = getattr(self, "_savepoints", 0) + 1
            name = f"nested{self._savepoints}"  # unique, so each level undoes only its own changes
            nested = True
        else:
            name, nested = None, False
        self.db.execute(f"SAVEPOINT {name}" if nested else "BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute(f"RELEASE {name}" if nested else "COMMIT")
        except BaseException:
            if self.db.in_transaction:  # after some errors, such as a full disk, SQLite has rolled back by itself
                if nested:  # ROLLBACK TO keeps the savepoint, so release it as well
                    self.db.execute(f"ROLLBACK TO {name}")
                    self.db.execute(f"RELEASE {name}")
                else:
                    self.db.execute("ROLLBACK")
            raise

    def event(self, job_id: str | None, kind: str, **details) -> None:
        self.db.execute("INSERT INTO events (job_id, kind, details, created_at) VALUES (?,?,?,?)",
                        (job_id, kind, redact_json(details), time.time()))

    # --- jobs ---
    def job_dir(self, job_id: str) -> Path:
        return self.home / "jobs" / job_id

    def job(self, job_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise UsageError(f"no such job: {job_id}")
        return row

    def job_ids(self) -> list[str]:
        return [r["id"] for r in self.db.execute("SELECT id FROM jobs ORDER BY created_at, id")]

    def add_manifest(self, manifest, source_path: Path, job_id: str | None = None) -> str:
        """Freeze a manifest as a new job, or as a new version of an existing one (spend carries over)."""
        if job_id:
            self.job(job_id)
        new_id = job_id or f"job-{uuid.uuid4().hex[:12]}"
        frozen = self.job_dir(new_id) / "manifests" / manifest.hash[:16]
        manifest.freeze(frozen)
        now = time.time()
        with self.transaction():
            if job_id:
                self.db.execute(
                    "UPDATE jobs SET client_ref=?, source_path=?, manifest_hash=?, state='planned', reason=NULL "
                    "WHERE id=?", (manifest.client_ref, str(source_path), manifest.hash, job_id))
            else:
                self.db.execute("INSERT INTO jobs VALUES (?,?,?,?,'planned',NULL,?)",
                                (new_id, manifest.client_ref, str(source_path), manifest.hash, now))
            self.db.execute("INSERT OR REPLACE INTO manifests VALUES (?,?,?,?,?)",
                            (new_id, manifest.hash, str(frozen), usd_str(manifest.estimate_usd), now))
            self.event(new_id, "planned", manifest_hash=manifest.hash)
        return new_id

    def frozen_dir(self, job_id: str, manifest_hash: str) -> Path:
        row = self.db.execute("SELECT frozen_dir FROM manifests WHERE job_id=? AND hash=?",
                              (job_id, manifest_hash)).fetchone()
        return Path(row["frozen_dir"])

    def set_state(self, job_id: str, state: str, reason: str | None = None, *, unless_killed=False) -> bool:
        guard = " AND state != 'killed'" if unless_killed else ""
        with self.transaction():
            cur = self.db.execute(f"UPDATE jobs SET state=?, reason=? WHERE id=?{guard}", (state, reason, job_id))
            if cur.rowcount:
                self.event(job_id, "state", state=state, reason=reason)
        return bool(cur.rowcount)

    # --- approvals ---
    def add_approval(self, job_id: str, kind: str, manifest_hash: str, estimate: Decimal, cap: Decimal,
                     method: str) -> None:
        with self.transaction():
            self.db.execute(
                "INSERT INTO approvals (job_id, kind, manifest_hash, estimate_usd, cap_usd, method, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (job_id, kind, manifest_hash, usd_str(estimate), usd_str(cap), method, time.time()))
            self.event(job_id, kind, manifest_hash=manifest_hash, cap_usd=str(cap), method=method)

    def approval(self, job_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM approvals WHERE job_id=? AND kind='approve' "
                               "ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()

    def resumed(self, approval: sqlite3.Row) -> bool:
        """A yes past $40 belongs to one approval; a new approval needs its own yes."""
        return self.db.execute(
            "SELECT 1 FROM approvals WHERE job_id=? AND kind='resume' AND manifest_hash=? AND id>?",
            (approval["job_id"], approval["manifest_hash"], approval["id"])).fetchone() is not None

    # --- attempts ---
    def insert_reserved(self, attempt: Attempt) -> None:
        with self.transaction():
            self.db.execute(
                "INSERT INTO attempts (id, job_id, shot_id, number, manifest_hash, shot_hash, state, provider, "
                "reserved_usd, limit_seconds, live, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (attempt.id, attempt.job_id, attempt.shot_id, attempt.number, attempt.manifest_hash,
                 attempt.shot_hash, RESERVED, attempt.provider, usd_str(attempt.reserved_usd),
                 attempt.limit_seconds, int(attempt.live), time.time()))
            self.event(attempt.job_id, "reserved", attempt=attempt.id, usd=str(attempt.reserved_usd),
                       live=attempt.live)

    def attempts(self, job_id: str | None = None, shot_id: str | None = None,
                 states: tuple[str, ...] | None = None) -> list[Attempt]:
        """In the order they were made. Not by created_at: the clock can be set back."""
        sql, args = "SELECT * FROM attempts WHERE 1=1", []
        if job_id:
            sql, args = sql + " AND job_id=?", args + [job_id]
        if shot_id:
            sql, args = sql + " AND shot_id=?", args + [shot_id]
        if states:
            sql, args = sql + f" AND state IN ({','.join('?' * len(states))})", args + list(states)
        return [self._attempt(r) for r in self.db.execute(sql + " ORDER BY rowid", args)]

    def open_attempts(self, job_id: str | None = None) -> list[Attempt]:
        return self.attempts(job_id, states=OPEN_STATES)

    @staticmethod
    def _attempt(row: sqlite3.Row) -> Attempt:
        data = {k: row[k] for k in row.keys() if k != "created_at"}
        data["reserved_usd"] = Decimal(data["reserved_usd"])
        data["actual_usd"] = None if data["actual_usd"] is None else Decimal(data["actual_usd"])
        data["live"] = bool(data["live"])
        return Attempt(**data)

    def mark_submitted(self, attempt: Attempt, ref: str, now: float) -> None:
        with self.transaction():
            self.db.execute("UPDATE attempts SET state=?, provider_ref=?, submitted_at=COALESCE(submitted_at, ?) "
                            "WHERE id=?", (SUBMITTED, ref, now, attempt.id))
            self.event(attempt.job_id, "submitted", attempt=attempt.id, ref=ref)
        attempt.state, attempt.provider_ref = SUBMITTED, ref
        attempt.submitted_at = attempt.submitted_at or now

    def mark_unknown(self, attempt: Attempt, error: str, actual: Decimal | None = None) -> None:
        """Does nothing if another crb command has settled the attempt meanwhile: that result stands.
        `actual` is given when the remote job has ended and only its clip is still to be collected."""
        with self.transaction():
            cur = self.db.execute(
                f"UPDATE attempts SET state=?, error=?, {_COST} "
                f"WHERE id=? AND state IN ({','.join('?' * len(OPEN_STATES))})",
                (UNKNOWN, redact(error), *[usd_str(actual)] * 3, attempt.id, *OPEN_STATES))
            if cur.rowcount:
                self.event(attempt.job_id, "unknown", attempt=attempt.id, actual_usd=usd_str(actual), error=error)
        if cur.rowcount:
            attempt.state = UNKNOWN

    def close_attempt(self, attempt: Attempt, state: str, actual: Decimal | None, *, error: str | None = None,
                      output_path: str | None = None, output_sha256: str | None = None) -> None:
        """Finish an attempt. actual=None means the cost is unreadable: the full reservation stays held."""
        if state not in (SUCCEEDED, FAILED, KILLED):
            raise ValueError(f"an attempt cannot be closed as {state!r}")
        with self.transaction():
            self.db.execute(
                f"UPDATE attempts SET state=?, {_COST}, error=?, output_path=?, output_sha256=? WHERE id=?",
                (state, *[usd_str(actual)] * 3, redact(error) if error else None, output_path, output_sha256,
                 attempt.id))
            self.event(attempt.job_id, state, attempt=attempt.id, actual_usd=usd_str(actual), error=error)
        attempt.state, attempt.actual_usd = state, actual

    # --- money ---
    def spend(self, job_id: str) -> Decimal:
        return sum((a.actual_usd for a in self.attempts(job_id) if a.actual_usd is not None), Decimal(0))

    def reservations(self, job_id: str) -> Decimal:
        return sum((a.reserved_usd for a in self.attempts(job_id) if a.actual_usd is None), Decimal(0))

    def live_committed(self) -> Decimal:
        """Live spend plus held live reservations, over every job in this ledger."""
        return sum((a.reserved_usd if a.actual_usd is None else a.actual_usd
                    for a in self.attempts() if a.live), Decimal(0))

    # --- QA ---
    def add_qa(self, attempt_id: str, kind: str, passed: bool, details: dict) -> None:
        self.db.execute("INSERT INTO qa_results (attempt_id, kind, passed, details, created_at) VALUES (?,?,?,?,?)",
                        (attempt_id, kind, int(passed), redact_json(details), time.time()))

    def qa(self, attempt_id: str, kind: str) -> dict | None:
        row = self.db.execute("SELECT * FROM qa_results WHERE attempt_id=? AND kind=? ORDER BY id DESC LIMIT 1",
                              (attempt_id, kind)).fetchone()
        if row is None:
            return None
        try:
            details = json.loads(row["details"])
        except ValueError:  # an earlier version could store broken text; the verdict itself still counts
            details = {}
        return {"passed": bool(row["passed"]), **details}

    def current_render(self, job_id: str, shot_id: str, shot_hash: str) -> Attempt | None:
        """Newest successful render of the shot as it is specified now."""
        done = [a for a in self.attempts(job_id, shot_id, (SUCCEEDED,)) if a.shot_hash == shot_hash]
        return done[-1] if done else None

    def shot_status(self, job_id: str, shot_id: str, shot_hash: str) -> tuple[str, Attempt | None]:
        """pending | rendered | rejected | accepted. Accepted needs both the auto checks and a human pass."""
        render = self.current_render(job_id, shot_id, shot_hash)
        if render is None:
            return "pending", None
        auto, human = self.qa(render.id, "auto"), self.qa(render.id, "human")
        if (auto and not auto["passed"]) or (human and not human["passed"]):
            return "rejected", render
        return ("accepted" if auto and human else "rendered"), render
