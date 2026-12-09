import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from labcheck.jobs import JobRequest, JobStatus
from labcheck.owner import executor_owner
from labcheck.sqlite_repository import SQLiteRepository


ROOT = Path(__file__).resolve().parents[1]


class CLITests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "labcheck.sqlite3"
        self.env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8"}

    def run_python(self, *args):
        return subprocess.run(
            [sys.executable, *args], cwd=ROOT, env=self.env, capture_output=True,
            encoding="utf-8", timeout=15, check=False,
        )

    def cli(self, *args, exit_code=0):
        result = self.run_python("-m", "labcheck.cli", "--db", str(self.db), *args)
        self.assertEqual(result.returncode, exit_code, result.stderr or result.stdout)
        return json.loads(result.stdout or result.stderr)

    def test_batch_and_report_in_new_processes(self):
        imported = self.cli("submit", "data/submissions.jsonl")
        self.assertEqual(imported, {"accepted": 5, "duplicate": 1, "errors": []})
        args = ("analyze", "sub-001", "sub-002", "--analyzer", "ast_template",
                "--idempotency-key", "batch")
        result = self.cli(*args)
        self.assertEqual(result["errors"], [])
        self.assertEqual([job["status"] for job in result["jobs"]], ["succeeded", "succeeded"])
        job = result["jobs"][0]
        self.assertEqual(self.cli(*args)["jobs"], result["jobs"])
        self.assertEqual(self.cli("status", job["job_id"]), job)
        report = self.cli("report", job["job_id"])
        self.assertEqual((report["submission_id"], report["analyzer_id"]), ("sub-001", "ast_template"))
        self.assertIsInstance(report["similarity"], float)

    def test_recovery_after_abrupt_exit(self):
        self.cli("submit", "data/submissions.jsonl")
        result = self.run_python("-c", """
import os
import sys
from labcheck.jobs import JobRequest
from labcheck.owner import executor_owner
from labcheck.sqlite_repository import SQLiteRepository

repository = SQLiteRepository(sys.argv[1])
with executor_owner(repository.path):
    submission = repository.get_submission("sub-001")
    request = JobRequest("sub-001", submission.content_hash, "length", "config", "aborted")
    job, _ = repository.create_job(request)
    repository.start(job.job_id)
    print(job.job_id, flush=True)
    os._exit(0)
""", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr)
        job_id = result.stdout.strip()
        job = self.cli("status", job_id)
        self.assertEqual((job["status"], job["error_code"]), ("failed", "interrupted"))
        self.assertEqual(self.cli("report", job_id, exit_code=2)["code"], "report_unavailable")
        retry = self.cli("analyze", "sub-001", "--idempotency-key", "retry")["jobs"][0]
        self.assertEqual((retry["status"], retry["attempt_no"]), ("succeeded", 2))
        self.assertEqual(self.cli("status", job_id), job)

    def test_status_does_not_recover_a_live_batch(self):
        self.cli("submit", "data/submissions.jsonl")
        repository = SQLiteRepository(self.db)
        submission = repository.get_submission("sub-001")
        with executor_owner(self.db):
            request = JobRequest("sub-001", submission.content_hash, "length", "config", "running")
            job, _ = repository.create_job(request)
            repository.start(job.job_id)
            self.assertEqual(self.cli("status", job.job_id)["status"], "running")
            busy = self.cli("analyze", "sub-001", "--idempotency-key", "next", exit_code=2)
            self.assertEqual(busy["code"], "executor_busy")
        self.assertEqual(repository.get_job(job.job_id).status, JobStatus.RUNNING)
