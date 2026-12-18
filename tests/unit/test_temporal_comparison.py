"""M39 plan S8 (design D8): the M38/M39 comparison in `docs/results.md` is generated and in
sync, and it is M39's acceptance evidence: every row does what the record decided."""

from tests.fixtures.temporal import comparison, m38_frozen
from tests.fixtures.temporal.catalogue import ROWS
from tests.fixtures.temporal.pins import OBSERVED


def test_the_comparison_in_results_is_what_the_pins_and_the_frozen_rows_give() -> None:
    assert comparison.current(comparison.RESULTS.read_text()) == comparison.render(), (
        "docs/results.md's M38/M39 comparison is stale: "
        "run `python -m tests.fixtures.temporal.comparison --write`"
    )


def test_every_catalogue_row_has_a_decision() -> None:
    assert set(comparison.DECISIONS) == {r.id for r in ROWS}


def test_every_row_does_what_the_record_decided() -> None:
    disagree = [r.id for r in m38_frozen.ROWS if not comparison.agrees(r, OBSERVED.get(r.id))]
    assert disagree == []


def test_the_fifteen_rows_the_record_marks_wrong_changed_and_no_others() -> None:
    changed = {
        r.id for r in m38_frozen.ROWS if r.id in OBSERVED and OBSERVED[r.id].outcome != r.observed
    }
    wrong = {i for i, d in comparison.DECISIONS.items() if d.expect != "unchanged"}
    assert changed == wrong and len(wrong) == 15


def test_a_row_that_kept_its_m38_behaviour_would_disagree() -> None:
    frozen = next(r for r in m38_frozen.ROWS if r.id == "TA-A3")
    m38_like = OBSERVED["TA-A5"]  # dispatches, no refusal: what TA-A3 did under M38
    assert not comparison.agrees(frozen, m38_like)
