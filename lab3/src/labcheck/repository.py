"""Общий контракт репозиториев и реализация в памяти."""

from threading import RLock
from typing import Protocol

from labcheck.errors import ConflictError
from labcheck.jobs import (
    AnalysisJob, JobError, JobRequest, JobStatus, check_idempotency, finish_job, new_job, start_job,
)
from labcheck.models import AnalysisReport, Submission


class Repository(Protocol):
    def accept(self, submission: Submission) -> tuple[Submission, bool]: ...
    def get_submission(self, submission_id: str) -> Submission | None: ...
    def create_job(self, request: JobRequest, *, has_capacity: bool = True) -> tuple[AnalysisJob, bool]: ...
    def get_job(self, job_id: str) -> AnalysisJob | None: ...
    def start(self, job_id: str) -> AnalysisJob: ...
    def finish(
        self, job_id: str, status: JobStatus, *, report: AnalysisReport | None = None,
        error_code: str | None = None, error_message: str | None = None,
    ) -> AnalysisJob: ...
    def get_report(self, job_id: str) -> AnalysisReport | None: ...
    def recover_interrupted(self) -> int: ...


def accept_duplicate(existing: Submission, submission: Submission) -> tuple[Submission, bool]:
    if existing.content_hash != submission.content_hash:
        raise ConflictError(
            "conflict", f"сдача {submission.submission_id} уже принята с другим содержимым",
            "submission_id",
        )
    return existing, True


def check_enqueue(submission: Submission | None, request: JobRequest, has_capacity: bool) -> None:
    if submission is None or submission.content_hash != request.submission_hash:
        raise JobError("unknown_submission", "версия сдачи не найдена")
    if not has_capacity:
        raise JobError("queue_full", "очередь исполнителя заполнена")


def require_job(job: AnalysisJob | None) -> AnalysisJob:
    if job is None:
        raise JobError("unknown_job", "задание не найдено")
    return job


class InMemoryRepository:
    def __init__(self) -> None:
        self._lock = RLock()
        self._submissions: dict[str, Submission] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._keys: dict[str, str] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._attempts: dict[tuple[str, str], int] = {}

    def accept(self, submission: Submission) -> tuple[Submission, bool]:
        with self._lock:
            existing = self.get_submission(submission.submission_id)
            if existing is not None:
                return accept_duplicate(existing, submission)
            self._submissions[submission.submission_id] = submission
            return submission, False

    def get_submission(self, submission_id: str) -> Submission | None:
        with self._lock:
            return self._submissions.get(submission_id)

    def create_job(self, request: JobRequest, *, has_capacity: bool = True) -> tuple[AnalysisJob, bool]:
        with self._lock:
            job_id = self._keys.get(request.idempotency_key)
            if job_id is not None:
                job = self._jobs[job_id]
                check_idempotency(job, request)
                return job, False
            check_enqueue(self.get_submission(request.submission_id), request, has_capacity)
            attempt_key = request.submission_id, request.analyzer_id
            job = new_job(request, self._attempts.get(attempt_key, 0) + 1)
            self._attempts[attempt_key] = job.attempt_no
            self._jobs[job.job_id] = job
            self._keys[job.idempotency_key] = job.job_id
            return job, True

    def get_job(self, job_id: str) -> AnalysisJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def start(self, job_id: str) -> AnalysisJob:
        with self._lock:
            job = start_job(require_job(self.get_job(job_id)))
            self._jobs[job_id] = job
            return job

    def finish(
        self, job_id: str, status: JobStatus, *, report: AnalysisReport | None = None,
        error_code: str | None = None, error_message: str | None = None,
    ) -> AnalysisJob:
        with self._lock:
            job = finish_job(require_job(self.get_job(job_id)), status, report, error_code, error_message)
            if report is not None:
                self._reports[job_id] = report
            self._jobs[job_id] = job
            return job

    def get_report(self, job_id: str) -> AnalysisReport | None:
        with self._lock:
            return self._reports.get(job_id)

    def recover_interrupted(self) -> int:
        with self._lock:
            unfinished = [job for job in self._jobs.values() if not job.status.terminal]
            for job in unfinished:
                self.finish(job.job_id, JobStatus.FAILED, error_code="interrupted",
                            error_message="предыдущий запуск прерван")
            return len(unfinished)
