from dataclasses import asdict

from labcheck.analyzers import AnalysisContext
from labcheck.lab2_similarity.models import Submission as SimilaritySubmission
from labcheck.lab2_similarity.pipeline import build_features, extract_template_ngrams
from labcheck.lab2_similarity.similarity import jaccard_score, top_candidates
from labcheck.models import AnalysisReport, Submission


class ASTTemplateAnalyzer:
    """Сравнивает сдачу с разрешённым шаблоном по 3-граммам из ЛР 2."""

    analyzer_id = "ast_template"
    analyzer_version = "1.1"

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


class PeerSimilarityAnalyzer:
    analyzer_id = "peer_similarity"
    analyzer_version = "1.0"

    def __init__(self, peers: tuple[Submission, ...]) -> None:
        self.peers = peers

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        template = extract_template_ngrams(context.assignment.template)

        def features(item: Submission):
            return build_features(SimilaritySubmission(
                item.submission_id, item.assignment_id, item.student_id, 1, item.submission_id, item.code,
            ), template_ngrams=template)

        matches = top_candidates(
            features(submission), [features(peer) for peer in self.peers],
            threshold=0.45, token_threshold=0.35,
        )
        return AnalysisReport(
            submission.submission_id, self.analyzer_id, self.analyzer_version,
            rubric_feedback=("Сходство по коду служит основанием для ручной проверки.",),
            peer_matches=tuple(asdict(match) for match in matches),
        )
