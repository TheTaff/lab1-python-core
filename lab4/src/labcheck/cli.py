"""Интерфейс учебного конвейера и ручного разбора."""

import argparse
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import time
from uuid import uuid4

from labcheck.analyzers import load_assignments
from labcheck.backup import copy_database
from labcheck.errors import AnalyzerError
from labcheck.intake import IntakeService
from labcheck.jobs import JobConfig, JobError, Outcome, RetryPolicy
from labcheck.owner import executor_owner
from labcheck.plugins import load_registry
from labcheck.repository import SQLiteJournal
from labcheck.runner import Runner
from labcheck.sources import JsonlSource


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="labcheck", description="ЛР 4. Надёжность и релиз")
    parser.add_argument("--db", default="labcheck-v1.sqlite3")
    parser.add_argument("--log-json", action="store_true", help="печатать события исполнения в stderr")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("submit", help="сохранить сдачи JSONL").add_argument("file")
    analyze = commands.add_parser("analyze", help="записать и выполнить пакет заданий")
    analyze.add_argument("submission_id", nargs="+")
    analyze.add_argument("--idempotency-key", required=True)
    analyze.add_argument("--assignments", default="data/assignments.json")
    analyze.add_argument("--analyzer", default="length")
    analyze.add_argument("--plugin", help="доверенный плагин в формате module:Class")
    analyze.add_argument("--retry-config", type=Path)
    analyze.add_argument("--workers", type=int, default=3)
    analyze.add_argument("--queue-limit", type=int, default=100, help="лимит незавершённых заданий в журнале")
    resume = commands.add_parser("resume", help="восстановить и обработать незавершённые задания")
    resume.add_argument("--workers", type=int, default=3)
    commands.add_parser("status", help="показать одно или все задания").add_argument("job_id", nargs="?")
    commands.add_parser("cancel", help="отменить задание до старта или во время анализа").add_argument("job_id")
    commands.add_parser("report", help="показать отчёт преподавателю").add_argument("report_id")
    student = commands.add_parser("student-report", help="показать отчёт владельцу сдачи")
    student.add_argument("report_id")
    student.add_argument("--student-id", required=True)
    decide = commands.add_parser("decide", help="добавить ручное решение")
    decide.add_argument("report_id")
    decide.add_argument("--teacher-id", required=True)
    decide.add_argument("--outcome", choices=list(Outcome), required=True)
    decide.add_argument("--rationale", default="")
    decide.add_argument("--feedback", default="")
    diagnostics = commands.add_parser("diagnostics", help="вывести журнал попыток и сводку")
    diagnostics.add_argument("--job-id")
    commands.add_parser("backup", help="создать снимок выбранной базы").add_argument("file")
    commands.add_parser("restore", help="восстановить снимок в новый файл --db").add_argument("file")
    return parser


def public_job(job: dict) -> dict:
    config = JobConfig.decode(job.pop("config"))
    job.pop("idempotency_key")
    if job["error_code"] == "cancelled":
        job["status"] = "cancelled"
    job.update(analyzer_id=config.analyzer_id, analyzer_version=config.analyzer_version,
               report_id=job["job_id"] if job["status"] == "succeeded" else None)
    return job


def analyzer_version(analyzer_id: str, plugin: str | None, timeout: float) -> str:
    if plugin is None:
        return load_registry().create(analyzer_id).analyzer_version
    with TemporaryDirectory(prefix="labcheck-plugin-") as directory:
        response = Path(directory) / "descriptor.json"
        command = [sys.executable, "-m", "labcheck.attempt_worker", "--describe", plugin, analyzer_id, str(response)]
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise JobError("plugin_unavailable", "плагин не загрузился за отведённое время") from exc
        if result.returncode:
            raise JobError("plugin_unavailable", "процесс загрузки плагина завершился с ошибкой")
        payload = json.loads(response.read_text(encoding="utf-8"))
    if "version" not in payload:
        raise JobError(payload["error_code"], "проверьте конфигурацию плагина и анализатора")
    return payload["version"]


