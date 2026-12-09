"""Синхронный анализ ЛР 1–2 и управляемый адаптер для проверок."""

from concurrent.futures import CancelledError
from dataclasses import dataclass
from threading import Event
from typing import Protocol

from labcheck.analysis import AnalysisService
from labcheck.analyzers import AnalysisContext
from labcheck.errors import AnalyzerError
from labcheck.lab2_similarity.models import Submission as SimilaritySubmission
from labcheck.lab2_similarity.pipeline import build_features
from labcheck.lab2_similarity.similarity import jaccard_score
from labcheck.models import AnalysisReport, Submission


class AnalysisAdapter(Protocol):
    def __call__(self, analyzer_id: str, submission: Submission, stop: Event) -> AnalysisReport: ...


def analysis_adapter(service: AnalysisService) -> AnalysisAdapter:
    def run(analyzer_id: str, submission: Submission, stop: Event) -> AnalysisReport:
        if stop.is_set():
            raise CancelledError()
        report = service.run(analyzer_id, submission)
        if stop.is_set():
            raise CancelledError()
        return report

    return run


class ASTTemplateAnalyzer:
    """Сравнивает сдачу с разрешённым шаблоном по 3-граммам из ЛР 2."""

    analyzer_id = "ast_template"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        template = context.assignment.template
        score = None
        if template.strip():
            left = build_features(SimilaritySubmission(
                submission.submission_id, submission.assignment_id, submission.student_id,
                1, submission.submission_id, submission.code,
            ))
            right = build_features(SimilaritySubmission(
                "template", submission.assignment_id, "template", 1, "template", template, True,
            ))
            if left.ast_ngrams is None or right.ast_ngrams is None:
                score = jaccard_score(left.token_ngrams, right.token_ngrams)
                feedback = "При разборе AST возникла ошибка, использованы токены."
            else:
                score = jaccard_score(left.ast_ngrams, right.ast_ngrams)
                feedback = "Сходство с разрешённым шаблоном по нормализованному AST."
        else:
            feedback = "Для задания не задан шаблон."
        return AnalysisReport(
            submission.submission_id, self.analyzer_id, self.analyzer_version,
            similarity=round(score, 6) if score is not None else None,
            rubric_feedback=(feedback,),
        )


@dataclass(frozen=True)
class SlowAdapter:
    delay: float | None = 0.0
    fail: bool = False
    started: Event | None = None

    def __call__(self, analyzer_id: str, submission: Submission, stop: Event) -> AnalysisReport:
        if self.started is not None:
            self.started.set()
        if stop.wait(self.delay):
            raise CancelledError()
        if self.fail:
            raise AnalyzerError("adapter_failed", "управляемая ошибка адаптера")
        return AnalysisReport(submission.submission_id, analyzer_id, "test")
