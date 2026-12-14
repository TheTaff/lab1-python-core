from __future__ import annotations

import ast
import io
import json
import tokenize
from pathlib import Path
from typing import Iterator

from labcheck.models import CodeFeatures, Submission
from labcheck.lab1_intake.errors import IntakeError
from labcheck.lab1_intake.parser import parse_dict

_SKIP_TOKEN_TYPES = {
    tokenize.ENCODING,
    tokenize.ENDMARKER,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.COMMENT,
}


def iter_submissions(jsonl_path: str | Path, *, errors: list[dict] | None = None) -> Iterator[Submission]:
    """Ленивое чтение JSONL построчно через генератор без загрузки всего корпуса в память."""
    path = Path(jsonl_path)
    with path.open("rb") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                yield _parse_submission(json.loads(stripped))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                if errors is not None:
                    errors.append({"line": line_no, "code": "invalid_json", "message": str(exc)})
            except IntakeError as exc:
                if errors is not None:
                    errors.append({"line": line_no, **exc.to_dict()})


def _parse_submission(payload: object) -> Submission:
    if not isinstance(payload, dict):
        raise IntakeError("invalid_type", "ожидался объект сдачи")
    if {"submitted_at", "text", "ai_declaration"} & payload.keys():
        accepted = parse_dict(payload)
        return Submission(
            accepted.submission_id, accepted.assignment_id, accepted.student_id, 1,
            accepted.submission_id, accepted.code,
        )
    fields = {"submission_id", "assignment_id", "student_id", "family_id", "attempt", "code", "is_template"}
    unknown = payload.keys() - fields
    if unknown:
        raise IntakeError("unknown_field", f"неизвестное поле {min(unknown)}")
    for key in ("submission_id", "assignment_id", "student_id", "family_id", "code"):
        if key not in payload:
            raise IntakeError("missing_field", f"нет поля {key}", key)
        if not isinstance(payload[key], str) or (key != "code" and not payload[key].strip()):
            raise IntakeError("invalid_type", f"некорректное поле {key}", key)
    if type(payload.get("attempt")) is not int or payload["attempt"] < 1:
        raise IntakeError("invalid_type", "attempt должен быть положительным целым", "attempt")
    if type(payload.get("is_template", False)) is not bool:
        raise IntakeError("invalid_type", "is_template должен быть булевым", "is_template")
    return Submission(**payload)


def _extract_token_stream(code: str) -> list[tuple[str, int]]:
    """Извлекает значимые токены и номера строк, отбрасывая комментарии и форматирование."""
    if not code.strip():
        return []

    tokens: list[tuple[str, int]] = []
    reader = io.StringIO(code).readline
    try:
        for tok in tokenize.generate_tokens(reader):
            if tok.type in _SKIP_TOKEN_TYPES:
                continue
            if tok.type == tokenize.NAME:
                norm = f"NAME:{tok.string}"
            elif tok.type == tokenize.NUMBER:
                norm = "NUM"
            elif tok.type == tokenize.STRING:
                norm = "STR"
            elif tok.type == tokenize.OP:
                norm = f"OP:{tok.string}"
            else:
                norm = f"TOK:{tokenize.tok_name[tok.type]}"
            line_no = tok.start[0] if tok.start else 1
            tokens.append((norm, line_no))
    except (tokenize.TokenError, SyntaxError):
        # Возвращаем токены, собранные до синтаксического обрыва, чтобы работал token fallback
        pass
    return tokens


def _make_ngrams_with_lines(
    items: list[tuple[str, int]],
    n: int = 3,
) -> tuple[set[tuple[str, ...]], dict[tuple[str, ...], list[int]]]:
    ngrams: set[tuple[str, ...]] = set()
    spans: dict[tuple[str, ...], list[int]] = {}
    if len(items) < n:
        return ngrams, spans

    for i in range(len(items) - n + 1):
        gram = tuple(t for t, _ in items[i : i + n])
        ngrams.add(gram)
        start, end = items[i][1], items[i + n - 1][1]
        existing = spans.get(gram)
        if existing is None:
            spans[gram] = [start, end]
        else:
            existing[1] = end
    return ngrams, spans


class _NameNormalizer(ast.NodeTransformer):
    """Нормализует имена переменных, аргументов и функций в порядке первого появления."""

    def __init__(self) -> None:
        self._mapping: dict[str, str] = {}
        self._counter = 0

    def _norm(self, raw: str) -> str:
        if raw not in self._mapping:
            self._mapping[raw] = f"id_{self._counter}"
            self._counter += 1
        return self._mapping[raw]

    def visit_Name(self, node: ast.Name) -> ast.AST:
        node.id = self._norm(node.id)
        return self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.arg = self._norm(node.arg)
        return self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        node.name = self._norm(node.name)
        return self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        node.name = self._norm(node.name)
        return self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        node.name = self._norm(node.name)
        return self.generic_visit(node)


