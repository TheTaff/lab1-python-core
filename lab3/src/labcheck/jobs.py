"""Контракт исполнителя и переходы состояний заданий."""

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from uuid import uuid4

from labcheck.models import AnalysisReport


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"

    @property
    def terminal(self) -> bool:
        return self not in (JobStatus.PENDING, JobStatus.RUNNING)


class JobError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class JobRequest:
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    idempotency_key: str

    @property
    def payload(self) -> tuple[str, str, str]:
        return self.submission_hash, self.analyzer_id, self.config_hash


@dataclass(frozen=True)
class AnalysisJob(JobRequest):
    job_id: str
    status: JobStatus
    attempt_no: int
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None


def config_digest(config: dict) -> str:
    canonical = json.dumps(config, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_job(request: JobRequest, attempt_no: int) -> AnalysisJob:
    return AnalysisJob(
        submission_id=request.submission_id,
        submission_hash=request.submission_hash,
        analyzer_id=request.analyzer_id,
        config_hash=request.config_hash,
        idempotency_key=request.idempotency_key,
        job_id=uuid4().hex,
        status=JobStatus.PENDING,
        attempt_no=attempt_no,
        created_at=utc_now(),
    )


def check_idempotency(existing: AnalysisJob, request: JobRequest) -> None:
    if existing.payload != request.payload:
        raise JobError("conflict", "ключ уже использован для другой нагрузки")


def start_job(job: AnalysisJob) -> AnalysisJob:
    if job.status != JobStatus.PENDING:
        raise JobError("invalid_transition", f"запуск из {job.status} невозможен")
    return replace(job, status=JobStatus.RUNNING, started_at=utc_now())


def finish_job(
    job: AnalysisJob,
    status: JobStatus,
    report: AnalysisReport | None,
    error_code: str | None,
    error_message: str | None,
) -> AnalysisJob:
    if not status.terminal or job.status.terminal:
        raise JobError("invalid_transition", f"переход {job.status} → {status} невозможен")
    if job.status == JobStatus.PENDING and status not in (JobStatus.FAILED, JobStatus.CANCELLED):
        raise JobError("invalid_transition", f"переход {job.status} → {status} невозможен")
    if (status == JobStatus.SUCCEEDED) != (report is not None):
        raise JobError("invalid_report", "отчёт обязателен только для succeeded")
    if report is not None and (report.submission_id, report.analyzer_id) != (
        job.submission_id,
        job.analyzer_id,
    ):
        raise JobError("invalid_report", "отчёт относится к другому заданию")
    return replace(
        job, status=status, finished_at=utc_now(), error_code=error_code, error_message=error_message
    )
