"""Ограниченная очередь, рабочие потоки и контроль времени их работы."""

import math
from collections import deque
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import TIMEOUT_MAX, Condition, Event, Thread
from time import monotonic

from labcheck.adapters import AnalysisAdapter
from labcheck.errors import AnalyzerError
from labcheck.jobs import AnalysisJob, JobError, JobRequest, JobStatus
from labcheck.models import AnalysisReport, Submission
from labcheck.repository import Repository, require_job


@dataclass(frozen=True)
class _Work:
    job: AnalysisJob
    submission: Submission
    timeout: float


@dataclass(frozen=True)
class _Outcome:
    status: JobStatus
    finished_at: float
    report: AnalysisReport | None = None
    error_code: str | None = None
    error_message: str | None = None


@dataclass
class _Active:
    future: Future[_Outcome]
    stop: Event
    deadline: float
    terminal: bool = False


class JobExecutor:
    def __init__(
        self, repository: Repository, adapter: AnalysisAdapter,
        *, concurrency_limit: int = 3, queue_limit: int = 100,
    ) -> None:
        if concurrency_limit < 1 or queue_limit < 0:
            raise ValueError("concurrency_limit должен быть положительным, queue_limit — неотрицательным")
        self.repository = repository
        self.adapter = adapter
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self._changed = Condition()
        self._pending: deque[_Work] = deque()
        self._active: dict[str, _Active] = {}
        self._closing = False
        self._failure: BaseException | None = None
        self._pool = ThreadPoolExecutor(max_workers=concurrency_limit, thread_name_prefix="labcheck-worker")
        self._monitor = Thread(target=self._supervise, name="labcheck-monitor")
        self._monitor.start()

    def __enter__(self) -> "JobExecutor":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close(cancel=exc_type is not None)

    def enqueue(
        self, submission_id: str, analyzer_id: str, config_hash: str, idempotency_key: str,
        *, timeout: float,
    ) -> AnalysisJob:
        if not math.isfinite(timeout) or not 0 < timeout <= TIMEOUT_MAX:
            raise ValueError("тайм-аут должен быть положительным и конечным")
        if not idempotency_key.strip():
            raise ValueError("ключ идемпотентности должен содержать символы")
        with self._changed:
            self._raise_failure()
            if self._closing:
                raise JobError("executor_closed", "исполнитель уже закрывается")
            submission = self.repository.get_submission(submission_id)
            if submission is None:
                raise JobError("unknown_submission", f"сдача {submission_id} не найдена")
            request = JobRequest(submission_id, submission.content_hash, analyzer_id, config_hash, idempotency_key)
            # Не занятые работники резервируют места для запуска, остальные места составляют очередь.
            capacity = self.queue_limit + self.concurrency_limit - len(self._active)
            job, created = self.repository.create_job(request, has_capacity=len(self._pending) < capacity)
            if created:
                self._pending.append(_Work(job, submission, timeout))
                self._changed.notify_all()
            return job

    def cancel(self, job_id: str) -> AnalysisJob:
        with self._changed:
            self._raise_failure()
            job = require_job(self.repository.get_job(job_id))
            if job.status.terminal:
                return job
            active = self._active.get(job_id)
            if active is not None:
                self._settle(job_id, active, monotonic())
                if active.terminal:
                    return require_job(self.repository.get_job(job_id))
                cancelled = self._cancel_job(job_id)
                active.terminal = True
                active.stop.set()
            else:
                work = next((work for work in self._pending if work.job.job_id == job_id), None)
                if work is None:
                    raise JobError("unknown_active_job", "задание принадлежит другому исполнителю")
                cancelled = self._cancel_job(job_id)
                self._pending.remove(work)
            self._changed.notify_all()
            return cancelled

    def wait(self, job_id: str, *, timeout: float | None = None) -> AnalysisJob:
        with self._changed:
            def finished() -> bool:
                self._raise_failure()
                return require_job(self.repository.get_job(job_id)).status.terminal

            if not self._changed.wait_for(finished, timeout):
                raise TimeoutError(f"не удалось дождаться задания {job_id}")
            return require_job(self.repository.get_job(job_id))

    def close(self, *, cancel: bool = False) -> None:
        try:
            with self._changed:
                self._closing = True
                try:
                    if cancel and self._failure is None:
                        job_ids = [work.job.job_id for work in self._pending] + list(self._active)
                        for job_id in job_ids:
                            self.cancel(job_id)
                except Exception as exc:
                    self._fail(exc)
                finally:
                    self._changed.notify_all()
            self._monitor.join()
        finally:
            self._pool.shutdown(wait=True)
        self._raise_failure()

    def _cancel_job(self, job_id: str) -> AnalysisJob:
        return self.repository.finish(
            job_id, JobStatus.CANCELLED, error_code="cancelled", error_message="задание отменено"
        )

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise JobError("executor_failed", str(self._failure)) from self._failure

    def _run(self, work: _Work, stop: Event) -> _Outcome:
        try:
            report = self.adapter(work.job.analyzer_id, work.submission, stop)
        except CancelledError:
            return _Outcome(JobStatus.CANCELLED, monotonic(), error_code="cancelled",
                            error_message="адаптер остановлен")
        except AnalyzerError as exc:
            return _Outcome(JobStatus.FAILED, monotonic(), error_code=exc.code, error_message=exc.message)
        except Exception as exc:
            return _Outcome(JobStatus.FAILED, monotonic(), error_code="analyzer_failed", error_message=str(exc))
        return _Outcome(JobStatus.SUCCEEDED, monotonic(), report=report)

    def _wake(self, future: Future[_Outcome]) -> None:
        with self._changed:
            self._changed.notify_all()

    def _settle(self, job_id: str, active: _Active, now: float) -> None:
        if active.terminal:
            return
        outcome = active.future.result() if active.future.done() else None
        finished_at = outcome.finished_at if outcome is not None else now
        if finished_at >= active.deadline:
            active.stop.set()
            self.repository.finish(
                job_id, JobStatus.TIMED_OUT, error_code="timeout", error_message="время анализа истекло"
            )
        elif outcome is None:
            return
        elif outcome.status == JobStatus.SUCCEEDED:
            try:
                self.repository.finish(job_id, outcome.status, report=outcome.report)
            except Exception as exc:
                # Транзакция успеха уже откатилась. История сохраняет ошибку записи.
                self.repository.finish(
                    job_id, JobStatus.FAILED, error_code="storage_error", error_message=str(exc)
                )
        else:
            self.repository.finish(
                job_id, outcome.status, error_code=outcome.error_code, error_message=outcome.error_message
            )
        active.terminal = True
        self._changed.notify_all()

    def _supervise(self) -> None:
        with self._changed:
            try:
                self._schedule()
            except BaseException as exc:
                self._fail(exc)

    def _fail(self, error: BaseException) -> None:
        self._failure = error
        for active in self._active.values():
            active.stop.set()
        self._changed.notify_all()

    def _schedule(self) -> None:
        while self._failure is None:
            for job_id, active in list(self._active.items()):
                self._settle(job_id, active, monotonic())
                if active.terminal and active.future.done():
                    del self._active[job_id]
            while self._pending and len(self._active) < self.concurrency_limit:
                work = self._pending.popleft()
                self.repository.start(work.job.job_id)
                stop = Event()
                deadline = monotonic() + work.timeout
                future = self._pool.submit(self._run, work, stop)
                self._active[work.job.job_id] = _Active(future, stop, deadline)
                future.add_done_callback(self._wake)
            if self._closing and not self._active and not self._pending:
                return
            if any(active.future.done() for active in self._active.values()):
                continue
            next_deadline = min(
                (active.deadline for active in self._active.values() if not active.terminal),
                default=None,
            )
            delay = None if next_deadline is None else max(0.0, next_deadline - monotonic())
            self._changed.wait(delay)
