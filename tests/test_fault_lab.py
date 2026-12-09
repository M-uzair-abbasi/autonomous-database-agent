"""Fault lab: cause catalog problems on purpose, and record exactly when.

Detection and healing are scored against the lab's ground-truth log (CLAUDE.md
§8, fault injection), so these tests pin three things: the lab only ever
touches a throwaway database, it only causes problems the catalog says can be
caused, and every inject and clear is logged with a UTC timestamp.
"""

import json
import os
import time
from datetime import datetime

import pytest

from catalog import load_catalog
from modules.watch import faultlab
from modules.watch.faultlab import LAB_DATABASE, FaultLab, main, setup_lab_database
from scm_agent.healing.config import RulePolicy
from scm_agent.healing.demo import BLOAT_TABLE, DemoGuardError

NON_DISPOSABLE = "postgresql://scm:secret@localhost:5434/scm_demo"
LAB_LOOKALIKE = f"postgresql://scm:secret@localhost:5434/{LAB_DATABASE}"


def read_log(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TestRefusals:
    def test_problem_not_in_the_catalog_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="not in the catalog"):
            FaultLab(LAB_LOOKALIKE, log_path=tmp_path / "log.jsonl").inject("perf.no_such_problem")

    def test_problem_the_catalog_says_cannot_be_caused_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="cannot be caused"):
            FaultLab(LAB_LOOKALIKE, log_path=tmp_path / "log.jsonl").inject("rel.site_disaster")

    def test_problem_without_a_recipe_yet_says_so(self, tmp_path):
        with pytest.raises(ValueError, match="no recipe yet"):
            FaultLab(LAB_LOOKALIKE, log_path=tmp_path / "log.jsonl").inject("perf.deadlocks")

    def test_a_database_not_named_as_disposable_is_refused_before_any_io(self, tmp_path):
        log = tmp_path / "log.jsonl"
        with pytest.raises(DemoGuardError):
            FaultLab(NON_DISPOSABLE, log_path=log).inject("perf.bloat")
        assert not log.exists()

    def test_the_override_variable_does_not_unlock_other_databases(self, tmp_path, monkeypatch):
        # The healing demos honour SCM_HEALING_ALLOW_DEMO=1; the lab never does.
        monkeypatch.setenv("SCM_HEALING_ALLOW_DEMO", "1")
        with pytest.raises(DemoGuardError):
            FaultLab(NON_DISPOSABLE, log_path=tmp_path / "log.jsonl").inject("perf.bloat")

    def test_refusal_names_the_lab_database_not_an_override_it_ignores(self, tmp_path):
        with pytest.raises(DemoGuardError) as caught:
            FaultLab(NON_DISPOSABLE, log_path=tmp_path / "log.jsonl").inject("perf.bloat")
        assert "SCM_HEALING_ALLOW_DEMO" not in str(caught.value)
        assert LAB_DATABASE in str(caught.value)

    def test_setup_refuses_any_database_but_the_lab(self):
        with pytest.raises(ValueError):
            setup_lab_database(NON_DISPOSABLE)


class TestRecipes:
    def test_every_recipe_is_a_catalog_problem_that_can_be_caused(self):
        problems = {p.id: p for p in load_catalog()}
        for problem_id in faultlab.RECIPES:
            assert problems[problem_id].injectable in ("yes", "hard", "needs_replica"), problem_id


class TestCommand:
    def test_list_shows_the_problems_the_lab_can_cause(self, capsys):
        assert main(["list"]) == 0
        assert "perf.bloat" in capsys.readouterr().out

    def test_inject_without_a_lab_dsn_explains_what_to_set(self, capsys, monkeypatch):
        monkeypatch.delenv("SCM_LAB_DSN", raising=False)
        assert main(["inject", "perf.bloat"]) == 1
        assert "SCM_LAB_DSN" in capsys.readouterr().err


LIVE_DSN = os.getenv("SCM_TEST_PG_DSN")
live = pytest.mark.skipif(not LIVE_DSN, reason="set SCM_TEST_PG_DSN to the disposable compose database")


@pytest.fixture(scope="module")
def lab_dsn():
    from psycopg import conninfo

    dsn = conninfo.make_conninfo(LIVE_DSN, dbname=LAB_DATABASE)
    setup_lab_database(dsn)
    return dsn


def table_rows(dsn, table):
    """(live, dead) for `table`, waiting for the statistics to catch up."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        deadline = time.monotonic() + 10
        while True:
            conn.execute("SELECT pg_stat_clear_snapshot()")
            row = conn.execute(
                "SELECT n_live_tup, n_dead_tup FROM pg_stat_user_tables WHERE relname = %s", (table,)
            ).fetchone()
            if (row and row[1] > 0) or time.monotonic() > deadline:
                return row
            time.sleep(0.2)


@live
class TestBloat:
    def test_injected_bloat_crosses_the_detectors_default_gates(self, lab_dsn, tmp_path):
        FaultLab(lab_dsn, log_path=tmp_path / "log.jsonl").inject("perf.bloat")
        live_rows, dead_rows = table_rows(lab_dsn, BLOAT_TABLE)
        policy = RulePolicy()
        total = live_rows + dead_rows
        assert total > policy.minimum_table_rows
        assert dead_rows > policy.minimum_dead_tuples
        assert dead_rows / total > policy.dead_tuple_ratio

    def test_inject_and_clear_are_logged_in_order_with_utc_times(self, lab_dsn, tmp_path):
        log = tmp_path / "log.jsonl"
        lab = FaultLab(lab_dsn, log_path=log)
        lab.inject("perf.bloat")
        lab.clear("perf.bloat")

        events = read_log(log)
        assert [(e["problem_id"], e["event"]) for e in events] == [
            ("perf.bloat", "injected"),
            ("perf.bloat", "cleared"),
        ]
        times = [datetime.fromisoformat(e["at"]) for e in events]
        assert all(t.utcoffset() is not None and t.utcoffset().total_seconds() == 0 for t in times)
        assert times[0] <= times[1]

    def test_clearing_removes_the_fault(self, lab_dsn, tmp_path):
        import psycopg

        lab = FaultLab(lab_dsn, log_path=tmp_path / "log.jsonl")
        lab.inject("perf.bloat")
        lab.clear("perf.bloat")
        with psycopg.connect(lab_dsn) as conn:
            assert conn.execute("SELECT to_regclass(%s)", (BLOAT_TABLE,)).fetchone()[0] is None
