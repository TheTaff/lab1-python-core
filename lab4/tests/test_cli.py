import json
import os
import subprocess
import sys
import unittest
from time import monotonic, sleep
from pathlib import Path
from tempfile import TemporaryDirectory

from labcheck.repository import SQLiteJournal


ROOT = Path(__file__).resolve().parents[1]


class CLITests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.db = self.folder / "journal.sqlite3"
        self.env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "src", ROOT / "examples"))),
            "PYTHONIOENCODING": "utf-8",
        }
        self.cli("submit", "data/submissions.jsonl")

    def python(self, *args, exit_code=0):
        result = subprocess.run(
            [sys.executable, *args], cwd=ROOT, env=self.env, encoding="utf-8",
            capture_output=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return result

    def cli(self, *args, exit_code=0, database=None):
        result = self.python("-m", "labcheck.cli", "--db", str(database or self.db), *args, exit_code=exit_code)
        return json.loads(result.stdout or result.stderr)

    def crash(self, point, key):
        result = self.python(
            "examples/crash_once.py", "--at", point, "--db", str(self.db),
            "analyze", "sub-001", "--idempotency-key", key, exit_code=73,
        )
        rendered_point, job_id = result.stderr.strip().split()
        self.assertEqual(rendered_point, point)
        return job_id

    def test_before_save_replays_and_keeps_attempt_history(self):
        job_id = self.crash("before_save", "before")
        self.assertEqual(self.cli("status", job_id)["status"], "running")
        self.assertEqual(self.cli("report", job_id, exit_code=2)["error_code"], "report_unavailable")
        result = self.cli("resume")
        self.assertEqual(result["recovered_attempts"], 1)
        self.assertEqual((result["jobs"][0]["job_id"], result["jobs"][0]["attempt_no"]), (job_id, 2))
        logs = self.cli("diagnostics", "--job-id", job_id)
        self.assertEqual([event["status"] for event in logs["events"]], ["interrupted", "succeeded"])
        self.assertEqual(logs["retries"], 1)
        self.assertEqual(self.cli("report", job_id)["report_id"], job_id)

    def test_crash_leaves_whole_batch_for_resume(self):
        result = self.python(
            "examples/crash_once.py", "--at", "before_save", "--db", str(self.db),
            "analyze", "sub-001", "sub-002", "sub-003", "--workers", "1",
            "--idempotency-key", "crash-batch", exit_code=73,
        )
        crashed = result.stderr.strip().split()[1]
        self.assertEqual(self.cli("diagnostics")["jobs_by_status"], {"running": 1, "pending": 2})
        resumed = self.cli("resume")["jobs"]
        self.assertEqual({job["submission_id"]: job["attempt_no"] for job in resumed},
                         {"sub-001": 2, "sub-002": 1, "sub-003": 1})
        self.assertEqual(resumed[0]["job_id"], crashed)

    def test_after_commit_replay_keeps_one_report_and_one_attempt(self):
        job_id = self.crash("after_commit", "after")
        self.assertEqual(self.cli("status", job_id)["status"], "succeeded")
        self.assertEqual(self.cli("resume"), {"jobs": [], "recovered_attempts": 0, "errors": []})
        repeated = self.cli("analyze", "sub-001", "--idempotency-key", "after")
        self.assertEqual((repeated["jobs"][0]["job_id"], repeated["jobs"][0]["attempt_no"]), (job_id, 1))
        self.assertEqual(self.cli("status", job_id)["report_id"], job_id)
        with SQLiteJournal(self.db).connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 1)

    def test_demo_failure_isolated_and_logs_redacted(self):
        result = self.python(
            "-m", "labcheck.cli", "--db", str(self.db), "--log-json",
            "analyze", "sub-001", "sub-002", "sub-003", "--analyzer", "fault_demo",
            "--idempotency-key", "faults", "--retry-config", "data/retry.json", exit_code=1,
        )
        jobs = {job["submission_id"]: job for job in json.loads(result.stdout)["jobs"]}
        self.assertEqual((jobs["sub-001"]["status"], jobs["sub-001"]["attempt_no"]), ("succeeded", 1))
        self.assertEqual((jobs["sub-002"]["error_code"], jobs["sub-002"]["attempt_no"]), ("dependency_unavailable", 3))
        self.assertEqual((jobs["sub-003"]["error_code"], jobs["sub-003"]["attempt_no"]), ("invalid_code", 1))
        events = [json.loads(line) for line in result.stderr.splitlines()]
        self.assertEqual(len(events), 10)
        self.assertEqual(set(events[0]), {
            "correlation_id", "job_id", "attempt_no", "status", "duration_ms", "error_code", "analyzer_version",
        })
        self.assertNotIn("def read_numbers", result.stderr)
        self.assertEqual(self.cli("diagnostics")["jobs_by_status"], {"succeeded": 1, "failed": 2})

    def test_plugin_teacher_history_and_backup(self):
        job = self.cli(
            "analyze", "sub-002", "--analyzer", "code_lines", "--plugin", "review_plugin:CodeLines",
            "--idempotency-key", "plugin",
        )["jobs"][0]
        report_id = job["report_id"]
        report = self.cli("report", report_id)
        self.assertTrue(report["ai_declaration"]["used"])
        self.assertEqual(report["analysis"]["evidence"][0]["field"], "code")
        self.assertEqual(report["decisions"], [])
        self.assertEqual(self.cli(
            "decide", report_id, "--teacher-id", "t1", "--outcome", "policy_violation", "--rationale", " ", exit_code=2
        )["error_code"], "invalid_decision")
        self.cli("decide", report_id, "--teacher-id", "t1", "--outcome", "needs_clarification",
                 "--rationale", "private note", "--feedback", "Explain the main function.")
        self.cli("decide", report_id, "--teacher-id", "t2", "--outcome", "no_issue")
        self.assertEqual(self.cli("student-report", report_id, "--student-id", "other", exit_code=2)["error_code"],
                         "report_unavailable")
        student = self.cli("student-report", report_id, "--student-id", "student-02")
        self.assertEqual([decision["outcome"] for decision in student["decisions"]], ["needs_clarification", "no_issue"])
        self.assertEqual(student["decisions"][0]["feedback"], "Explain the main function.")
        self.assertNotIn("private note", json.dumps(student))

        snapshot, restored = self.folder / "backup.sqlite3", self.folder / "restored.sqlite3"
        self.cli("backup", str(snapshot))
        self.cli("restore", str(snapshot), database=restored)
        self.cli("restore", str(snapshot), database=restored, exit_code=2)
        self.assertEqual(self.cli("report", report_id, database=restored), self.cli("report", report_id))

    def test_malformed_submission_does_not_create_attempts(self):
        result = self.cli("submit", "data/invalid_submissions.jsonl", exit_code=1)
        self.assertTrue(result["errors"])
        self.assertEqual(self.cli("diagnostics")["events"], [])

    def test_peer_comparison_and_ownership_filter(self):
        run = self.cli("analyze", "sub-001", "--analyzer", "peer_similarity", "--idempotency-key", "peers")
        report_id = run["jobs"][0]["report_id"]
        report = self.cli("report", report_id)["analysis"]
        matches = report["peer_matches"]
        self.assertTrue(matches)
        for match in matches:
            self.assertEqual(match["assignment_id"], "lab-01")
            self.assertNotEqual(match["right_student"], "student-01")
            self.assertNotEqual(match["right_id"], "sub-001")
        student = self.cli("student-report", report_id, "--student-id", "student-01")
        self.assertNotIn("peer_matches", student["analysis"])

    def test_hanging_plugin_is_killed_after_one_second(self):
        fail = self.folder / "hanging_plugin.py"
        fail.write_text(
            "from time import sleep\nfrom labcheck.models import AnalysisReport\n"
            "class HangingAnalyzer:\n"
            "    analyzer_id = 'hanging'\n    analyzer_version = '1.0'\n"
            "    def analyze(self, submission, context):\n"
            "        if submission.submission_id == 'sub-001': sleep(60)\n"
            "        return AnalysisReport(submission.submission_id, self.analyzer_id, self.analyzer_version)\n",
            encoding="utf-8",
        )
        self.env["PYTHONPATH"] += os.pathsep + str(self.folder)
        retry = self.folder / "retry.json"
        retry.write_text('{"timeout_seconds": 1, "max_attempts": 1}', encoding="utf-8")
        start = monotonic()
        result = self.cli("analyze", "sub-001", "sub-002", "--plugin", "hanging_plugin:HangingAnalyzer",
                          "--analyzer", "hanging", "--workers", "1", "--idempotency-key", "hang",
                          "--retry-config", str(retry), exit_code=1)
        self.assertLess(monotonic() - start, 8)
        self.assertEqual([job["status"] for job in result["jobs"]], ["failed", "succeeded"])
        self.assertEqual(result["jobs"][0]["error_code"], "timeout")
        self.assertEqual(self.cli("report", result["jobs"][0]["job_id"], exit_code=2)["error_code"],
                         "report_unavailable")

    def test_cancel_running_and_pending_from_another_process(self):
        plugin = self.folder / "waiting_plugin.py"
        plugin.write_text(
            "from pathlib import Path\nfrom time import sleep\nclass WaitingAnalyzer:\n"
            "    analyzer_id = 'waiting'\n    analyzer_version = '1.0'\n"
            "    def analyze(self, submission, context):\n"
            "        Path(__file__).with_suffix('.started').touch()\n"
            "        sleep(60)\n", encoding="utf-8",
        )
        self.env["PYTHONPATH"] += os.pathsep + str(self.folder)
        args = [sys.executable, "-m", "labcheck.cli", "--db", str(self.db),
                "analyze", "sub-001", "sub-002", "--analyzer", "waiting", "--plugin", "waiting_plugin:WaitingAnalyzer",
                "--workers", "1", "--idempotency-key", "to-cancel"]
        with subprocess.Popen(args, cwd=ROOT, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8") as process:
            try:
                deadline = monotonic() + 8
                while monotonic() < deadline:
                    if plugin.with_suffix(".started").exists():
                        break
                    sleep(0.02)
                else:
                    self.fail("пакет не стартовал")
                rows = self.cli("status")["jobs"]
                self.assertEqual([row["status"] for row in rows], ["running", "pending"])
                for row in reversed(rows):
                    self.assertEqual(self.cli("cancel", row["job_id"])["status"], "cancelled")
                stdout, stderr = process.communicate(timeout=6)
                self.assertEqual(process.returncode, 1, stderr)
                self.assertEqual([job["status"] for job in json.loads(stdout)["jobs"]], ["cancelled", "cancelled"])
                self.assertEqual(self.cli("diagnostics")["jobs_by_status"], {"cancelled": 2})
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
