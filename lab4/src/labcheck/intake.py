"""Сервис приёма сдач."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from labcheck.errors import IntakeError
from labcheck.models import Submission
from labcheck.parser import parse_line


class SubmissionRepository(Protocol):
    def accept(self, submission: Submission) -> tuple[Submission, bool]: ...


@dataclass
class ImportResult:
    accepted: int = 0
    duplicate: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"accepted": self.accepted, "duplicate": self.duplicate, "errors": self.errors}


class IntakeService:
    def __init__(self, repository: SubmissionRepository) -> None:
        self.repository = repository

    def accept(self, submission: Submission) -> tuple[Submission, bool]:
        """Принять сдачу.

        Возвращает (сдача, is_duplicate). Для дубликата возвращается та сдача,
        которая уже лежит в репозитории. При конфликте бросает ConflictError,
        старая запись при этом остаётся как была.
        """
        return self.repository.accept(submission)

    def import_lines(self, lines: Iterable[str]) -> ImportResult:
        """Импортировать строки JSONL. Плохая строка попадает в errors, импорт идёт дальше."""
        result = ImportResult()
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue  # пустые строки просто пропускаем
            try:
                submission = parse_line(line)
                _, is_duplicate = self.accept(submission)
            except IntakeError as exc:
                result.errors.append({"line": number, **exc.to_dict()})
                continue
            if is_duplicate:
                result.duplicate += 1
            else:
                result.accepted += 1
        return result
