"""Параметры задания, политика повторов и модель ручного решения."""

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import StrEnum

from labcheck.models import Assignment


class JobError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Outcome(StrEnum):
    NO_ISSUE = "no_issue"
    NEEDS_CLARIFICATION = "needs_clarification"
    POLICY_VIOLATION = "policy_violation"


@dataclass(frozen=True)
class TeacherDecision:
    decision_id: str
    report_id: str
    teacher_id: str
    outcome: str
    rationale: str
    created_at: str
    feedback: str


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    backoff_seconds: float = 0.1
    jitter: float = 0.2
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 10:
            raise ValueError("max_attempts должен быть целым числом от 1 до 10")
        for name, value, low, high in (
            ("backoff_seconds", self.backoff_seconds, 0, 60),
            ("jitter", self.jitter, 0, 1),
            ("timeout_seconds", self.timeout_seconds, 0.001, 3600),
        ):
            if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{name} должен лежать в диапазоне [{low}, {high}]")

    def delay(self, attempt_no: int, random_value: float) -> float:
        delay = self.backoff_seconds * 2 ** (attempt_no - 1)
        return min(60.0, delay * (1 + self.jitter * random_value))


@dataclass(frozen=True)
class JobConfig:
    analyzer_id: str
    analyzer_version: str
    plugin: str | None
    assignment: Assignment | None
    retry: RetryPolicy
    peer_ids: tuple[str, ...] = ()

    def encode(self) -> str:
        payload = asdict(self)
        if not self.peer_ids:
            payload.pop("peer_ids")
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)

    @classmethod
    def decode(cls, value: str) -> "JobConfig":
        payload = json.loads(value)
        assignment = payload["assignment"]
        payload["assignment"] = Assignment(**assignment) if assignment is not None else None
        payload["retry"] = RetryPolicy(**payload["retry"])
        payload["peer_ids"] = tuple(payload.get("peer_ids", ()))
        return cls(**payload)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
