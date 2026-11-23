"""The problem catalog: every database problem the project has made a decision about.

One entry per problem in the self-healing taxonomy (classes 1–11, 90 problems)
plus the project's own class 12, useless objects. Each entry records what the
agent does about the problem — fixes it, detects it, prevents it, or leaves it
out and says why — and points at the code that does it once that code exists.

This file is shared by all four owners, like `contracts/`: change an entry's
response or owner only after the team agrees. Run `python -m catalog` for the
coverage table.
"""

from __future__ import annotations

import importlib
import re
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

CATALOG_VERSION = "0.1-draft"
DEFAULT_PATH = Path(__file__).with_name("problems.toml")

CLASSES: dict[int, tuple[str, str]] = {
    1: ("rel", "Reliability and durability"),
    2: ("avail", "Availability"),
    3: ("perf", "Performance"),
    4: ("res", "Resource exhaustion"),
    5: ("cons", "Consistency"),
    6: ("dq", "Data quality"),
    7: ("human", "Human and application errors"),
    8: ("sec", "Security and compliance"),
    9: ("hidden", "Hidden failures"),
    10: ("agent", "LLM database agents"),
    11: ("healer", "Problems caused by the healer"),
    12: ("hyg", "Useless objects (ours)"),
}
"""Class number -> (id prefix, name). Classes 1–11 follow the taxonomy document."""

TAXONOMY_COUNTS = {1: 10, 2: 10, 3: 15, 4: 10, 5: 8, 6: 9, 7: 5, 8: 7, 9: 4, 10: 6, 11: 6}
"""Problems per class in the taxonomy document. The catalog must match exactly."""

Response = Literal["fix_auto", "fix_approval", "detect", "prevent", "out_of_scope"]
NonBlank = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
CodeRef = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][\w.]*:[A-Za-z_][\w.]*$")]
"""`package.module:Name.attribute` — the code that implements an entry."""

_FIXES = ("fix_auto", "fix_approval")
_NONE_UNDO = re.compile(r"^none\b(?P<why>.*)$", re.IGNORECASE | re.DOTALL)


