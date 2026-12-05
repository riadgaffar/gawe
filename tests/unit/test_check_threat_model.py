"""M35: the threat-model check catches a row with no property and a property naming no row."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).parents[2]


def checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_threat_model", ROOT / "scripts" / "check_threat_model.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("check_threat_model", module)
    spec.loader.exec_module(module)
    return module


DOC = """# Threat model

## Three properties

| Property | Rows |
|---|---|
| A | T1, T2 |
| I | T2 |
| C | ROWS_C |

## Threats and controls

| # | Threat | Control | Proof | Not covered |
|---|---|---|---|---|
| T1 | a | b | c | d |
| T2 | a | b | c | d |
| T3 | a | b | c | d |
"""


def test_the_real_threat_model_has_no_problems() -> None:
    module = checker()
    text = module.DOC.read_text(encoding="utf-8")
    assert module.property_problems(text) == []
    count, problems = module.reference_problems(text)
    assert count > 400 and problems == []


def test_a_row_without_a_property_and_a_missing_row_are_problems() -> None:
    module = checker()
    assert module.property_problems(DOC.replace("ROWS_C", "T3")) == []
    assert module.property_problems(DOC.replace("ROWS_C", "T9")) == [
        "property table names a missing row: T9",
        "row without a property: T3",
    ]


def test_a_missing_properties_section_is_a_problem() -> None:
    module = checker()
    text = DOC.replace("## Three properties", "## Something else")
    assert module.property_problems(text) == ["no 'Three properties' section"]
