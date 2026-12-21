import json
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import List, Optional

from .exceptions import ImageNotMappedError, RegistryUnavailableError
from .http_interface import GreenCIMissingError

MAX_REASON_LENGTH = 300


class FailureCategory(str, Enum):
    CI_MISSING = "CI_MISSING"
    CI_FAILED = "CI_FAILED"
    REGISTRY = "REGISTRY"
    BUILD_SETUP = "BUILD_SETUP"
    CONFIG = "CONFIG"


_CATEGORY_ORDER = (
    FailureCategory.CI_MISSING,
    FailureCategory.CI_FAILED,
    FailureCategory.REGISTRY,
    FailureCategory.BUILD_SETUP,
    FailureCategory.CONFIG,
)


@dataclass
class RepoFailure:
    repo: str
    branch: str
    branch_hash: Optional[str]
    category: FailureCategory
    reason: str


def classify_exception(exc: Exception) -> FailureCategory:
    if isinstance(exc, GreenCIMissingError):
        return FailureCategory.CI_MISSING
    if isinstance(exc, RegistryUnavailableError):
        return FailureCategory.REGISTRY
    if isinstance(exc, ImageNotMappedError):
        return FailureCategory.CONFIG
    return FailureCategory.BUILD_SETUP


def reason_from_exception(
    exc: Exception, secrets: Optional[List[str]] = None
) -> str:
    # redact each non-empty secret, then collapse to a single line and cap the length
    text = str(exc)
    for secret in secrets or []:
        if secret:
            text = text.replace(secret, "***")
    return " ".join(text.split())[:MAX_REASON_LENGTH]


def _sort_key(failure: RepoFailure):
    return (_CATEGORY_ORDER.index(failure.category), failure.repo)


def format_failures_table(failures: List[RepoFailure]) -> str:
    # report order: CI_MISSING, CI_FAILED, REGISTRY, BUILD_SETUP, CONFIG, then repo
    headers = ["repo", "branch", "hash", "category", "reason"]
    rows = [
        [
            failure.repo,
            failure.branch,
            failure.branch_hash or "-",
            failure.category.value,
            failure.reason,
        ]
        for failure in sorted(failures, key=_sort_key)
    ]
    widths = [
        max([len(header)] + [len(row[i]) for row in rows])
        for i, header in enumerate(headers)
    ]
    lines = [
        "  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)).rstrip()
    ]
    lines += [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        for row in rows
    ]
    return "\n".join(lines)


def write_failures_json(failures: List[RepoFailure], path: Path) -> None:
    payload = [
        {**asdict(failure), "category": failure.category.value}
        for failure in sorted(failures, key=_sort_key)
    ]
    path.write_text(json.dumps(payload, indent=2))
