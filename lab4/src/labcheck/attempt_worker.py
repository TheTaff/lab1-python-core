"""Выделенный процесс для одной попытки анализа."""

import json
import math
import sys
from dataclasses import asdict
from pathlib import Path

from labcheck.analysis import AnalysisService
from labcheck.analyzers import InMemoryAssignmentCatalog
from labcheck.errors import AnalyzerError, TransientAnalyzerError
from labcheck.jobs import JobConfig
from labcheck.plugins import load_registry
from labcheck.repository import SQLiteJournal


def evaluate(journal: SQLiteJournal, job_id: str) -> dict:
    job = journal.job(job_id)
    config = JobConfig.decode(job["config"])
    submission = journal.submission(job["submission_id"])
    peers = tuple(journal.submission(peer_id) for peer_id in config.peer_ids)
    try:
        registry = load_registry(config.plugin, peers)
        if registry.create(config.analyzer_id).analyzer_version != config.analyzer_version:
            raise AnalyzerError("plugin_changed", "версия плагина изменилась")
        catalog = InMemoryAssignmentCatalog([config.assignment] if config.assignment else [])
        report = AnalysisService(registry, catalog).run(config.analyzer_id, submission)
        for value in (report.score, report.similarity):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                raise AnalyzerError("invalid_report", "некорректное числовое поле")
        if not isinstance(report.rubric_feedback, (tuple, list)) or not all(
            isinstance(item, str) for item in report.rubric_feedback
        ):
            raise AnalyzerError("invalid_report", "некорректные рекомендации")
        result = asdict(report)
        json.dumps(result, ensure_ascii=False, allow_nan=False)
        return {"report": result}
    except AnalyzerError as exc:
        return {"error_code": exc.code if isinstance(exc.code, str) else "",
                "transient": isinstance(exc, TransientAnalyzerError)}
    except (TypeError, ValueError, OverflowError):
        return {"error_code": "invalid_report", "transient": False}
    except Exception:
        return {"error_code": "analyzer_failed", "transient": False}


def main() -> None:
    if sys.argv[1] == "--describe":
        _, plugin, analyzer_id, destination = sys.argv[1:]
        try:
            analyzer = load_registry(plugin).create(analyzer_id)
            result = {"version": analyzer.analyzer_version}
        except AnalyzerError as exc:
            result = {"error_code": exc.code}
    else:
        database, job_id, destination = sys.argv[1:]
        result = evaluate(SQLiteJournal(database), job_id)
    Path(destination).write_text(json.dumps(result, ensure_ascii=True, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