def prepare_plans(journal: SQLiteJournal, args: argparse.Namespace) -> tuple[list, list]:
    if not args.idempotency_key.strip() or args.queue_limit < 1:
        raise ValueError("требуются непустой idempotency-key и положительный queue-limit")
    raw_policy = json.loads(args.retry_config.read_text(encoding="utf-8")) if args.retry_config else {}
    if not isinstance(raw_policy, dict) or raw_policy.keys() - RetryPolicy.__dataclass_fields__.keys():
        raise ValueError("неизвестные параметры политики повторов")
    policy = RetryPolicy(**raw_policy)
    catalog = load_assignments(args.assignments)
    version = analyzer_version(args.analyzer, args.plugin, policy.timeout_seconds)
    plans, errors = [], []
    for submission_id in dict.fromkeys(args.submission_id):
        submission = journal.submission(submission_id)
        if submission is None:
            errors.append({"submission_id": submission_id, "error_code": "unknown_submission"})
            continue
        parts = ["single", args.idempotency_key]
        if len(args.submission_id) > 1:
            parts = ["batch", args.idempotency_key, submission_id]
        request_key = json.dumps(parts, ensure_ascii=False)
        peers = journal.peer_ids(submission) if args.analyzer == "peer_similarity" else ()
        config = JobConfig(args.analyzer, version, args.plugin, catalog.get(submission.assignment_id), policy, peers)
        plans.append((submission, request_key, config))
    return plans, errors


def run_jobs(
    journal: SQLiteJournal, args: argparse.Namespace, checkpoint: Callable[[str, str], None] | None,
) -> tuple[dict, int]:
    if not 1 <= args.workers <= 32:
        raise ValueError("workers должен лежать в диапазоне [1, 32]")
    plans, errors = prepare_plans(journal, args) if args.command == "analyze" else ([], [])
    output_lock = Lock()

    def emit(event: dict) -> None:
        with output_lock:
            print(json.dumps(event, ensure_ascii=False), file=sys.stderr, flush=True)

    with executor_owner(journal.path):
        recovered = journal.recover(time())
        if args.command == "analyze":
            ids, rejected = journal.enqueue(plans, uuid4().hex, args.queue_limit)
            errors.extend(rejected)
        else:
            ids = journal.pending_ids()
        runner = Runner(journal, checkpoint=checkpoint, emit=emit if args.log_json else None)
        runner.run(ids, args.workers)
        jobs = [public_job(journal.job(job_id)) for job_id in ids]
    return {"jobs": jobs, "recovered_attempts": recovered, "errors": errors}, int(
        bool(errors) or any(job["status"] != "succeeded" for job in jobs)
    )


def run_command(
    args: argparse.Namespace, checkpoint: Callable[[str, str], None] | None,
) -> tuple[dict, int]:
    if args.command in ("backup", "restore"):
        source, destination = (args.db, args.file) if args.command == "backup" else (args.file, args.db)
        copy_database(source, destination)
        return {"destination": destination}, 0
    journal = SQLiteJournal(args.db)
    if args.command == "submit":
        with JsonlSource(args.file) as source:
            result = IntakeService(journal).import_lines(source.lines())
        return result.to_dict(), int(bool(result.errors))
    if args.command in ("analyze", "resume"):
        return run_jobs(journal, args, checkpoint)
    if args.command == "status":
        if args.job_id is None:
            return {"jobs": [public_job(job) for job in journal.jobs()]}, 0
        return public_job(journal.job(args.job_id)), 0
    if args.command == "cancel":
        journal.cancel(args.job_id, time())
        return public_job(journal.job(args.job_id)), 0
    if args.command == "diagnostics":
        return journal.diagnostics(args.job_id), 0
    if args.command == "decide":
        decision = journal.decide(args.report_id, args.teacher_id, Outcome(args.outcome), args.rationale, args.feedback)
        return asdict(decision), 0
    return journal.report(args.report_id, student_id=getattr(args, "student_id", None)), 0


def main(argv: list[str] | None = None, *, checkpoint: Callable[[str, str], None] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result, code = run_command(args, checkpoint)
    except KeyboardInterrupt:
        return 130
    except (JobError, AnalyzerError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        error_code = exc.code if isinstance(exc, (JobError, AnalyzerError)) else "command_failed"
        message = exc.message if isinstance(exc, AnalyzerError) else str(exc)
        print(json.dumps({"error_code": error_code, "message": message}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
