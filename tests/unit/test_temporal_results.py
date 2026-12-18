"""M38's results section is frozen as measured (M39 plan S1, design D8).

M38's block in `docs/results.md` was generated from the catalogue and the pins (M38 plan S6).
M39 changes pins, so the block is no longer regenerated: it is checked against the sha256
frozen in `m38_frozen.py`, and that module keeps each row's observation for the M38/M39
comparison.
"""

import hashlib

import pytest
from tests.fixtures.temporal import m38_frozen, results
from tests.fixtures.temporal.catalogue import ROWS
from tests.fixtures.temporal.pins import OBSERVED


def test_the_m38_section_is_unchanged_since_it_was_frozen() -> None:
    block = results.current(results.RESULTS.read_text())
    assert hashlib.sha256(block.encode()).hexdigest() == m38_frozen.BLOCK_SHA256, (
        "docs/results.md's M38 section changed: it is frozen as M38 measured it"
    )


def test_the_frozen_rows_cover_the_m38_catalogue_once_each() -> None:
    assert [r.id for r in m38_frozen.ROWS] == [r.id for r in ROWS]


def test_the_m38_section_can_no_longer_be_rewritten() -> None:
    with pytest.raises(RuntimeError, match="frozen"):
        results.write()


def test_every_pinned_scenario_is_found_in_its_test_file() -> None:
    source = (results.ROOT / results.TESTS).read_text()
    for row in ROWS:
        if not row.is_reference:
            name, line = results.test_location(row.id, source)
            assert source.splitlines()[line - 1].startswith(f"def {name}("), row.id


def test_every_pin_is_for_a_catalogue_row_that_is_not_a_reference() -> None:
    assert set(OBSERVED) == {r.id for r in ROWS if not r.is_reference}
