"""Mirror result models: outcomes, discrepancies, runs and baseline-vs-candidate deltas."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from pgchangeling.mirror.cases import MirrorCase


class Verdict(StrEnum):
    REGRESSION = "REGRESSION"
    NEUTRAL = "NEUTRAL"
    USEFUL = "USEFUL"


class DiffKind(StrEnum):
    STATUS = "STATUS"  # different HTTP status
    SCHEMA = "SCHEMA"  # field present on one side only
    VALUE = "VALUE"  # same path, different value
    STREAM = "STREAM"  # stream aggregate or chunk structure differs
    ERROR = "ERROR"  # one side had a connection error
    EXPECT = "EXPECT"  # a side does not match the case's spec expectation


class Discrepancy(BaseModel):
    case: str
    kind: DiffKind
    path: str  # where in the normalized output; "status" for the HTTP status
    side: str  # the side compared against the reference
    reference: str  # the reference side's name, or "expect"
    reference_value: str  # truncated JSON repr, "<absent>" if missing
    other_value: str
    correctness: bool  # a correctness discrepancy vetoes any verdict but REGRESSION


class Outcome(BaseModel):
    """What one side returned for one case, before normalization."""

    side: str
    status: int | None = None
    content_type: str | None = None
    body: Any = None  # parsed JSON body, if the response was JSON
    text: str | None = None  # raw text, if it was neither JSON nor a stream
    chunks: list[Any] | None = None  # parsed SSE data chunks, for a stream
    aggregate: dict[str, Any] | None = None  # concatenated stream, see runner.parse_sse
    error: str | None = None  # connection or protocol error; status is then None
    elapsed_ms: float = 0.0
    raw_sha256: str | None = None


class CaseResult(BaseModel):
    case: MirrorCase
    request_body: dict[str, Any]
    outcomes: dict[str, Outcome]
    discrepancies: list[Discrepancy] = Field(default_factory=list)
    rules_applied: list[str] = Field(default_factory=list)


class MirrorRun(BaseModel):
    id: str
    mode: str = "parity"
    model: str
    sides: dict[str, str]  # name -> base URL, in order; the first is the reference
    reference: str
    started_at: datetime
    finished_at: datetime
    results: list[CaseResult]

    @property
    def discrepancies(self) -> list[Discrepancy]:
        return [d for r in self.results for d in r.discrepancies]


def verdict_for(fixed: list[Discrepancy], introduced: list[Discrepancy]) -> Verdict:
    """REGRESSION on any introduced correctness discrepancy (a gate, not a weight); USEFUL if
    something was fixed and nothing introduced; NEUTRAL otherwise."""
    if any(d.correctness for d in introduced):
        return Verdict.REGRESSION
    if fixed and not introduced:
        return Verdict.USEFUL
    return Verdict.NEUTRAL


class MirrorDelta(BaseModel):
    """Baseline run against candidate run over the same cases."""

    baseline_id: str
    candidate_id: str
    fixed: list[Discrepancy]  # in the baseline, gone in the candidate
    introduced: list[Discrepancy]  # new in the candidate
    unchanged: list[Discrepancy]  # in both (candidate's copy)

    @property
    def verdict(self) -> Verdict:
        return verdict_for(self.fixed, self.introduced)

    @property
    def gated(self) -> bool:
        return any(d.correctness for d in self.introduced)

    @property
    def reasons(self) -> list[str]:
        out: list[str] = []
        bad = [d for d in self.introduced if d.correctness]
        if bad:
            out.append(f"introduced correctness discrepancies: {len(bad)} (veto)")
        other = len(self.introduced) - len(bad)
        if other:
            out.append(f"introduced non-correctness discrepancies: {other}")
        if self.fixed:
            out.append(f"discrepancies fixed: {len(self.fixed)}")
        if not out:
            out.append("no discrepancy changed")
        return out
