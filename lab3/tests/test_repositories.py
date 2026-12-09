import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from labcheck.errors import ConflictError
from labcheck.jobs import JobError, JobRequest, JobStatus
from labcheck.models import AIDeclaration, AnalysisReport, Evidence, Submission
from labcheck.repository import InMemoryRepository
from labcheck.sqlite_repository import SQLiteRepository


def example_submission(submission_id: str = "sub-1") -> Submission:
    return Submission(
        submission_id, "student-1", "lab-01", datetime(2026, 9, 14, tzinfo=timezone.utc),
        "Учебный пример.", "print(1)", AIDeclaration(False),
    )


class RepositoryContract:
    def setUp(self):
        self.repository = self.make_repository()
        self.submission = example_submission()
        self.repository.accept(self.submission)
        self.request = JobRequest("sub-1", self.submission.content_hash, "length", "config-1", "key-1")

    def test_submission_is_immutable(self):
        self.assertEqual(self.repository.accept(self.submission), (self.submission, True))
        with self.assertRaises(ConflictError):
            self.repository.accept(replace(self.submission, code="print(2)"))
        self.assertEqual(self.repository.get_submission("sub-1"), self.submission)

    def test_idempotency_capacity_conflicts_and_retry(self):
        job, created = self.repository.create_job(self.request)
        self.assertTrue(created)
        self.repository.start(job.job_id)
        failed = self.repository.finish(job.job_id, JobStatus.FAILED, error_code="adapter_failed")
        self.assertEqual(self.repository.create_job(self.request, has_capacity=False), (failed, False))
        for changes in ({"submission_hash": "different"}, {"analyzer_id": "template"}, {"config_hash": "different"}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(JobError, "другой нагрузки") as caught:
                    self.repository.create_job(replace(self.request, **changes), has_capacity=False)
                self.assertEqual(caught.exception.code, "conflict")
        retry_request = replace(self.request, idempotency_key="key-2")
        with self.assertRaises(JobError) as caught:
            self.repository.create_job(retry_request, has_capacity=False)
        self.assertEqual(caught.exception.code, "queue_full")
        retry, _ = self.repository.create_job(retry_request)
        self.assertEqual(retry.attempt_no, 2)
        self.assertNotEqual(retry.job_id, job.job_id)
        self.assertEqual(self.repository.get_job(job.job_id), failed)

    def test_success_and_report(self):
        pending, _ = self.repository.create_job(self.request)
        self.assertEqual(pending.status, JobStatus.PENDING)
        self.assertIsNone(pending.started_at)
        running = self.repository.start(pending.job_id)
        self.assertEqual(running.status, JobStatus.RUNNING)
        with self.assertRaises(JobError):
            self.repository.finish(running.job_id, JobStatus.SUCCEEDED)
        self.assertEqual(self.repository.get_job(running.job_id), running)
        report = AnalysisReport("sub-1", "length", "1.0", rubric_feedback=("пример",),
                                evidence=(Evidence("code", 1, 1, "пример"),))
        completed = self.repository.finish(running.job_id, JobStatus.SUCCEEDED, report=report)
        self.assertEqual(completed.status, JobStatus.SUCCEEDED)
        self.assertLessEqual(completed.created_at, completed.started_at)
        self.assertLessEqual(completed.started_at, completed.finished_at)
        self.assertEqual(self.repository.get_report(completed.job_id), report)
        with self.assertRaises(JobError):
            self.repository.finish(completed.job_id, JobStatus.CANCELLED)

    def test_recover_preserves_timestamps_and_final_history(self):
        pending, _ = self.repository.create_job(self.request)
        running, _ = self.repository.create_job(replace(self.request, idempotency_key="key-2"))
        done, _ = self.repository.create_job(replace(self.request, idempotency_key="key-3"))
        self.repository.start(running.job_id)
        done = self.repository.finish(done.job_id, JobStatus.CANCELLED)
        self.assertEqual(self.repository.recover_interrupted(), 2)
        self.assertEqual(self.repository.recover_interrupted(), 0)
        first = self.repository.get_job(pending.job_id)
        second = self.repository.get_job(running.job_id)
        for job in (first, second):
            self.assertEqual((job.status, job.error_code), (JobStatus.FAILED, "interrupted"))
            self.assertIsNotNone(job.finished_at)
            self.assertIsNone(self.repository.get_report(job.job_id))
        self.assertIsNone(first.started_at)
        self.assertIsNotNone(second.started_at)
        self.assertEqual(self.repository.get_job(done.job_id), done)


class InMemoryContract(RepositoryContract, unittest.TestCase):
    def make_repository(self):
        return InMemoryRepository()


class SQLiteContract(RepositoryContract, unittest.TestCase):
    def make_repository(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "labcheck.sqlite3"
        return SQLiteRepository(self.path)

    def test_report_insert_rolls_back_status_update(self):
        job, _ = self.repository.create_job(self.request)
        running = self.repository.start(job.job_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TRIGGER reject_report BEFORE INSERT ON reports
                BEGIN SELECT RAISE(ABORT, 'test report failure'); END;
            """)
        report = AnalysisReport("sub-1", "length", "1.0")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test report failure"):
            self.repository.finish(job.job_id, JobStatus.SUCCEEDED, report=report)
        reopened = SQLiteRepository(self.path)
        self.assertEqual(reopened.get_job(job.job_id), running)
        self.assertIsNone(reopened.get_report(job.job_id))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER reject_report")
        reopened.finish(job.job_id, JobStatus.SUCCEEDED, report=report)
        self.assertEqual(SQLiteRepository(self.path).get_report(job.job_id), report)
