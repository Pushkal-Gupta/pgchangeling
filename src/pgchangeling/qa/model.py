"""The release-testing report contract.

One report per package, written to ``qa/report.json``. Every one of the 24 technique ids in
:data:`TECHNIQUE_IDS` must appear, and each must be ``ok`` or carry ``applies=False`` with a
reason of at least one sentence. :func:`gate` is the one place that rule lives.

Part B (white-box) imports :class:`TechniqueResult`, :class:`Metric` and :class:`QAContext`
from here; keep these names and fields stable.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Family = Literal["black", "white", "gray"]
Side = Literal["original", "port", "both", "artifact"]

BLACK_IDS: tuple[str, ...] = (
    "ep",
    "bva",
    "decision",
    "state",
    "usecase",
    "errorguess",
    "pairwise",
    "fuzz",
)
WHITE_IDS: tuple[str, ...] = (
    "statement",
    "branch",
    "path",
    "condition",
    "mcc",
    "mcdc",
    "loop",
    "dataflow",
    "mutation",
    "static",
)
GRAY_IDS: tuple[str, ...] = (
    "matrix",
    "regression",
    "pattern",
    "oat",
    "artifact",
    "security",
)
TECHNIQUE_IDS: tuple[str, ...] = BLACK_IDS + WHITE_IDS + GRAY_IDS

FAMILY_OF: dict[str, Family] = {
    **{i: "black" for i in BLACK_IDS},
    **{i: "white" for i in WHITE_IDS},
    **{i: "gray" for i in GRAY_IDS},
}


class Metric(BaseModel):
    """A measured quantity: ``hit`` out of ``total`` (lines, branches, paths, mutants...)."""

    model_config = ConfigDict(extra="forbid")

    name: str = ""
    hit: int = 0
    total: int = 0

    @property
    def ratio(self) -> float:
        return 1.0 if self.total == 0 else self.hit / self.total


class TechniqueResult(BaseModel):
    """The outcome of one technique for one package."""

    model_config = ConfigDict(extra="forbid")

    id: str
    family: Family
    applies: bool = True
    why_not: str = ""
    side: Side = "both"
    cases: int = 0
    passed: int = 0
    tape: str = ""
    metric: Metric = Field(default_factory=Metric)
    bar: str = ""
    ok: bool = False
    notes: str = ""

    @classmethod
    def not_applicable(cls, tid: str, why: str, *, side: Side = "both") -> TechniqueResult:
        """A technique that does not apply, with the reason a reviewer reads."""
        return cls(
            id=tid,
            family=FAMILY_OF.get(tid, "gray"),
            applies=False,
            why_not=why,
            side=side,
            ok=False,
        )


class Upstream(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: str = ""
    version: str = ""


class QAReport(BaseModel):
    """The whole report: ``qa/report.json``."""

    model_config = ConfigDict(extra="forbid")

    package: str = ""
    version: str = ""
    language: str = ""
    upstream: Upstream = Field(default_factory=Upstream)
    techniques: list[TechniqueResult] = Field(default_factory=list)
    tools: dict[str, str] = Field(default_factory=dict)
    verdict: Literal["pass", "fail"] = "fail"
    date: str = ""

    def by_id(self) -> dict[str, TechniqueResult]:
        return {t.id: t for t in self.techniques}


class QAContext(BaseModel):
    """What every technique runner gets: where things are and how to run the port.

    ``root`` is the package directory (the one holding ``qa/spec.toml``). ``port_cmd`` is the
    command that serves the port for replay (see ``pgchangeling replay --serve``); empty means
    the port is not available, and techniques that need it say so.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    root: Path
    port_cmd: list[str] = Field(default_factory=list)
    out_dir: Path | None = None
    seed: int = 0
    fuzz_cases: int = 200
    time_limit_s: float = 1.0
    install_tools: bool = False  # fetch missing audit tools from their official registry
    tools: dict[str, str] = Field(default_factory=dict)

    @property
    def qa_dir(self) -> Path:
        """Where ``spec.toml``, ``report.json`` and ``REPORT.md`` live."""
        return self.out_dir if self.out_dir is not None else self.root / "qa"

    @property
    def tape_dir(self) -> Path:
        """Where each technique's tape goes: ``shadow/qa/<id>.jsonl`` under ``root``."""
        return self.root / "shadow" / "qa"


_SENTENCE = re.compile(r"[A-Za-z].{8,}[.!?]\s*$", re.DOTALL)


def is_sentence(text: str) -> bool:
    """True when ``text`` reads as at least one sentence: words, then a full stop."""
    text = text.strip()
    return bool(_SENTENCE.search(text)) and len(text.split()) >= 3


def gate(report: QAReport) -> list[str]:
    """Every reason the report fails the release gate; empty means it passes."""
    problems: list[str] = []
    seen = report.by_id()
    for tid in TECHNIQUE_IDS:
        t = seen.get(tid)
        if t is None:
            problems.append(f"{tid}: missing from the report")
            continue
        if t.applies:
            if not t.ok:
                problems.append(f"{tid}: did not meet its bar ({t.bar or 'no bar given'})")
        elif not is_sentence(t.why_not):
            problems.append(f"{tid}: marked not applicable without a one-sentence reason")
    extra = sorted(set(seen) - set(TECHNIQUE_IDS))
    problems.extend(f"{tid}: not a known technique id" for tid in extra)
    return problems
