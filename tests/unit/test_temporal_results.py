"""M38 S6: the results section is generated from the catalogue and the pins, never by hand
(plan S6). Rewrite it with `python -m tests.fixtures.temporal.results --write`."""

from tests.fixtures.temporal import results
from tests.fixtures.temporal.catalogue import ROWS
from tests.fixtures.temporal.pins import OBSERVED


def test_the_results_section_matches_the_catalogue_and_the_pins() -> None:
    assert results.current(results.RESULTS.read_text()) == results.render(), (
        "docs/results.md's M38 section is stale: run "
        "`python -m tests.fixtures.temporal.results --write`"
    )


def test_every_pinned_scenario_is_found_in_its_test_file() -> None:
    source = (results.ROOT / results.TESTS).read_text()
    for row in ROWS:
        if not row.is_reference:
            name, line = results.test_location(row.id, source)
            assert source.splitlines()[line - 1].startswith(f"def {name}("), row.id


def test_every_pin_is_for_a_catalogue_row_that_is_not_a_reference() -> None:
    assert set(OBSERVED) == {r.id for r in ROWS if not r.is_reference}
