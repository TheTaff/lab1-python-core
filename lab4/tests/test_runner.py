import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from labcheck.errors import TransientAnalyzerError
from labcheck.jobs import JobConfig, JobError, RetryPolicy
from labcheck.models import AnalysisReport, Assignment
from labcheck.repository import SQLiteJournal
from labcheck.runner import Runner
from labcheck.sources import JsonlSource


ROOT = Path(__file__).resolve().parents[1]


class RunnerTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.journal = SQLiteJournal(Path(folder.name) / "journal.sqlite3")
        with JsonlSource(ROOT / "data/submissions.jsonl") as submissions:
            for submission in submissions:
                self.journal.accept(submission)
        self.events = []

    def queue(self, submission_id="sub-001", *, analyzer="length", retry=None, plugin=None):
        submission = self.journal.submission(submission_id)
        config = JobConfig(
            analyzer, "1.0", plugin, Assignment(submission.assignment_id, "Assignment", 1),
            retry or RetryPolicy(),
        )
        ids, errors = self.journal.enqueue([(submission, submission_id, config)], "test", 100)
        self.assertEqual(errors, [])
        return ids[0]

    def test_jitter_backoff_and_exhaustion_with_fake_clock(self):
        job = self.queue("sub-002", analyzer="fault_demo", retry=RetryPolicy(3, 0.5, 0.5))
        now = 0.0
        pauses = []
        samples = iter((0.5, 1.0))

        def pause(seconds):
            nonlocal now
            now += seconds
            pauses.append(seconds)

        runner = Runner(self.journal, random_value=lambda: next(samples), clock=lambda: now, pause=pause)
        runner.run([job], workers=1)
        self.assertEqual(pauses, [0.625, 1.5])
        diagnostics = self.journal.diagnostics(job)
        self.assertEqual([event["retry_delay_seconds"] for event in diagnostics["events"]], [0.625, 1.5, None])
        self.assertEqual(diagnostics["retries"], 2)
        self.assertEqual(self.journal.job(job)["status"], "failed")

    def test_timeout_discards_late_report_then_success(self):
        job_id = self.queue(retry=RetryPolicy(2, 0, 0, 0.5))
        timer = iter((0, 1, 1, 1.1))
        Runner(self.journal, timer=lambda: next(timer)).run([job_id], workers=1)
        events = self.journal.diagnostics(job_id)["events"]
        self.assertEqual([(event["status"], event["error_code"]) for event in events],
                         [("failed", "timeout"), ("succeeded", None)])
        with self.journal.connect() as db:
            self.assertEqual(db.execute("SELECT attempt_no FROM reports").fetchone()[0], 2)

    def test_canonical_write_is_idempotent_and_rolls_back(self):
        job_id = self.queue()
        attempt = self.journal.start_attempt(job_id, 0)
        report = AnalysisReport("sub-001", "length", "1.0")
        with self.journal.connect(write=True) as db:
            db.execute("""
                CREATE TRIGGER deny_success BEFORE UPDATE ON jobs
                WHEN NEW.status = 'succeeded' BEGIN SELECT RAISE(ABORT, 'test'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.journal.save_success(job_id, attempt, report, 10)
        self.assertEqual(self.journal.job(job_id)["status"], "running")
        self.assertEqual(self.journal.diagnostics(job_id)["events"][0]["status"], "running")
        with self.assertRaises(JobError):
            self.journal.report(job_id)
        with self.journal.connect(write=True) as db:
            db.execute("DROP TRIGGER deny_success")
        self.assertEqual(self.journal.save_success(job_id, attempt, report, 10), job_id)
        self.assertEqual(self.journal.save_success(job_id, attempt, report, 10), job_id)
        with self.assertRaises(JobError) as error:
            self.journal.save_success(job_id, attempt, AnalysisReport("sub-001", "length", "1.0", score=1), 10)
        self.assertEqual(error.exception.code, "result_conflict")
        with self.journal.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 1)

    def test_secrets_in_dynamic_errors_never_reach_diagnostics(self):
        marker = "SYNTHETIC_SECRET_MARKER"
        job_id = self.queue(retry=RetryPolicy(max_attempts=1))

        class SimulatedFailureRunner(Runner):
            def _evaluate(self, job, config):
                return None, TransientAnalyzerError(marker, f"secret={marker}")

        SimulatedFailureRunner(self.journal, emit=self.events.append).run([job_id], workers=1)
        self.assertNotIn(marker, json.dumps(self.events))
        result = self.journal.diagnostics(job_id)
        self.assertNotIn(marker, json.dumps(result))
        self.assertEqual(result["events"][0]["error_code"], "transient_failure")

    def test_missing_plugin_at_resume_and_interrupted_final_attempt(self):
        missing = self.queue(plugin="test_missing_module:Analyzer", retry=RetryPolicy(2, 0, 0))
        Runner(self.journal).run([missing], workers=1)
        self.assertEqual([event["error_code"] for event in self.journal.diagnostics(missing)["events"]],
                         ["plugin_unavailable", "plugin_unavailable"])
        interrupted = self.queue("sub-004", retry=RetryPolicy(max_attempts=1))
        self.journal.start_attempt(interrupted, 0)
        self.assertEqual(self.journal.recover(1), 1)
        self.assertEqual(self.journal.job(interrupted)["status"], "failed")
        self.assertEqual(self.journal.pending_ids(), [])
