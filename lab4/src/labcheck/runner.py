"""Исполнение сохранённых заданий с ограниченным числом повторов."""

import json
import random
import subprocess
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep, time

from labcheck.errors import AnalyzerError, TransientAnalyzerError
from labcheck.jobs import JobConfig
from labcheck.models import AnalysisReport, Evidence
from labcheck.repository import SQLiteJournal


_TRANSIENT_CODES = {"dependency_unavailable", "plugin_unavailable", "timeout", "worker_exited"}
_PERMANENT_CODES = {
    "analyzer_failed", "bad_evidence", "invalid_code", "invalid_plugin", "invalid_report",
    "plugin_changed", "unknown_analyzer", "unknown_assignment",
}


class Runner:
    def __init__(
        self, journal: SQLiteJournal, *,
        random_value: Callable[[], float] = random.random,
        clock: Callable[[], float] = time,
        timer: Callable[[], float] = monotonic,
        pause: Callable[[float], None] = sleep,
        checkpoint: Callable[[str, str], None] | None = None,
        emit: Callable[[dict], None] | None = None,
    ) -> None:
        self.journal = journal
        self.random_value = random_value
        self.clock = clock
        self.timer = timer
        self.pause = pause
        self.checkpoint = checkpoint
        self.emit = emit
        self._shutdown = Event()

    def run(self, job_ids: Iterable[str], workers: int = 3) -> None:
        """Вызывать, пока процесс владеет блокировкой исполнителя."""
        if not 1 <= workers <= 32:
            raise ValueError("workers должен лежать в диапазоне [1, 32]")
        jobs = iter(dict.fromkeys(job_ids))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._run_job, job_id) for job_id in islice(jobs, workers)}
            try:
                while futures:
                    completed, futures = wait(futures, return_when=FIRST_COMPLETED)
                    for future in completed:
                        future.result()
                        next_job = next(jobs, None)
                        if next_job is not None:
                            futures.add(pool.submit(self._run_job, next_job))
            except BaseException:
                self._shutdown.set()
                raise

    def _run_job(self, job_id: str) -> None:
        job = self.journal.job(job_id)
        config = JobConfig.decode(job["config"])
        while job["status"] in ("pending", "retry_wait") and not self._shutdown.is_set():
            remaining = job["available_at"] - self.clock()
            if remaining > 0:
                self.pause(min(remaining, 0.1) if self.pause is sleep else remaining)
                job = self.journal.job(job_id)
                continue
            attempt = self.journal.start_attempt(job_id, self.clock())
            if not attempt:
                return
            self._log(job, config, attempt, "running", None, None)
            started = self.timer()
            try:
                report, error = self._evaluate(job, config)
            except OSError:
                report, error = None, TransientAnalyzerError("worker_exited", "процесс анализа недоступен")
            elapsed = self.timer() - started
            if self._shutdown.is_set():
                return
            if self.journal.is_cancelled(job_id):
                self._log(job, config, attempt, "cancelled", round(elapsed * 1000, 3), "cancelled")
                return
            if error is None and elapsed >= config.retry.timeout_seconds:
                error = TransientAnalyzerError("timeout", "время анализа истекло")
            duration_ms = round(elapsed * 1000, 3)
            if error is None:
                if self.checkpoint:
                    self.checkpoint("before_save", job_id)
                if self.journal.save_success(job_id, attempt, report, duration_ms) is None:
                    return
                if self.checkpoint:
                    self.checkpoint("after_commit", job_id)
                self._log(job, config, attempt, "succeeded", duration_ms, None)
            else:
                transient = isinstance(error, TransientAnalyzerError)
                allowed_codes = _TRANSIENT_CODES if transient else _PERMANENT_CODES
                fallback = "transient_failure" if transient else "analyzer_failed"
                code = error.code if isinstance(error.code, str) and error.code in allowed_codes else fallback
                delay = retry_at = None
                if transient and attempt < config.retry.max_attempts:
                    sample = self.random_value() if config.retry.jitter else 0
                    delay = config.retry.delay(attempt, sample)
                    retry_at = self.clock() + delay
                saved = self.journal.record_failure(
                    job_id, attempt, code, "transient" if transient else "permanent", duration_ms,
                    retry_at=retry_at, delay=delay,
                )
                if saved:
                    self._log(job, config, attempt, "failed", duration_ms, code)
            job = self.journal.job(job_id)

    def _evaluate(self, job: dict, config: JobConfig) -> tuple[AnalysisReport | None, AnalyzerError | None]:
        with TemporaryDirectory(prefix="labcheck-attempt-") as directory:
            result_path = Path(directory) / "result.json"
            command = [sys.executable, "-m", "labcheck.attempt_worker",
                       str(self.journal.path), job["job_id"], str(result_path)]
            deadline = monotonic() + config.retry.timeout_seconds
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) as process:
                try:
                    while process.poll() is None:
                        if self._shutdown.is_set() or self.journal.is_cancelled(job["job_id"]):
                            return None, AnalyzerError("cancelled", "анализ отменён")
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            return None, TransientAnalyzerError("timeout", "время анализа истекло")
                        try:
                            process.wait(timeout=min(remaining, 0.05))
                        except subprocess.TimeoutExpired:
                            pass
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                if process.returncode != 0:
                    return None, TransientAnalyzerError("worker_exited", "процесс анализа завершился без результата")
            try:
                response = json.loads(result_path.read_text(encoding="utf-8"))
                if "report" not in response:
                    error_type = TransientAnalyzerError if response["transient"] else AnalyzerError
                    return None, error_type(response["error_code"], "ошибка анализа")
                report = response["report"]
                report["rubric_feedback"] = tuple(report["rubric_feedback"])
                report["evidence"] = tuple(Evidence(**item) for item in report["evidence"])
                report["peer_matches"] = tuple(report["peer_matches"])
                return AnalysisReport(**report), None
            except (OSError, KeyError, TypeError, ValueError):
                return None, AnalyzerError("invalid_report", "повреждён ответ процесса")

    def _log(
        self, job: dict, config: JobConfig, attempt: int, status: str,
        duration_ms: float | None, error_code: str | None,
    ) -> None:
        if self.emit:
            self.emit({
                "correlation_id": job["correlation_id"], "job_id": job["job_id"], "attempt_no": attempt,
                "status": status, "duration_ms": duration_ms, "error_code": error_code,
                "analyzer_version": config.analyzer_version,
            })
