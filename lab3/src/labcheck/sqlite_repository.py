"""Постоянное хранилище. Каждая операция записи использует свою транзакцию."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, fields
from pathlib import Path

from labcheck.jobs import (
    AnalysisJob, JobRequest, JobStatus, check_idempotency, finish_job, new_job, start_job, utc_now,
)
from labcheck.models import AnalysisReport, Evidence, Submission
from labcheck.parser import parse_dict
from labcheck.repository import accept_duplicate, check_enqueue, require_job


_SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    submission_id TEXT NOT NULL REFERENCES submissions (submission_id),
    submission_hash TEXT NOT NULL,
    analyzer_id TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error_code TEXT,
    error_message TEXT,
    UNIQUE (submission_id, analyzer_id, attempt_no)
);
CREATE TABLE IF NOT EXISTS reports (
    job_id TEXT PRIMARY KEY REFERENCES jobs (job_id),
    payload TEXT NOT NULL
);
"""
_JOB_COLUMNS = ", ".join(field.name for field in fields(AnalysisJob))
_JOB_VALUES = ", ".join(f":{field.name}" for field in fields(AnalysisJob))


class SQLiteRepository:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        with self._connection() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _read_submission(db: sqlite3.Connection, submission_id: str) -> Submission | None:
        row = db.execute(
            "SELECT payload FROM submissions WHERE submission_id = ?", (submission_id,)
        ).fetchone()
        return parse_dict(json.loads(row["payload"])) if row else None

    def accept(self, submission: Submission) -> tuple[Submission, bool]:
        with self._connection(write=True) as db:
            existing = self._read_submission(db, submission.submission_id)
            if existing is not None:
                return accept_duplicate(existing, submission)
            data = asdict(submission)
            data["submitted_at"] = submission.submitted_at.isoformat()
            db.execute(
                "INSERT INTO submissions (submission_id, payload) VALUES (?, ?)",
                (submission.submission_id, json.dumps(data, ensure_ascii=False)),
            )
        return submission, False

    def get_submission(self, submission_id: str) -> Submission | None:
        with self._connection() as db:
            return self._read_submission(db, submission_id)

    def create_job(self, request: JobRequest, *, has_capacity: bool = True) -> tuple[AnalysisJob, bool]:
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (request.idempotency_key,)
            ).fetchone()
            if row:
                job = self._decode_job(row)
                check_idempotency(job, request)
                return job, False
            check_enqueue(self._read_submission(db, request.submission_id), request, has_capacity)
            attempt = db.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM jobs WHERE submission_id = ? AND analyzer_id = ?",
                (request.submission_id, request.analyzer_id),
            ).fetchone()[0]
            job = new_job(request, attempt)
            db.execute(f"INSERT INTO jobs ({_JOB_COLUMNS}) VALUES ({_JOB_VALUES})", asdict(job))
            return job, True

    @staticmethod
    def _decode_job(row: sqlite3.Row) -> AnalysisJob:
        data = dict(row)
        data["status"] = JobStatus(data["status"])
        return AnalysisJob(**data)

    def _read_job(self, db: sqlite3.Connection, job_id: str) -> AnalysisJob | None:
        row = db.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._decode_job(row) if row else None

    def get_job(self, job_id: str) -> AnalysisJob | None:
        with self._connection() as db:
            return self._read_job(db, job_id)

    def start(self, job_id: str) -> AnalysisJob:
        with self._connection(write=True) as db:
            job = start_job(require_job(self._read_job(db, job_id)))
            db.execute(
                "UPDATE jobs SET status = ?, started_at = ? WHERE job_id = ?",
                (job.status, job.started_at, job_id),
            )
            return job

    def finish(
        self, job_id: str, status: JobStatus, *, report: AnalysisReport | None = None,
        error_code: str | None = None, error_message: str | None = None,
    ) -> AnalysisJob:
        with self._connection(write=True) as db:
            job = finish_job(require_job(self._read_job(db, job_id)), status, report, error_code, error_message)
            db.execute(
                """UPDATE jobs SET status = ?, finished_at = ?, error_code = ?, error_message = ?
                   WHERE job_id = ?""",
                (job.status, job.finished_at, job.error_code, job.error_message, job_id),
            )
            if report is not None:
                payload = json.dumps(asdict(report), ensure_ascii=False, allow_nan=False)
                db.execute("INSERT INTO reports (job_id, payload) VALUES (?, ?)", (job_id, payload))
            return job

    def get_report(self, job_id: str) -> AnalysisReport | None:
        with self._connection() as db:
            row = db.execute("SELECT payload FROM reports WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            data = json.loads(row["payload"])
            data["evidence"] = tuple(Evidence(**item) for item in data["evidence"])
            data["rubric_feedback"] = tuple(data["rubric_feedback"])
            return AnalysisReport(**data)

    def recover_interrupted(self) -> int:
        with self._connection(write=True) as db:
            result = db.execute(
                """UPDATE jobs SET status = ?, finished_at = ?, error_code = ?, error_message = ?
                   WHERE status IN (?, ?)""",
                (JobStatus.FAILED, utc_now(), "interrupted", "предыдущий запуск прерван",
                 JobStatus.PENDING, JobStatus.RUNNING),
            )
            return result.rowcount
