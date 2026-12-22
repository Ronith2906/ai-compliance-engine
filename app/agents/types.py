from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Finding:
    """One comparison a worker made (or could not make), shown to reviewers as is."""

    item: str
    status: str  # "compared" | "not_checked"
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkerInput:
    document_type: str
    figures: dict[str, Any]  # figures the intake agent extracted, quotes already checked
    source_values: dict[str, Any]
    text: str = ""
    pdf: bytes = b""


@dataclass(frozen=True)
class WorkerResult:
    worker: str
    # Rule variables this worker computed. Decimals travel as strings.
    facts: dict[str, Any] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    error: str | None = None