class Problem(BaseModel):
    """One problem and the project's decision about it."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    id: Annotated[str, StringConstraints(pattern=r"^[a-z]+\.[a-z0-9_]+$")]
    taxonomy_class: int = Field(alias="class", ge=1, le=12)
    name: NonBlank
    response: Response
    reason: NonBlank | None = None
    """Why this response. Required when out of scope."""
    signals: tuple[NonBlank, ...] = ()
    """What reveals the problem; for `prevent`, the guards that stop it."""
    fix: NonBlank | None = None
    undo: NonBlank | None = None
    """The reverse operation, or "none — <why it destroys nothing>" (safety rule 6)."""
    owner: Literal["Uzair", "Raneem", "Warisha", "Yawar"] | None = None
    injectable: Literal["yes", "hard", "needs_replica", "no"] | None = None
    """Can the fault lab cause it on purpose in a throwaway Docker database?"""
    detector: CodeRef | None = None
    action: CodeRef | None = None
    injection: CodeRef | None = None

    @model_validator(mode="after")
    def _decision_is_complete(self) -> Problem:
        prefix = CLASSES[self.taxonomy_class][0]
        if not self.id.startswith(prefix + "."):
            raise ValueError(f"id {self.id!r} must start with {prefix!r} for class {self.taxonomy_class}")

        if self.response == "out_of_scope":
            if self.reason is None:
                raise ValueError("an out_of_scope entry must give its reason")
            set_fields = [
                name
                for name in ("signals", "fix", "undo", "owner", "injectable", "detector", "action", "injection")
                if getattr(self, name)
            ]
            if set_fields:
                raise ValueError(f"an out_of_scope entry has nothing to build, but sets {set_fields}")
            return self

        if not self.signals:
            raise ValueError(f"a {self.response} entry must name at least one signal")
        if self.owner is None:
            raise ValueError(f"a {self.response} entry needs an owner")

        if self.response in _FIXES:
            if self.fix is None or self.undo is None:
                raise ValueError("a fix must record both the fix and its undo (safety rule 6)")
            none_undo = _NONE_UNDO.match(self.undo)
            if none_undo and not re.search(r"[^\W_]", none_undo["why"]):
                raise ValueError("an undo of 'none' must say why the action destroys nothing")
        elif self.fix is not None or self.undo is not None or self.action is not None:
            raise ValueError(f"a {self.response} entry carries no fix, undo or action")

        if self.response != "prevent" and self.injectable is None:
            raise ValueError(f"a {self.response} entry must say whether the fault lab can cause it")
        return self


def load_catalog(path: Path = DEFAULT_PATH) -> tuple[Problem, ...]:
    """Read and validate the catalog. Errors name the entry that is wrong."""
    with open(path, "rb") as handle:
        data = tomllib.load(handle)
    unknown = set(data) - {"problem"}
    if unknown:
        raise ValueError(f"{path}: unknown top-level keys {sorted(unknown)}")

    problems = []
    for index, raw in enumerate(data.get("problem", [])):
        try:
            problems.append(Problem.model_validate(raw))
        except ValidationError as exc:
            raise ValueError(f"{path}: entry {raw.get('id', f'#{index}')}: {exc}") from exc

    duplicates = sorted(id_ for id_, n in Counter(p.id for p in problems).items() if n > 1)
    if duplicates:
        raise ValueError(f"{path}: duplicate ids {', '.join(duplicates)}")
    return tuple(problems)


def resolve(reference: str) -> object:
    """Import `package.module:Name.attribute`. Raises if the code does not exist."""
    module_name, _, qualname = reference.partition(":")
    obj: object = importlib.import_module(module_name)
    for part in qualname.split("."):
        obj = getattr(obj, part)
    return obj


@dataclass(frozen=True)
class ClassCoverage:
    taxonomy_class: int
    name: str
    counts: Counter
    """Entries per response."""
    detectors_built: int
    recipes_built: int

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def coverage(problems: Iterable[Problem]) -> list[ClassCoverage]:
    """Responses and built code counted per class, in class order."""
    by_class: dict[int, list[Problem]] = {}
    for problem in problems:
        by_class.setdefault(problem.taxonomy_class, []).append(problem)
    return [
        ClassCoverage(
            taxonomy_class=number,
            name=CLASSES[number][1],
            counts=Counter(p.response for p in members),
            detectors_built=sum(p.detector is not None for p in members),
            recipes_built=sum(p.injection is not None for p in members),
        )
        for number, members in sorted(by_class.items())
    ]


_COLUMNS = ("fix_auto", "fix_approval", "detect", "prevent", "out_of_scope")


def _row(label: str, total: int, counts: Counter, detectors: int, recipes: int) -> str:
    cells = [label, str(total), *(str(counts[c]) for c in _COLUMNS), str(detectors), str(recipes)]
    return "| " + " | ".join(cells) + " |"


def render_coverage(problems: Iterable[Problem]) -> str:
    """The coverage table as Markdown, ready for the thesis or the team doc."""
    rows = coverage(problems)
    taxonomy = [r for r in rows if r.taxonomy_class in TAXONOMY_COUNTS]
    ours = [r for r in rows if r.taxonomy_class not in TAXONOMY_COUNTS]

    lines = [
        f"Problem catalog coverage (v{CATALOG_VERSION})",
        "",
        "| Class | Problems | Fix (auto) | Fix (approval) | Detect | Prevent | Out of scope"
        " | Detector built | Fault recipe built |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in taxonomy:
        lines.append(_row(f"{r.taxonomy_class} {r.name}", r.total, r.counts, r.detectors_built, r.recipes_built))

    total = sum(r.total for r in taxonomy)
    counts = sum((r.counts for r in taxonomy), Counter())
    lines.append(
        _row("Total", total, counts, sum(r.detectors_built for r in taxonomy), sum(r.recipes_built for r in taxonomy))
    )
    for r in ours:
        lines.append(_row(f"{r.taxonomy_class} {r.name}", r.total, r.counts, r.detectors_built, r.recipes_built))

    covered = total - counts["out_of_scope"]
    fixed = counts["fix_auto"] + counts["fix_approval"]
    lines += [
        "",
        f"Covered in some way: {covered} of {total} ({_percent(covered, total)}).",
        f"Fixed (automatically or after approval): {fixed} of {total} ({_percent(fixed, total)}).",
    ]
    return "\n".join(lines)


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "n/a"
