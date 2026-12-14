"""Загрузка плагинов из доверенной конфигурации оператора."""

import ast
import re
from importlib import import_module

from labcheck.analyzers import AnalysisContext, LengthAnalyzer
from labcheck.ast_template import ASTTemplateAnalyzer, PeerSimilarityAnalyzer
from labcheck.errors import AnalyzerError, TransientAnalyzerError
from labcheck.models import AnalysisReport, Submission
from labcheck.registry import AnalyzerRegistry, default_registry


class FaultDemoAnalyzer:
    """Локальный плагин для сценариев отказа по условным идентификаторам."""

    analyzer_id = "fault_demo"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        if submission.student_id == "student-02":
            raise TransientAnalyzerError("dependency_unavailable", "учебная зависимость недоступна")
        if submission.student_id == "student-03":
            try:
                ast.parse(submission.code)
            except SyntaxError as exc:
                raise AnalyzerError("invalid_code", "код не разбирается") from exc
            raise AnalyzerError("invalid_code", "учебный отказ валидации кода")
        base = LengthAnalyzer().analyze(submission, context)
        return AnalysisReport(
            submission.submission_id, self.analyzer_id, self.analyzer_version,
            rubric_feedback=base.rubric_feedback,
        )


def load_registry(plugin: str | None = None, peers: tuple[Submission, ...] = ()) -> AnalyzerRegistry:
    registry = default_registry()
    registry.register(ASTTemplateAnalyzer.analyzer_id, ASTTemplateAnalyzer)
    registry.register(FaultDemoAnalyzer.analyzer_id, FaultDemoAnalyzer)
    registry.register(PeerSimilarityAnalyzer.analyzer_id, lambda: PeerSimilarityAnalyzer(peers))
    if plugin is None:
        return registry

    module, separator, name = plugin.partition(":")
    if not separator or not name.isidentifier() or not all(part.isidentifier() for part in module.split(".")):
        raise AnalyzerError("invalid_plugin", "ожидается module:Class")
    try:
        factory = getattr(import_module(module), name)
        candidate = factory()
    except (ImportError, OSError) as exc:
        raise TransientAnalyzerError("plugin_unavailable", "модуль или зависимость недоступны") from exc
    except Exception as exc:
        raise AnalyzerError("invalid_plugin", "плагин не удалось создать") from exc
    for field in ("analyzer_id", "analyzer_version"):
        value = getattr(candidate, field, None)
        if not isinstance(value, str) or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value) is None:
            raise AnalyzerError("invalid_plugin", f"неверное поле {field}")
    if not callable(getattr(candidate, "analyze", None)) or candidate.analyzer_id in registry.ids():
        raise AnalyzerError("invalid_plugin", "плагину нужен свой analyzer_id и метод analyze")
    registry.register(candidate.analyzer_id, factory)
    return registry
