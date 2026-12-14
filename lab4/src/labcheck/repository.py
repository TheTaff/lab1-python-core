"""SQLite-журнал заданий, попыток, итоговых отчётов и решений преподавателя."""

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from time import time
from uuid import uuid4

from labcheck.errors import ConflictError
from labcheck.jobs import JobConfig, JobError, Outcome, TeacherDecision, digest, utc_now
from labcheck.models import AnalysisReport, Submission
from labcheck.parser import parse_dict


_SCHEMA = """
CREATE TABLE submissions (
    submission_id TEXT PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY,
    submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
    submission_hash TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    config TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'retry_wait', 'succeeded', 'failed')),
    attempt_no INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    error_code TEXT
);
CREATE TABLE attempts (
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    attempt_no INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'interrupted')),
    started_at REAL NOT NULL,
    duration_ms REAL,
    error_code TEXT,
    error_kind TEXT,
    retry_delay_seconds REAL,
    PRIMARY KEY (job_id, attempt_no)
);
CREATE TABLE reports (
    report_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),
    attempt_no INTEGER NOT NULL,
    payload TEXT NOT NULL,
    FOREIGN KEY (job_id, attempt_no) REFERENCES attempts(job_id, attempt_no)
);
CREATE TABLE decisions (
    decision_id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL REFERENCES reports(report_id),
    teacher_id TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('no_issue', 'needs_clarification', 'policy_violation')),
    rationale TEXT NOT NULL CHECK (outcome != 'policy_violation' OR length(trim(rationale)) > 0),
    created_at TEXT NOT NULL,
    feedback TEXT NOT NULL
);
CREATE INDEX jobs_status ON jobs(status);
CREATE INDEX decisions_report ON decisions(report_id);
PRAGMA user_version = 1;
"""

_ACTIVE = ("pending", "retry_wait", "running")


