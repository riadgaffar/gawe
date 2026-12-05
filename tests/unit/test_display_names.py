"""M36 D2: the one rule for display names, in its fixed order."""

import unicodedata

import pytest

from gawe.auth.names import (
    CONTROL_CHARACTER,
    EMPTY,
    MAX_NAME_CHARS,
    NOT_TEXT,
    TOO_LONG,
    check_name,
    display_name,
)


def test_a_good_name_is_kept() -> None:
    assert check_name("Ann Example").name == "Ann Example"
    assert check_name("Ann Example").problem is None


@pytest.mark.parametrize("raw", [None, 42, ["Ann"], {"name": "Ann"}, True])
def test_anything_but_text_is_refused(raw: object) -> None:
    assert check_name(raw).problem == NOT_TEXT
    assert display_name(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "Ann\tExample",  # tab (Cc): refused before whitespace is collapsed
        "Ann\nExample",  # newline (Cc)
        " Ann\r\n",  # even where trimming would have removed it
        "Ann‮elpmaxE",  # right-to-left override (Cf)
        "Ann​Example",  # zero-width space (Cf)
        "Ann﻿",  # zero-width no-break space (Cf)
        "Ann Example",  # line separator (Zl)
        "Ann Example",  # paragraph separator (Zp)
        "Ann\ud800",  # a lone surrogate (Cs)
        "Ann\x00",
    ],
)
def test_control_format_and_line_break_characters_are_refused(raw: str) -> None:
    assert check_name(raw) == check_name(raw)  # deterministic
    assert check_name(raw).problem == CONTROL_CHARACTER
    assert check_name(raw).name is None


def test_names_are_normalised_to_nfc() -> None:
    decomposed = "Renée"  # e + combining acute
    assert unicodedata.is_normalized("NFC", decomposed) is False
    assert display_name(decomposed) == "Renée"


def test_space_separators_are_trimmed_and_collapsed() -> None:
    assert display_name("  Ann   Example  ") == "Ann Example"
    assert display_name("Ann  Example") == "Ann Example"  # no-break spaces (Zs)
    assert display_name("　Ann Example") == "Ann Example"  # ideographic, em space


@pytest.mark.parametrize("raw", ["", "   ", "  "])
def test_nothing_left_after_trimming_is_refused(raw: str) -> None:
    assert check_name(raw).problem == EMPTY


def test_the_length_limit_counts_after_normalising() -> None:
    assert display_name("a" * MAX_NAME_CHARS) == "a" * MAX_NAME_CHARS
    assert check_name("a" * (MAX_NAME_CHARS + 1)).problem == TOO_LONG
    # 100 composed characters written as 200 code points are still 100 characters.
    assert display_name("é" * MAX_NAME_CHARS) == "é" * MAX_NAME_CHARS
    # Spaces collapsed first: 100 characters with extra padding are accepted.
    assert display_name("  " + "a" * MAX_NAME_CHARS + "  ") == "a" * MAX_NAME_CHARS


def test_markup_is_kept_as_text_for_the_ui_to_escape() -> None:
    assert display_name("<b>Ann</b>") == "<b>Ann</b>"
