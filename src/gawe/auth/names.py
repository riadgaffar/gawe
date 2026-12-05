"""The one rule for a user's display name (M36 design D2).

A name comes in from a provider's ID token, an operator command or the token file, and goes out
through the API. Every one of those passes it through `check_name`, in this order:
1. refuse anything that isn't a string;
2. refuse the raw value if it holds a control or format character (Unicode Cc or Cf: tab,
   newline, bidi overrides, zero-width characters), a line or paragraph separator (Zl, Zp), or a
   lone surrogate (Cs). This comes before any whitespace handling, so collapsing spaces can't
   hide a tab or a line break;
3. normalise to NFC;
4. trim, and collapse runs of space separators (Zs) to one ASCII space;
5. refuse an empty result, or one longer than `MAX_NAME_CHARS`.

Names are for display only. Nothing that decides anything (permissions, policy, the models, the
audit trail) reads them; those keep the user id.
"""

import unicodedata
from dataclasses import dataclass

MAX_NAME_CHARS = 100
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

# Reason codes, safe to log: they never carry the name itself.
NOT_TEXT = "not_text"
CONTROL_CHARACTER = "control_character"
EMPTY = "empty"
TOO_LONG = "too_long"


@dataclass(frozen=True)
class NameCheck:
    name: str | None
    problem: str | None


def check_name(raw: object) -> NameCheck:
    """Returns the cleaned name, or None and the reason it was refused."""
    if not isinstance(raw, str):
        return NameCheck(None, NOT_TEXT)
    if any(unicodedata.category(ch) in _REFUSED_CATEGORIES for ch in raw):
        return NameCheck(None, CONTROL_CHARACTER)
    name = unicodedata.normalize("NFC", raw)
    name = " ".join(_split_on_spaces(name))
    if not name:
        return NameCheck(None, EMPTY)
    if len(name) > MAX_NAME_CHARS:
        return NameCheck(None, TOO_LONG)
    return NameCheck(name, None)


def display_name(raw: object) -> str | None:
    """The cleaned name, or None if the rule refuses it."""
    return check_name(raw).name


def _split_on_spaces(text: str) -> list[str]:
    words: list[str] = []
    current: list[str] = []
    for ch in text:
        if unicodedata.category(ch) == "Zs":
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        words.append("".join(current))
    return words
