"""Fault lab: cause catalog problems on purpose in a throwaway database.

Each recipe is keyed by its catalog id, and every inject and clear is appended
to a ground-truth log with a UTC timestamp. Detection and healing are scored
against that log (CLAUDE.md §8, fault injection).

Only a database whose name starts with `scm_ovs_demo_` is ever touched: the
healing engine's guard, checked before any I/O and again on the live
connection. Unlike the healing demos, the lab ignores SCM_HEALING_ALLOW_DEMO,
so no environment variable can point it at real data.

Usage, with SCM_LAB_DSN pointing at the lab database:

    python -m modules.watch.faultlab setup            # (re)create it, empty
    python -m modules.watch.faultlab list             # what the lab can cause
    python -m modules.watch.faultlab inject perf.bloat
    python -m modules.watch.faultlab clear perf.bloat
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from catalog import load_catalog
from scm_agent.healing.config import HealingConfig
from scm_agent.healing.demo import DEMO_PREFIX, DemoGuardError, DemoRunner, ensure_disposable_target

LAB_DATABASE = f"{DEMO_PREFIX}lab"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOG = REPO_ROOT / "results" / "faultlab" / "ground_truth.jsonl"
_NO_OVERRIDE: dict[str, str] = {}
"""The environment the healing guard sees: empty, so SCM_HEALING_ALLOW_DEMO never applies."""

Event = Literal["injected", "cleared"]


@dataclass(frozen=True)
class Recipe:
    """How to cause one catalog problem, and how to take it away again."""

    inject: Callable[[DemoRunner], dict]
    clear: Callable[[DemoRunner], dict]


RECIPES: dict[str, Recipe] = {
    # 20,000 rows leave ~5,000 live and ~35,000 dead with autovacuum off, which
    # crosses every gate of the healing engine's dead-tuple detector.
    "perf.bloat": Recipe(
        inject=lambda runner: runner.setup_bloat(rows=20_000),
        clear=lambda runner: runner.cleanup_bloat(),
    ),
}


@dataclass(frozen=True)
class FaultEvent:
    """One line of the ground-truth log."""

    problem_id: str
    event: Event
    at: datetime
    details: dict = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {"problem_id": self.problem_id, "event": self.event, "at": self.at.isoformat(), "details": self.details},
            sort_keys=True,
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class FaultLab:
    """Inject and clear catalog problems, logging each one."""

    def __init__(
        self, dsn: str, *, log_path: Path = DEFAULT_LOG, clock: Callable[[], datetime] = _utc_now
    ) -> None:
        self._dsn = dsn
        self._log_path = Path(log_path)
        self._clock = clock

    def inject(self, problem_id: str) -> FaultEvent:
        recipe = _recipe_for(problem_id)
        details = recipe.inject(self._runner())
        return self._record(problem_id, "injected", details)

    def clear(self, problem_id: str) -> FaultEvent:
        recipe = _recipe_for(problem_id)
        details = recipe.clear(self._runner())
        return self._record(problem_id, "cleared", details)

    def _runner(self) -> DemoRunner:
        try:
            ensure_disposable_target(self._dsn, _NO_OVERRIDE)  # before any I/O
        except DemoGuardError as exc:
            # The healing guard's own message suggests SCM_HEALING_ALLOW_DEMO,
            # which the lab deliberately ignores; say what does work instead.
            raise DemoGuardError(
                f"refused: the fault lab only touches databases named {DEMO_PREFIX}*; "
                f"point SCM_LAB_DSN at {LAB_DATABASE}"
            ) from exc
        return DemoRunner(HealingConfig(database_dsn=self._dsn), environ=_NO_OVERRIDE)

    def _record(self, problem_id: str, event: Event, details: dict) -> FaultEvent:
        entry = FaultEvent(problem_id=problem_id, event=event, at=self._clock(), details=dict(details))
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._log_path, "a", encoding="utf-8") as log:
            log.write(entry.to_json() + "\n")
        return entry


def _recipe_for(problem_id: str) -> Recipe:
    problem = {p.id: p for p in load_catalog()}.get(problem_id)
    if problem is None:
        raise ValueError(f"{problem_id!r} is not in the catalog")
    if problem.injectable in (None, "no"):
        raise ValueError(f"{problem_id} cannot be caused on purpose (catalog response: {problem.response})")
    recipe = RECIPES.get(problem_id)
    if recipe is None:
        raise ValueError(f"no recipe yet for {problem_id}")
    return recipe


def setup_lab_database(dsn: str) -> None:
    """Drop and re-create the empty lab database. Refuses any other database name."""
    from psycopg import conninfo, connect, sql

    name = conninfo.conninfo_to_dict(dsn).get("dbname")
    if name != LAB_DATABASE:
        raise ValueError(f"refusing to set up {name!r}: the lab database is {LAB_DATABASE!r}")
    maintenance = conninfo.make_conninfo(dsn, dbname="postgres")
    with connect(maintenance, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(LAB_DATABASE)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(LAB_DATABASE)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m modules.watch.faultlab",
        description="Cause catalog problems on purpose in the throwaway lab database.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="problems the lab can cause")
    commands.add_parser("setup", help=f"drop and re-create the empty {LAB_DATABASE} database")
    for name in ("inject", "clear"):
        commands.add_parser(name, help=f"{name} one catalog problem").add_argument("problem_id")
    args = parser.parse_args(argv)

    if args.command == "list":
        for problem_id in sorted(RECIPES):
            print(problem_id)
        return 0

    dsn = os.environ.get("SCM_LAB_DSN")
    if not dsn:
        print(
            f"error: set SCM_LAB_DSN to the lab database, "
            f"e.g. postgresql://USER:PASSWORD@localhost:5434/{LAB_DATABASE}",
            file=sys.stderr,
        )
        return 1
    try:
        if args.command == "setup":
            setup_lab_database(dsn)
            print(f"lab database {LAB_DATABASE} is ready (empty)")
        else:
            lab = FaultLab(dsn)
            event = lab.inject(args.problem_id) if args.command == "inject" else lab.clear(args.problem_id)
            print(event.to_json())
    except (ValueError, DemoGuardError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
