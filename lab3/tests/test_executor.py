import unittest
from threading import Event, Lock

from labcheck.adapters import SlowAdapter
from labcheck.executor import JobExecutor
from labcheck.jobs import JobError, JobStatus
from labcheck.models import AnalysisReport
from labcheck.repository import InMemoryRepository

from test_repositories import example_submission


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.repository = InMemoryRepository()
        self.repository.accept(example_submission())

    def enqueue(self, executor, key, *, timeout=10, analyzer="length"):
        return executor.enqueue("sub-1", analyzer, "test-config", key, timeout=timeout)

    def test_twenty_jobs_with_three_workers(self):
        lock = Lock()
        three_started = Event()
        release = Event()
        active = 0
        peak = 0

        def guarded(analyzer, submission, stop):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
                if active == 3:
                    three_started.set()
            try:
                if not release.wait(5):
                    raise TimeoutError("не открыт барьер теста")
                return AnalysisReport(submission.submission_id, analyzer, "test")
            finally:
                with lock:
                    active -= 1

        with JobExecutor(self.repository, guarded, concurrency_limit=3, queue_limit=17) as executor:
            jobs = [self.enqueue(executor, f"key-{index}") for index in range(20)]
            try:
                self.assertTrue(three_started.wait(5))
                statuses = [self.repository.get_job(job.job_id).status for job in jobs]
                self.assertEqual(statuses.count(JobStatus.RUNNING), 3)
                self.assertEqual(statuses.count(JobStatus.PENDING), 17)
            finally:
                release.set()
            self.assertTrue(all(executor.wait(job.job_id, timeout=5).status == JobStatus.SUCCEEDED for job in jobs))
        self.assertEqual(peak, 3)
        self.assertEqual(active, 0)

    def test_queue_rejection_and_cancellation_before_and_after_start(self):
        started = Event()
        with JobExecutor(self.repository, SlowAdapter(None, started=started),
                         concurrency_limit=1, queue_limit=1) as executor:
            running = self.enqueue(executor, "running")
            self.assertTrue(started.wait(5))
            queued = self.enqueue(executor, "queued")
            self.assertEqual(self.enqueue(executor, "queued"), queued)
            with self.assertRaises(JobError) as rejected:
                self.enqueue(executor, "overflow")
            self.assertEqual(rejected.exception.code, "queue_full")
            self.assertIsNotNone(self.repository.get_submission("sub-1"))
            self.assertIsNone(executor.cancel(queued.job_id).started_at)
            self.assertEqual(executor.wait(queued.job_id).status, JobStatus.CANCELLED)
            cancelled = executor.cancel(running.job_id)
            self.assertIsNotNone(cancelled.started_at)
            self.assertEqual(cancelled.status, JobStatus.CANCELLED)
            self.assertIsNone(self.repository.get_report(running.job_id))

    def test_timed_out_worker_keeps_slot_until_exit(self):
        stop_received = Event()
        allow_exit = Event()
        exited = Event()

        def adapter(analyzer, submission, stop):
            if analyzer == "hang":
                try:
                    if stop.wait(5):
                        stop_received.set()
                        allow_exit.wait(5)
                        return AnalysisReport(submission.submission_id, analyzer, "late")
                    raise TimeoutError("исполнитель не послал сигнал")
                finally:
                    exited.set()
            return AnalysisReport(submission.submission_id, analyzer, "test")

        with JobExecutor(self.repository, adapter, concurrency_limit=1, queue_limit=1) as executor:
            slow = self.enqueue(executor, "slow", timeout=0.1, analyzer="hang")
            next_job = self.enqueue(executor, "next")
            try:
                self.assertTrue(stop_received.wait(5))
                expired = executor.wait(slow.job_id, timeout=5)
                self.assertEqual((expired.status, expired.error_code), (JobStatus.TIMED_OUT, "timeout"))
                self.assertEqual(self.repository.get_job(next_job.job_id).status, JobStatus.PENDING)
            finally:
                allow_exit.set()
            self.assertEqual(executor.wait(next_job.job_id, timeout=5).status, JobStatus.SUCCEEDED)
        self.assertTrue(exited.is_set())
        self.assertIsNone(self.repository.get_report(slow.job_id))

    def test_collect_errors(self):
        def adapter(analyzer, submission, stop):
            return SlowAdapter(fail=analyzer == "fail")(analyzer, submission, stop)

        with JobExecutor(self.repository, adapter, concurrency_limit=1, queue_limit=1) as executor:
            bad = self.enqueue(executor, "bad", analyzer="fail")
            good = self.enqueue(executor, "good")
            failed = executor.wait(bad.job_id, timeout=5)
            self.assertEqual((failed.status, failed.error_code), (JobStatus.FAILED, "adapter_failed"))
            self.assertEqual(executor.wait(good.job_id, timeout=5).status, JobStatus.SUCCEEDED)
        self.assertIsNotNone(self.repository.get_report(good.job_id))

    def test_close_cancels_and_joins_worker(self):
        started = Event()
        exited = Event()

        def adapter(analyzer, submission, stop):
            try:
                return SlowAdapter(None, started=started)(analyzer, submission, stop)
            finally:
                exited.set()

        with JobExecutor(self.repository, adapter, concurrency_limit=1, queue_limit=0) as executor:
            job = self.enqueue(executor, "close")
            self.assertTrue(started.wait(5))
            executor.close(cancel=True)
            self.assertTrue(exited.is_set())
            self.assertEqual(self.repository.get_job(job.job_id).status, JobStatus.CANCELLED)