class SQLiteJournal:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != 1:
            with self.connect(write=True) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 1:
                    return
                existing = db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table'").fetchone()
                if version != 0 or existing:
                    raise JobError("incompatible_database", "для ЛР 4 создайте отдельную базу версии 1")
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def accept(self, submission: Submission) -> tuple[Submission, bool]:
        with self.connect(write=True) as db:
            existing = self._read_submission(db, submission.submission_id)
            if existing is not None:
                if existing.content_hash != submission.content_hash:
                    raise ConflictError("conflict", "этот submission_id уже занят", "submission_id")
                return existing, True
            payload = asdict(submission)
            payload["submitted_at"] = submission.submitted_at.isoformat()
            db.execute("INSERT INTO submissions VALUES (?, ?)",
                       (submission.submission_id, json.dumps(payload, ensure_ascii=False)))
            return submission, False

    @staticmethod
    def _read_submission(db: sqlite3.Connection, submission_id: str) -> Submission | None:
        row = db.execute("SELECT payload FROM submissions WHERE submission_id = ?", (submission_id,)).fetchone()
        return parse_dict(json.loads(row["payload"])) if row else None

    def submission(self, submission_id: str) -> Submission | None:
        with self.connect() as db:
            return self._read_submission(db, submission_id)

    def peer_ids(self, submission: Submission) -> tuple[str, ...]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT submission_id FROM submissions
                   WHERE submission_id != ? AND json_extract(payload, '$.assignment_id') = ?
                     AND json_extract(payload, '$.student_id') != ? ORDER BY submission_id""",
                (submission.submission_id, submission.assignment_id, submission.student_id),
            )
            return tuple(row["submission_id"] for row in rows)

    def enqueue(
        self, plans: Iterable[tuple[Submission, str, JobConfig]], correlation_id: str, queue_limit: int,
    ) -> tuple[list[str], list[dict]]:
        job_ids = []
        errors = []
        with self.connect(write=True) as db:
            size = db.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN (?, ?, ?)", _ACTIVE
            ).fetchone()[0]
            for submission, request_key, config in plans:
                encoded = config.encode()
                fingerprint = digest(replace(config, peer_ids=()).encode())
                existing = db.execute(
                    "SELECT * FROM jobs WHERE idempotency_key = ?", (request_key,)
                ).fetchone()
                if existing is not None:
                    if (existing["submission_id"], existing["submission_hash"], existing["config_hash"]) == (
                        submission.submission_id, submission.content_hash, fingerprint,
                    ):
                        job_ids.append(existing["job_id"])
                    else:
                        errors.append({"submission_id": submission.submission_id, "error_code": "conflict"})
                    continue
                if size >= queue_limit:
                    errors.append({"submission_id": submission.submission_id, "error_code": "queue_full"})
                    continue
                job_id = uuid4().hex
                db.execute(
                    """INSERT INTO jobs (job_id, submission_id, submission_hash, idempotency_key,
                        correlation_id, config, config_hash, status, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                    (job_id, submission.submission_id, submission.content_hash, request_key,
                     correlation_id, encoded, fingerprint, utc_now()),
                )
                job_ids.append(job_id)
                size += 1
        return list(dict.fromkeys(job_ids)), errors

    @staticmethod
    def _job(db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise JobError("unknown_job", "задание не найдено")
        return row

    def job(self, job_id: str) -> dict:
        with self.connect() as db:
            return dict(self._job(db, job_id))

    def pending_ids(self) -> list[str]:
        with self.connect() as db:
            rows = db.execute("SELECT job_id FROM jobs WHERE status IN ('pending', 'retry_wait') ORDER BY rowid")
            return [row["job_id"] for row in rows]

    def jobs(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM jobs ORDER BY rowid")]

    def start_attempt(self, job_id: str, now: float) -> int:
        with self.connect(write=True) as db:
            job = self._job(db, job_id)
            if job["error_code"] == "cancelled":
                return 0
            if job["status"] not in ("pending", "retry_wait"):
                raise JobError("invalid_transition", "для задания нельзя начать новую попытку")
            attempt = job["attempt_no"] + 1
            if attempt > JobConfig.decode(job["config"]).retry.max_attempts:
                raise JobError("invalid_transition", "лимит попыток исчерпан")
            db.execute("UPDATE jobs SET status = 'running', attempt_no = ?, error_code = NULL WHERE job_id = ?",
                       (attempt, job_id))
            db.execute(
                "INSERT INTO attempts (job_id, attempt_no, status, started_at) VALUES (?, ?, 'running', ?)",
                (job_id, attempt, now),
            )
        return attempt

    @staticmethod
    def _check_running(job: sqlite3.Row, attempt: int) -> None:
        if job["status"] != "running" or job["attempt_no"] != attempt:
            raise JobError("invalid_transition", "попытка уже завершена или не запущена")

    def save_success(self, job_id: str, attempt: int, report: AnalysisReport, duration_ms: float) -> str | None:
        contents = asdict(report)
        if not report.peer_matches:
            contents.pop("peer_matches")
        payload = json.dumps(contents, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self.connect(write=True) as db:
            job = self._job(db, job_id)
            if job["error_code"] == "cancelled":
                return None
            existing = db.execute(
                "SELECT report_id, payload, attempt_no FROM reports WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing:
                if existing["payload"] == payload and existing["attempt_no"] == attempt:
                    return existing["report_id"]
                raise JobError("result_conflict", "канонический отчёт уже сохранён")
            self._check_running(job, attempt)
            config = JobConfig.decode(job["config"])
            if (report.submission_id, report.analyzer_id, report.analyzer_version) != (
                job["submission_id"], config.analyzer_id, config.analyzer_version,
            ):
                raise JobError("invalid_report", "отчёт относится к другому анализу")
            db.execute("INSERT INTO reports VALUES (?, ?, ?, ?)", (job_id, job_id, attempt, payload))
            db.execute("UPDATE attempts SET status = 'succeeded', duration_ms = ? WHERE job_id = ? AND attempt_no = ?",
                       (duration_ms, job_id, attempt))
            db.execute("UPDATE jobs SET status = 'succeeded', error_code = NULL WHERE job_id = ?", (job_id,))
        return job_id

    def record_failure(
        self, job_id: str, attempt: int, code: str, kind: str, duration_ms: float,
        *, retry_at: float | None = None, delay: float | None = None,
    ) -> bool:
        with self.connect(write=True) as db:
            job = self._job(db, job_id)
            if job["error_code"] == "cancelled":
                return False
            self._check_running(job, attempt)
            db.execute(
                """UPDATE attempts SET status = 'failed', duration_ms = ?, error_code = ?,
                   error_kind = ?, retry_delay_seconds = ? WHERE job_id = ? AND attempt_no = ?""",
                (duration_ms, code, kind, delay, job_id, attempt),
            )
            status = "retry_wait" if retry_at is not None else "failed"
            db.execute("UPDATE jobs SET status = ?, available_at = ?, error_code = ? WHERE job_id = ?",
                       (status, retry_at or 0, code, job_id))
        return True

    def is_cancelled(self, job_id: str) -> bool:
        return self.job(job_id)["error_code"] == "cancelled"

    def cancel(self, job_id: str, now: float) -> None:
        with self.connect(write=True) as db:
            job = self._job(db, job_id)
            if job["status"] not in _ACTIVE:
                return
            if job["status"] == "running":
                db.execute(
                    """UPDATE attempts SET status = 'failed', error_kind = 'cancelled', error_code = 'cancelled',
                       duration_ms = MAX(0, (? - started_at) * 1000)
                       WHERE job_id = ? AND attempt_no = ?""", (now, job_id, job["attempt_no"]),
                )
            db.execute("UPDATE jobs SET status = 'failed', error_code = 'cancelled' WHERE job_id = ?", (job_id,))

    def recover(self, now: float) -> int:
        with self.connect(write=True) as db:
            running = db.execute("SELECT * FROM jobs WHERE status = 'running'").fetchall()
            for job in running:
                job_id, attempt = job["job_id"], job["attempt_no"]
                db.execute(
                    """UPDATE attempts SET status = 'interrupted', duration_ms = MAX(0, (? - started_at) * 1000),
                       error_code = 'interrupted', error_kind = 'interrupted'
                       WHERE job_id = ? AND attempt_no = ?""", (now, job_id, attempt),
                )
                policy = JobConfig.decode(job["config"]).retry
                status = "pending" if attempt < policy.max_attempts else "failed"
                db.execute(
                    "UPDATE jobs SET status = ?, available_at = 0, error_code = 'interrupted' WHERE job_id = ?",
                    (status, job_id),
                )
            return len(running)

    def report(self, report_id: str, *, student_id: str | None = None) -> dict:
        with self.connect() as db:
            row = db.execute(
                """SELECT reports.payload, submissions.payload AS submission
                   FROM reports JOIN jobs USING (job_id) JOIN submissions USING (submission_id)
                   WHERE report_id = ?""", (report_id,),
            ).fetchone()
            if row is None:
                raise JobError("report_unavailable", "отчёт недоступен")
            submission = json.loads(row["submission"])
            if student_id is not None and student_id != submission["student_id"]:
                raise JobError("report_unavailable", "отчёт недоступен")
            report = {"report_id": report_id, "analysis": json.loads(row["payload"])}
            if student_id is None:
                report["ai_declaration"] = submission["ai_declaration"]
                decisions = db.execute("SELECT * FROM decisions WHERE report_id = ? ORDER BY rowid", (report_id,))
            else:
                report["analysis"].pop("peer_matches", None)
                decisions = db.execute(
                    "SELECT outcome, feedback, created_at FROM decisions WHERE report_id = ? ORDER BY rowid",
                    (report_id,),
                )
            report["decisions"] = [dict(decision) for decision in decisions]
            return report

    def decide(self, report_id: str, teacher_id: str, outcome: Outcome, rationale: str, feedback: str) -> TeacherDecision:
        if not teacher_id.strip():
            raise JobError("invalid_decision", "идентификатор преподавателя обязателен")
        if outcome == Outcome.POLICY_VIOLATION and not rationale.strip():
            raise JobError("invalid_decision", "для policy_violation требуется rationale")
        decision = TeacherDecision(uuid4().hex, report_id, teacher_id, outcome, rationale.strip(), utc_now(), feedback)
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM reports WHERE report_id = ?", (report_id,)).fetchone() is None:
                raise JobError("report_unavailable", "отчёт недоступен")
            db.execute(
                """INSERT INTO decisions
                   VALUES (:decision_id, :report_id, :teacher_id, :outcome, :rationale, :created_at, :feedback)""",
                asdict(decision),
            )
        return decision

    def diagnostics(self, job_id: str | None = None) -> dict:
        where, params = (" WHERE jobs.job_id = ?", (job_id,)) if job_id is not None else ("", ())
        with self.connect() as db:
            jobs = db.execute("SELECT status, attempt_no, error_code FROM jobs" + where, params).fetchall()
            attempts = db.execute(
                """SELECT jobs.correlation_id, attempts.job_id, attempts.attempt_no, attempts.status,
                          attempts.duration_ms, attempts.error_code, attempts.error_kind,
                          attempts.retry_delay_seconds, jobs.config
                   FROM attempts JOIN jobs USING (job_id)""" + where + " ORDER BY attempts.rowid", params,
            ).fetchall()
        if job_id is not None and not jobs:
            raise JobError("unknown_job", "задание не найдено")
        statuses: dict[str, int] = {}
        for job in jobs:
            status = "cancelled" if job["error_code"] == "cancelled" else job["status"]
            statuses[status] = statuses.get(status, 0) + 1
        events = []
        for row in attempts:
            event = dict(row)
            if event["error_code"] == "cancelled":
                event["status"] = "cancelled"
            event["analyzer_version"] = JobConfig.decode(event.pop("config")).analyzer_version
            events.append(event)
        return {
            "jobs_by_status": statuses,
            "processing_ms": round(sum(event["duration_ms"] or 0 for event in events), 3),
            "retries": sum(max(0, job["attempt_no"] - 1) for job in jobs),
            "events": events,
        }
