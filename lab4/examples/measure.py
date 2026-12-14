"""Замер журналируемого выполнения на одинаковых учебных пакетах."""

import json
import platform
import statistics
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from labcheck.jobs import JobConfig, RetryPolicy
from labcheck.models import Assignment
from labcheck.repository import SQLiteJournal
from labcheck.runner import Runner
from labcheck.sources import JsonlSource


def measure(workers: int, max_attempts: int) -> dict:
    with TemporaryDirectory() as folder, JsonlSource(Path(__file__).resolve().parents[1] / "data/submissions.jsonl") as data:
        journal = SQLiteJournal(Path(folder) / "measure.sqlite3")
        sample = next(iter(data))
        plans = []
        config = JobConfig("fault_demo", "1.0", None, Assignment(sample.assignment_id, "Example", 1),
                           RetryPolicy(max_attempts, 0.01, 0))
        for index in range(20):
            submission = replace(sample, submission_id=f"measure-{index}",
                                 student_id="student-02" if index % 4 == 0 else "student-01")
            journal.accept(submission)
            plans.append((submission, submission.submission_id, config))
        start = perf_counter()
        ids, _ = journal.enqueue(plans, "measure", 100)
        Runner(journal).run(ids, workers=workers)
        elapsed = perf_counter() - start
        report = journal.diagnostics()
        return {
            "wall_ms": elapsed * 1000, "throughput": len(ids) / elapsed,
            "jobs_by_status": report["jobs_by_status"], "retries": report["retries"],
        }


def main() -> None:
    results = []
    for workers, max_attempts in ((1, 1), (1, 3), (3, 3)):
        runs = [measure(workers, max_attempts) for _ in range(3)]
        results.append({
            "workers": workers, "max_attempts": max_attempts,
            "median_wall_ms": round(statistics.median(run["wall_ms"] for run in runs), 2),
            "median_jobs_per_second": round(statistics.median(run["throughput"] for run in runs), 2),
            "statuses_per_run": [run["jobs_by_status"] for run in runs],
            "retries_per_run": [run["retries"] for run in runs],
        })
    print(json.dumps({"python": sys.version.split()[0], "platform": platform.platform(), "runs": results}, indent=2))


if __name__ == "__main__":
    main()