def _normalize_ast(tree: ast.AST) -> None:
    """Сохраняет порядок NodeTransformer без пересборки списков узлов."""
    names: dict[str, str] = {}
    fields = {ast.Name: "id", ast.arg: "arg", ast.FunctionDef: "name",
              ast.AsyncFunctionDef: "name", ast.ClassDef: "name"}
    stack = [tree]
    while stack:
        node = stack.pop()
        field = fields.get(type(node))
        if field is not None:
            name = getattr(node, field)
            if name not in names:
                names[name] = f"id_{len(names)}"
            setattr(node, field, names[name])
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _dump_parts(node: ast.AST) -> list[str]:
    dumped = ast.dump(node, include_attributes=False)
    return [part for item in dumped.replace("(", " ").replace(")", " ").split(",")
            if (part := item.strip(" "))]


_MODULE_SUFFIX_PARTS = len(_dump_parts(ast.Module(body=[], type_ignores=[]))) - 1


def _ast_features(
    code: str, n: int, fast: bool, with_evidence: bool,
) -> tuple[set[tuple[str, ...]] | None, str | None, dict[tuple[str, ...], tuple[int, int]]]:
    if not code.strip():
        return set(), None, {}
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return None, f"{type(exc).__name__}: {exc.msg} (line {exc.lineno})", {}

    if fast:
        _normalize_ast(tree)
    else:
        _NameNormalizer().visit(tree)
    parts = _dump_parts(tree)
    locations: list[tuple[int, int]] = []
    if with_evidence:
        for index, statement in enumerate(tree.body):
            span = (statement.lineno, statement.end_lineno or statement.lineno)
            if fast and index == len(tree.body) - 1:
                # Последний оператор уже присутствует в дампе модуля.
                count = len(parts) - len(locations) - _MODULE_SUFFIX_PARTS
            else:
                count = len(_dump_parts(statement))
            locations.extend([span] * count)

    grams = set()
    spans = {}
    for index in range(len(parts) - n + 1):
        gram = tuple(parts[index:index + n])
        grams.add(gram)
        last = index + n - 1
        if last < len(locations) and gram not in spans:
            spans[gram] = (locations[index][0], locations[last][1])
    return grams, None, spans


def extract_template_ngrams(template_code: str, ngram_size: int = 3) -> set[tuple[str, ...]]:
    """Строит множество 3-грамм из разрешённого шаблона задания."""
    tokens = _extract_token_stream(template_code)
    ngrams, _ = _make_ngrams_with_lines(tokens, n=ngram_size)
    return ngrams


def build_features(
    sub: Submission,
    template_ngrams: set[tuple[str, ...]] | None = None,
    ngram_size: int = 3,
    fast_ast: bool = True,
    *,
    with_evidence: bool = True,
) -> CodeFeatures:
    """Конвейер validate -> features для одной сдачи."""
    tpl_set = template_ngrams or set()
    raw_tokens = _extract_token_stream(sub.code)
    token_ngrams, token_spans = _make_ngrams_with_lines(raw_tokens, n=ngram_size)
    tpl_overlap = token_ngrams & tpl_set
    ast_ngrams, ast_err, ast_spans = _ast_features(sub.code, ngram_size, fast_ast, with_evidence)
    fallback_used = ast_ngrams is None

    return CodeFeatures(
        submission_id=sub.submission_id,
        assignment_id=sub.assignment_id,
        student_id=sub.student_id,
        attempt=sub.attempt,
        token_ngrams=token_ngrams,
        template_ngrams=tpl_overlap,
        token_line_spans=token_spans,
        ast_ngrams=ast_ngrams,
        ast_error=ast_err,
        ast_line_spans=ast_spans,
        fallback_used=fallback_used,
        is_empty=(len(token_ngrams) == 0),
    )


def iter_feature_pipeline(
    jsonl_path: str | Path,
    templates_by_assignment: dict[str, set[tuple[str, ...]]] | None = None,
    ngram_size: int = 3,
    fast_ast: bool = True,
    *,
    errors: list[dict] | None = None,
) -> Iterator[CodeFeatures]:
    """Ленивый конвейер read -> validate -> features."""
    tpl_map = templates_by_assignment or {}
    for sub in iter_submissions(jsonl_path, errors=errors):
        if sub.is_template:
            continue
        yield build_features(
            sub,
            template_ngrams=tpl_map.get(sub.assignment_id),
            ngram_size=ngram_size,
            fast_ast=fast_ast,
        )
