"""Parallel worker agents.

To add one: subclass Worker, declare `document_types`, implement `run`, and append
an instance to WORKERS. If it computes a new fact, register the variable in
app/playbook/conditions.py so rules can use it. The pipeline logs and merges results
generically. Workers must not touch the database.
"""

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, localcontext

from app.agents.types import Finding, WorkerInput, WorkerResult


class Worker(ABC):
    name: str
    document_types: frozenset[str]

    @abstractmethod
    def run(self, data: WorkerInput) -> WorkerResult: ...


class MathCheckWorker(Worker):
    """Compares extracted numbers with source values. Plain arithmetic, no LLM."""

    name = "math_check"
    document_types = frozenset({"nav_statement", "position_report"})

    def run(self, data: WorkerInput) -> WorkerResult:
        with localcontext() as ctx:
            ctx.prec = 34
            if data.document_type == "nav_statement":
                return self._nav(data)
            return self._positions(data)

    def _nav(self, data: WorkerInput) -> WorkerResult:
        reported = data.figures.get("nav")
        source = data.source_values.get("nav")
        if reported is None or source is None:
            needed = "a readable NAV in the document" if reported is None else 'source_values "nav"'
            return self._not_checked("nav", needed)
        extracted, src = Decimal(reported["value"]), Decimal(source)
        if src == 0:
            return self._not_checked("nav", "a non-zero source NAV")
        bps = abs(extracted - src) / abs(src) * 10000
        return WorkerResult(
            self.name,
            {"nav_mismatch_bps": _plain(bps)},
            [
                Finding(
                    "nav",
                    "compared",
                    {
                        "extracted": _plain(extracted),
                        "source": _plain(src),
                        "difference": _plain(extracted - src),
                        "mismatch_bps": _plain(bps),
                        "quote": reported["quote"],
                        "source_provenance": "caller-supplied, unverified",
                    },
                )
            ],
        )

    def _positions(self, data: WorkerInput) -> WorkerResult:
        current = data.figures.get("positions") or []
        priors = data.source_values.get("prior_positions") or {}
        if not current or not priors:
            needed = (
                "readable positions in the document" if not current else 'source_values "prior_positions"'
            )
            return self._not_checked("positions", needed)

        findings, changes = [], []
        # Later duplicates must not hide earlier ones, so a repeated name is unusable.
        by_name: dict[str, list] = {}
        for p in current:
            by_name.setdefault(_key(p["name"]), []).append(p)
        prior_by_name = {_key(k): (k, v) for k, v in priors.items()}

        for key in sorted(by_name.keys() | prior_by_name.keys()):
            rows = by_name.get(key, [])
            label = rows[0]["name"] if rows else prior_by_name[key][0]
            problem = None
            if len(rows) > 1:
                problem = "one row per position; this name appears more than once"
            elif not rows:
                problem = "the current value; this position is only in the prior period"
            elif key not in prior_by_name:
                problem = "a prior-period value for this position"
            elif Decimal(prior_by_name[key][1]) == 0:
                problem = "a non-zero prior-period value"
            if problem:
                findings.append(Finding(label, "not_checked", {"needed": problem}))
                continue
            now, before = Decimal(rows[0]["value"]), Decimal(prior_by_name[key][1])
            pct = abs(now - before) / abs(before) * 100
            changes.append(pct)
            findings.append(
                Finding(
                    label,
                    "compared",
                    {
                        "extracted": _plain(now),
                        "source": _plain(before),
                        "difference": _plain(now - before),
                        "change_pct": _plain(pct),
                        "quote": rows[0]["quote"],
                        "source_provenance": "caller-supplied, unverified",
                    },
                )
            )
        facts = {"max_position_change_pct": _plain(max(changes))} if changes else {}
        return WorkerResult(self.name, facts, findings)

    def _not_checked(self, item: str, needed: str) -> WorkerResult:
        return WorkerResult(self.name, {}, [Finding(item, "not_checked", {"needed": needed})])


def _plain(value: Decimal) -> str:
    return format(value, "f")  # never exponent notation


def _key(name: str) -> str:
    return " ".join(name.split()).casefold()


WORKERS: list[Worker] = [MathCheckWorker()]


def run_workers(data: WorkerInput, workers: list[Worker] | None = None) -> list[WorkerResult]:
    """Run every applicable worker in parallel. A crash becomes an error result."""
    selected = [w for w in (WORKERS if workers is None else workers) if data.document_type in w.document_types]
    if not selected:
        return []

    def guarded(worker: Worker) -> WorkerResult:
        try:
            return worker.run(data)
        except Exception as exc:
            return WorkerResult(worker.name, error=f"{type(exc).__name__}: {exc}")

    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        return list(pool.map(guarded, selected))  # map keeps a deterministic order
