"""The problem catalog is the checklist every detector and fix is built against.

It is only worth trusting if it is complete and honest: every taxonomy problem
present, every "out of scope" decision explained, every fix carrying its undo
(CLAUDE.md safety rule 6), and every "built" claim pointing at code that exists.
Each test pins one of those.
"""

from collections import Counter

import pytest
from pydantic import ValidationError

import catalog
from catalog import TAXONOMY_COUNTS, Problem, coverage, load_catalog, render_coverage


def entry(**overrides) -> dict:
    fields = {
        "id": "perf.example",
        "class": 3,
        "name": "Example problem",
        "response": "detect",
        "signals": ["pg_stat_user_tables.n_dead_tup"],
        "owner": "Warisha",
        "injectable": "yes",
    }
    fields.update(overrides)
    return fields


def out_of_scope(**overrides) -> dict:
    fields = entry(
        response="out_of_scope",
        reason="needs several servers",
        signals=[],
        owner=None,
        injectable=None,
    )
    fields.update(overrides)
    return fields


def fix(**overrides) -> dict:
    fields = entry(response="fix_auto", fix="ANALYZE <table>", undo="none: only refreshes statistics")
    fields.update(overrides)
    return fields


class TestProjectCatalog:
    def test_every_taxonomy_problem_has_an_entry(self):
        per_class = Counter(p.taxonomy_class for p in load_catalog())
        assert sum(TAXONOMY_COUNTS.values()) == 90
        for taxonomy_class, expected in TAXONOMY_COUNTS.items():
            assert per_class[taxonomy_class] == expected, f"class {taxonomy_class}"

    def test_useless_objects_are_catalogued_beside_the_taxonomy(self):
        hygiene = [p for p in load_catalog() if p.taxonomy_class == 12]
        assert len(hygiene) == 8

    def test_every_built_claim_points_at_code_that_exists(self):
        for problem in load_catalog():
            for path in (problem.detector, problem.action, problem.injection):
                if path is not None:
                    catalog.resolve(path)  # raises if the code is missing

    def test_existing_healing_engine_is_recorded_as_built(self):
        problems = {p.id: p for p in load_catalog()}
        bloat = problems["perf.bloat"]
        assert bloat.detector == "scm_agent.healing.rules:detect_table_pressure"
        assert bloat.injection == "scm_agent.healing.demo:DemoRunner.setup_bloat"


class TestEntryRules:
    def test_out_of_scope_must_say_why(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(out_of_scope(reason=None))

    def test_out_of_scope_has_nothing_to_build(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(out_of_scope(detector="scm_agent.healing.rules:detect_long_queries"))

    def test_detection_must_name_a_signal(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(entry(signals=[]))

    def test_detection_needs_an_owner(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(entry(owner=None))

    def test_fix_must_record_its_undo(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(fix(undo=None))

    @pytest.mark.parametrize("undo", ["none", "None.", "none:  "])
    def test_an_undo_of_none_must_give_the_reason(self, undo):
        # Safety rule 6: an action with no reverse stores an explicit
        # "none — non-destructive" with the reason, never a bare "none".
        with pytest.raises(ValidationError):
            Problem.model_validate(fix(undo=undo))

    def test_undo_of_none_with_a_reason_is_accepted(self):
        problem = Problem.model_validate(fix(undo="none — non-destructive: refreshes planner statistics"))
        assert problem.response == "fix_auto"

    def test_detect_only_entries_carry_no_fix(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(entry(fix="VACUUM <table>"))

    def test_id_prefix_must_match_the_class(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(entry(id="sec.example"))  # class 3 is perf

    def test_unknown_fields_are_rejected(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(entry(severity="high"))

    def test_code_references_use_module_colon_name(self):
        with pytest.raises(ValidationError):
            Problem.model_validate(entry(detector="scm_agent.healing.rules.detect_long_queries"))


class TestLoading:
    def test_duplicate_ids_are_rejected(self, tmp_path):
        path = tmp_path / "problems.toml"
        block = '[[problem]]\nid = "perf.a"\nclass = 3\nname = "A"\nresponse = "detect"\n' \
                'signals = ["x"]\nowner = "Warisha"\ninjectable = "yes"\n\n'
        path.write_text(block * 2, encoding="utf-8")
        with pytest.raises(ValueError, match="perf.a"):
            load_catalog(path)

    def test_a_reference_to_missing_code_cannot_resolve(self):
        with pytest.raises((ImportError, AttributeError)):
            catalog.resolve("scm_agent.healing.rules:no_such_detector")


class TestCoverage:
    def test_responses_are_counted_per_class(self):
        problems = [
            Problem.model_validate(entry(id="perf.a")),
            Problem.model_validate(out_of_scope(id="perf.b")),
            Problem.model_validate(fix(id="perf.c", detector="scm_agent.healing.rules:detect_table_pressure")),
        ]
        rows = {row.taxonomy_class: row for row in coverage(problems)}
        assert rows[3].counts == Counter({"detect": 1, "out_of_scope": 1, "fix_auto": 1})
        assert rows[3].detectors_built == 1

    def test_report_gives_coverage_of_the_whole_taxonomy(self):
        report = render_coverage(load_catalog())
        assert "of 90" in report
        assert "| Total |" in report

    def test_command_prints_the_report(self, capsys):
        from catalog.__main__ import main

        assert main() == 0
        assert "of 90" in capsys.readouterr().out
