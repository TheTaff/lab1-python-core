"""Воспроизводимая отмена после сигнала запуска адаптера."""

import argparse
from threading import Event

from labcheck.adapters import SlowAdapter
from labcheck.executor import JobExecutor
from labcheck.jobs import config_digest
from labcheck.owner import executor_owner
from labcheck.sqlite_repository import SQLiteRepository


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="labcheck.sqlite3")
    parser.add_argument("--submission-id", default="sub-001")
    parser.add_argument("--idempotency-key", required=True)
    args = parser.parse_args()
    repository = SQLiteRepository(args.db)
    started = Event()
    with executor_owner(repository.path):
        repository.recover_interrupted()
        with JobExecutor(repository, SlowAdapter(None, started=started), concurrency_limit=1) as executor:
            job = executor.enqueue(args.submission_id, "slow", config_digest({"delay": None}),
                                   args.idempotency_key, timeout=30)
            if not job.status.terminal:
                if not started.wait(5):
                    raise TimeoutError("адаптер не начал работу")
                print(f"{job.job_id}: {repository.get_job(job.job_id).status}", flush=True)
                job = executor.cancel(job.job_id)
            print(f"{job.job_id}: {job.status}")


if __name__ == "__main__":
    main()
