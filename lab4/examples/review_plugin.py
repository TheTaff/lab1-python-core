"""Пример подключаемого анализатора из доверенного модуля."""

from labcheck.analyzers import AnalysisContext, count_non_empty
from labcheck.models import AnalysisReport, Evidence, Submission


class CodeLines:
    analyzer_id = "code_lines"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        evidence = tuple(
            Evidence("code", number, number, "непустая строка кода")
            for number, line in enumerate(submission.code.splitlines(), start=1)
            if line.strip()
        )[:1]
        count = count_non_empty(submission.code)
        return AnalysisReport(
            submission.submission_id, self.analyzer_id, self.analyzer_version,
            rubric_feedback=(f"Непустых строк кода: {count}.",), evidence=evidence,
        )
