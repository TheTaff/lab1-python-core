"""Команды приёма, пакетного анализа и просмотра сохранённых результатов."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict

from labcheck.adapters import ASTTemplateAnalyzer, analysis_adapter
from labcheck.analysis import AnalysisService
from labcheck.analyzers import load_assignments
from labcheck.executor import JobExecutor
from labcheck.intake import IntakeService
from labcheck.jobs import JobError, JobStatus, config_digest
from labcheck.owner import executor_owner
from labcheck.registry import default_registry
from labcheck.repository import require_job
from labcheck.sources import JsonlSource
from labcheck.sqlite_repository import SQLiteRepository


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="labcheck", description="ЛР 3. Исполнитель анализа работ")
    parser.add_argument("--db", default="labcheck.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)

    submit = commands.add_parser("submit", help="сохранить сдачи из JSONL")
    submit.add_argument("file")

    analyze = commands.add_parser("analyze", help="запустить пакет анализа")
    analyze.add_argument("submission_id", nargs="+")
    analyze.add_argument("--assignments", default="data/assignments.json")
    analyze.add_argument("--analyzer", choices=(*default_registry().ids(), ASTTemplateAnalyzer.analyzer_id),
                         default="length")
    analyze.add_argument("--idempotency-key", required=True)
    analyze.add_argument("--concurrency-limit", type=int, default=3)
    analyze.add_argument("--queue-limit", type=int, default=100)
    analyze.add_argument("--timeout", type=float, default=10.0, help="секунды на один запуск")

    status = commands.add_parser("status", help="показать состояние задания")
    status.add_argument("job_id")
    report = commands.add_parser("report", help="показать сохранённый отчёт")
    report.add_argument("job_id")
    return parser


def run_analysis(repository: SQLiteRepository, args: argparse.Namespace) -> tuple[dict, int]:
    catalog = load_assignments(args.assignments)
    registry = default_registry()
    registry.register(ASTTemplateAnalyzer.analyzer_id, ASTTemplateAnalyzer)
    adapter = analysis_adapter(AnalysisService(registry, catalog))
    job_ids = {}
    errors = []
    with executor_owner(repository.path):
        recovered = repository.recover_interrupted()
        with JobExecutor(repository, adapter, concurrency_limit=args.concurrency_limit,
                         queue_limit=args.queue_limit) as executor:
            for submission_id in args.submission_id:
                try:
                    submission = repository.get_submission(submission_id)
                    if submission is None:
                        raise JobError("unknown_submission", f"сдача {submission_id} не найдена")
                    assignment = catalog.get(submission.assignment_id)
                    config_hash = config_digest({
                        "assignment": asdict(assignment) if assignment else None,
                        "analyzer_version": registry.create(args.analyzer).analyzer_version,
                        "timeout": args.timeout,
                    })
                    key = args.idempotency_key
                    if len(args.submission_id) > 1:
                        key = f"{key}:{submission_id}"
                    job = executor.enqueue(submission_id, args.analyzer, config_hash, key, timeout=args.timeout)
                    job_ids[job.job_id] = None
                except JobError as exc:
                    if exc.code == "executor_failed":
                        raise
                    errors.append({"submission_id": submission_id, "code": exc.code, "message": str(exc)})
            jobs = [executor.wait(job_id) for job_id in job_ids]
    has_errors = bool(errors) or any(job.status != JobStatus.SUCCEEDED for job in jobs)
    return {"jobs": [asdict(job) for job in jobs], "errors": errors, "recovered": recovered}, int(has_errors)


def run_command(args: argparse.Namespace) -> tuple[dict, int]:
    repository = SQLiteRepository(args.db)
    if args.command == "submit":
        with JsonlSource(args.file) as source:
            result = IntakeService(repository).import_lines(source.lines())
        return result.to_dict(), int(bool(result.errors))
    if args.command == "analyze":
        return run_analysis(repository, args)
    try:
        with executor_owner(repository.path):
            repository.recover_interrupted()
    except JobError as exc:
        if exc.code != "executor_busy":
            raise
    job = require_job(repository.get_job(args.job_id))
    if args.command == "status":
        return asdict(job), 0
    report = repository.get_report(job.job_id)
    if report is None:
        raise JobError("report_unavailable", f"отчёт недоступен при статусе {job.status}")
    return asdict(report), 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result, code = run_command(args)
    except KeyboardInterrupt:
        print("Пакет остановлен.", file=sys.stderr)
        return 130
    except (JobError, OSError, ValueError, sqlite3.Error) as exc:
        error_code = exc.code if isinstance(exc, JobError) else "command_failed"
        print(json.dumps({"code": error_code, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
