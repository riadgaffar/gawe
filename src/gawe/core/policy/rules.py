"""Policy rules: loading, validation and matching.

Rules are declarative YAML. Matching is pure and deterministic; nothing here calls an LLM.

Semantics worth knowing before writing a rule:

* A rule matches when *all* of its `when` predicates hold.
* Missing or ill-typed values make positive operators (eq, in, gt, ...) false and negative
  operators (ne, not_in, domain_not_in) true. Allow rules reject such negative checks
  and existence checks that can match absence; the engine also rejects schema-invalid args.
* An operand written as "$a.b" is resolved from the evaluation context's variables (for example
  "$tenant.internal_domains"). An unresolvable variable is an evaluation error, which the engine
  turns into a deny.
"""

import fnmatch
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import idna
import yaml
from pydantic import Field, ValidationError, model_validator

from gawe.core.models import (
    DecisionCheck,
    FrozenModel,
    PolicyOutcome,
    RiskTier,
    SideEffectClass,
    ToolManifest,
)

RULE_ID_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
# Rule ids the engine emits itself; YAML rules may not claim them.
RESERVED_ID_PREFIXES: Final = ("rbac.", "engine.")
RESERVED_IDS: Final = frozenset({"default-deny"})

MISSING: Final = object()


class RuleConfigError(ValueError):
    """The policy file is malformed. Raised at load time, never during evaluation."""


class PolicyEvaluationError(Exception):
    """A rule could not be evaluated (for example an unresolvable variable). Engine denies."""


@dataclass(frozen=True)
class EvaluationContext:
    run_id: str
    step_id: str
    manifest: ToolManifest
    resolved_args: Mapping[str, Any]
    acting_user_id: str
    user_roles: frozenset[str]
    variables: Mapping[str, Any] = field(default_factory=dict)
    # M39 D4: the role of an approval voided because its approver lost authority. A fresh
    # decision that would allow is sealed as needs_approval from it (`engine.reapproval_floor`).
    reapproval_role: str | None = None


# --- operators ---------------------------------------------------------------------------------

_LOCAL_RE = re.compile(r"[^@\s,;<>()\[\]\"'\\:]+")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _domain_name(value: str) -> str | None:
    """Strict IDNA2008 identity; never trim or apply compatibility mappings."""
    if not value or any(not label for label in value.split(".")):
        return None
    try:
        return idna.encode(value.translate(_ASCII_LOWER), strict=True, uts46=False).decode("ascii")
    except idna.IDNAError:
        return None


def email_domain(value: Any) -> str | None:
    """Canonical domain of one plain mailbox, else None.

    Lists, display names, controls and whitespace are unreadable, never trimmed. Only ASCII
    domain case is folded; strict IDNA2008 preserves international identities without mapping
    look-alikes onto an internal domain. This is a policy parser, not a delivery guarantee.
    """
    if not isinstance(value, str) or value.count("@") != 1:
        return None
    if any(c.isspace() or unicodedata.category(c).startswith("C") for c in value):
        return None
    local, domain = value.split("@")
    if _LOCAL_RE.fullmatch(local) is None:
        return None
    return _domain_name(domain)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same(value: Any, operand: Any) -> bool:
    # bool is an int subclass; keep True distinct from 1.
    return isinstance(value, bool) == isinstance(operand, bool) and bool(value == operand)


def _op_eq(value: Any, operand: Any) -> bool:
    return value is not MISSING and _same(value, operand)


def _op_ne(value: Any, operand: Any) -> bool:
    return value is MISSING or not _same(value, operand)


def _op_in(value: Any, operand: Any) -> bool:
    return value is not MISSING and any(_same(value, item) for item in operand)


def _op_not_in(value: Any, operand: Any) -> bool:
    return not _op_in(value, operand)


def _compare(check: Callable[[float, float], bool]) -> Callable[[Any, Any], bool]:
    def op(value: Any, operand: Any) -> bool:
        return _is_number(value) and bool(check(value, operand))

    return op


def _op_exists(value: Any, operand: Any) -> bool:
    return bool((value is not MISSING) == operand)


def _op_domain_in(value: Any, operand: Any) -> bool:
    domain = email_domain(value)
    return domain is not None and domain in {_domain_name(item) for item in operand}


def _op_domain_not_in(value: Any, operand: Any) -> bool:
    return not _op_domain_in(value, operand)


def _list_domains(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or not value or len(value) > 100:
        raise PolicyEvaluationError("invalid recipient list")
    domains = [email_domain(item) for item in value]
    if any(domain is None for domain in domains):
        raise PolicyEvaluationError("invalid recipient mailbox")
    return [domain for domain in domains if domain is not None]


def _op_any_domain_in(value: Any, operand: Any) -> bool:
    domains = _list_domains(value)
    return any(domain in {_domain_name(item) for item in operand} for domain in domains)


def _op_any_domain_not_in(value: Any, operand: Any) -> bool:
    domains = _list_domains(value)
    return any(domain not in {_domain_name(item) for item in operand} for domain in domains)


_OPS: Final[dict[str, Callable[[Any, Any], bool]]] = {
    "eq": _op_eq,
    "ne": _op_ne,
    "in": _op_in,
    "not_in": _op_not_in,
    "gt": _compare(lambda v, o: v > o),
    "gte": _compare(lambda v, o: v >= o),
    "lt": _compare(lambda v, o: v < o),
    "lte": _compare(lambda v, o: v <= o),
    "exists": _op_exists,
    "domain_in": _op_domain_in,
    "domain_not_in": _op_domain_not_in,
    "any_domain_in": _op_any_domain_in,
    "any_domain_not_in": _op_any_domain_not_in,
}


# New operators must be explicitly reviewed before they may authorize an action.
_ALLOW_SAFE_OPS: Final = frozenset({"eq", "in", "gt", "gte", "lt", "lte", "domain_in", "exists"})


def apply_operator(op: str, value: Any, operand: Any) -> bool:
    """Apply one rule operator to a value, exactly as policy does (for tools that match like it)."""
    problem = check_operand(op, operand)
    if problem is not None:
        raise ValueError(problem)
    return _OPS[op](value, operand)


def check_operand(op: str, operand: Any) -> str | None:
    """Return a problem description if `operand` is unusable for `op`, else None."""
    if op not in _OPS:
        return f"unknown operator '{op}'"
    if op in {"gt", "gte", "lt", "lte"} and not _is_number(operand):
        return f"'{op}' needs a number"
    if op == "exists" and not isinstance(operand, bool):
        return "'exists' needs true or false"
    if op in {"in", "not_in"} and not isinstance(operand, (list, tuple)):
        return f"'{op}' needs a list"
    if op in {"domain_in", "domain_not_in", "any_domain_in", "any_domain_not_in"} and (
        not isinstance(operand, (list, tuple)) or not all(isinstance(i, str) for i in operand)
    ):
        return f"'{op}' needs a list of domain strings"
    if op in {"domain_in", "domain_not_in", "any_domain_in", "any_domain_not_in"} and any(
        _domain_name(i) is None for i in operand
    ):
        return f"'{op}' needs valid domain names"
    if op in {"eq", "ne"} and isinstance(operand, (dict, list, tuple)):
        return f"'{op}' needs a scalar"
    return None


def _is_variable(operand: Any) -> bool:
    return isinstance(operand, str) and operand.startswith("$")


# --- rule model --------------------------------------------------------------------------------


class When(FrozenModel):
    tool: str | None = None  # exact name or glob, e.g. "contracts.*"
    side_effect_class: SideEffectClass | None = None
    risk_tier: RiskTier | None = None
    # dotted arg path -> {operator: operand}
    args: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> "When":
        if (
            self.tool is None
            and self.side_effect_class is None
            and self.risk_tier is None
            and not self.args
        ):
            raise ValueError("'when' must have at least one predicate (use tool: '*' to match all)")
        for path, conditions in self.args.items():
            if not conditions:
                raise ValueError(f"args.{path} has no operators")
            for op, operand in conditions.items():
                if _is_variable(operand):
                    if op not in _OPS:
                        raise ValueError(f"unknown operator '{op}'")
                    continue
                problem = check_operand(op, operand)
                if problem:
                    raise ValueError(f"args.{path}: {problem}")
        return self


class Rule(FrozenModel):
    id: str = Field(pattern=RULE_ID_PATTERN)
    effect: PolicyOutcome
    when: When
    approver_role: str | None = None
    reason: str = ""

    @model_validator(mode="after")
    def _check(self) -> "Rule":
        if self.id in RESERVED_IDS or self.id.startswith(RESERVED_ID_PREFIXES):
            raise ValueError(f"rule id '{self.id}' is reserved for the engine")
        if self.effect == "needs_approval" and not self.approver_role:
            raise ValueError("needs_approval rules must set approver_role")
        if self.effect != "needs_approval" and self.approver_role is not None:
            raise ValueError("approver_role is only valid on needs_approval rules")
        if self.effect == "allow":
            for path, conditions in self.when.args.items():
                for op, operand in conditions.items():
                    if op not in _ALLOW_SAFE_OPS or (op == "exists" and operand is not True):
                        raise ValueError(
                            f"rule '{self.id}' arg '{path}': '{op}' is unsafe in an allow rule; "
                            "allow checks must not match unreadable or missing values"
                        )
        return self


# --- loading -----------------------------------------------------------------------------------


def parse_rules(text: str) -> tuple[Rule, ...]:
    """Validate rule grammar only; use load_rules to also check application tool references."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RuleConfigError(f"policy is not valid YAML: {exc}") from exc
    if not isinstance(document, dict) or set(document) != {"rules"}:
        raise RuleConfigError("policy must be a mapping with exactly one key: 'rules'")
    raw_rules = document["rules"]
    if not isinstance(raw_rules, list):
        raise RuleConfigError("'rules' must be a list")

    rules: list[Rule] = []
    for index, raw in enumerate(raw_rules):
        try:
            rules.append(Rule.model_validate(raw))
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or '<rule>'}: {err['msg']}"
                for err in exc.errors()
            )
            raise RuleConfigError(f"rule #{index + 1}: {details}") from exc

    seen: set[str] = set()
    for rule in rules:
        if rule.id in seen:
            raise RuleConfigError(f"duplicate rule id '{rule.id}'")
        seen.add(rule.id)
    return tuple(rules)


# These can change object structure; interpreting them requires a schema resolver.
_INDIRECT_STRUCTURE: Final = frozenset(
    {
        "$ref",
        "$dynamicRef",
        "$recursiveRef",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "dependentSchemas",
        "dependencies",
    }
)


def _path_problem(schema: Mapping[str, Any], path: str) -> str | None:
    parts = path.split(".")
    if any(not part for part in parts):
        return "empty path component"
    current: Any = schema
    for part in parts:
        if not isinstance(current, Mapping):
            return "path traverses a non-object schema"
        indirect = sorted(_INDIRECT_STRUCTURE.intersection(current))
        if indirect:
            return f"unsupported path schema structure: {', '.join(indirect)}"
        if current.get("type") != "object":
            return "path traversal requires explicit type 'object'"
        properties = current.get("properties", {})
        if not isinstance(properties, Mapping) or part not in properties:
            return f"property '{part}' is not declared"
        current = properties[part]
    return None


def validate_rule_references(rules: Sequence[Rule], manifests: Sequence[ToolManifest]) -> None:
    """Prove every policy path exists on every selected tool; never resolve runtime operands.

    Manifests must include every version the caller can execute, including versions pinned
    by resumed steps. Schema syntax is checked by the registry, not by this path validator.
    """
    for rule in rules:
        when = rule.when
        candidates = [
            m for m in manifests if when.tool is None or fnmatch.fnmatchcase(m.name, when.tool)
        ]
        if when.tool is not None and not candidates:
            raise RuleConfigError(
                f"rule '{rule.id}': tool selector '{when.tool}' matches no registered tools"
            )
        candidates = [
            m
            for m in candidates
            if (when.side_effect_class is None or m.side_effect_class == when.side_effect_class)
            and (when.risk_tier is None or m.risk_tier == when.risk_tier)
        ]
        if not candidates:
            raise RuleConfigError(
                f"rule '{rule.id}': no tools match selectors "
                f"tool={when.tool!r}, side_effect_class={when.side_effect_class!r}, "
                f"risk_tier={when.risk_tier!r}"
            )
        for manifest in candidates:
            for path in when.args:
                problem = _path_problem(manifest.input_schema, path)
                if problem:
                    raise RuleConfigError(
                        f"rule '{rule.id}', tool '{manifest.name}@{manifest.version}', "
                        f"arg '{path}': {problem}"
                    )


def load_rules(path: str | Path, *, manifests: Sequence[ToolManifest]) -> tuple[Rule, ...]:
    """Load application policy, refusing stale tool names and argument paths."""
    rules = parse_rules(Path(path).read_text(encoding="utf-8"))
    validate_rule_references(rules, manifests)
    return rules


# --- matching ----------------------------------------------------------------------------------


def lookup(data: Mapping[str, Any], dotted_path: str) -> Any:
    """Value at a dotted path, or MISSING."""
    current: Any = data
    for part in dotted_path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return MISSING
        current = current[part]
    return current


def _resolve(operand: Any, variables: Mapping[str, Any]) -> Any:
    if not _is_variable(operand):
        return operand
    name = operand[1:]
    resolved = lookup(variables, name)
    if resolved is MISSING:
        raise PolicyEvaluationError(f"unresolved policy variable '{operand}'")
    return resolved


def unreadable(op: str, value: Any) -> bool:
    """Whether `value` is unreadable for `op`: the check cannot meaningfully read it.

    Explains a decision; never changes one. Missing or ill-typed values already make positive
    operators false and negative operators true.
    """
    if op == "exists":
        return False  # absence is what it measures
    if op in {"eq", "ne", "in", "not_in"}:
        return value is MISSING or isinstance(value, (Mapping, list, tuple))
    if op in {"gt", "gte", "lt", "lte"}:
        return not _is_number(value)
    if op in {"domain_in", "domain_not_in"}:
        return email_domain(value) is None
    if op in {"any_domain_in", "any_domain_not_in"}:
        try:
            _list_domains(value)
        except PolicyEvaluationError:
            return True
        return False
    raise ValueError(f"unknown operator '{op}'")


def rule_matches(
    rule: Rule, ctx: EvaluationContext, checks: list[DecisionCheck] | None = None
) -> bool:
    """Whether `rule` matches. When `checks` is given, each check this evaluates is appended
    (rule id, path, operator, unreadable), including one that raises; matching is unchanged."""
    when = rule.when
    manifest = ctx.manifest
    if when.tool is not None and not fnmatch.fnmatchcase(manifest.name, when.tool):
        return False
    if when.side_effect_class is not None and manifest.side_effect_class != when.side_effect_class:
        return False
    if when.risk_tier is not None and manifest.risk_tier != when.risk_tier:
        return False
    for path, conditions in when.args.items():
        value = lookup(ctx.resolved_args, path)
        for op, operand in conditions.items():
            if checks is not None:
                checks.append(
                    DecisionCheck(
                        rule_id=rule.id, path=path, op=op, unreadable=unreadable(op, value)
                    )
                )
            resolved = _resolve(operand, ctx.variables)
            problem = check_operand(op, resolved)
            if problem:
                raise PolicyEvaluationError(f"rule '{rule.id}' arg '{path}': {problem}")
            if not _OPS[op](value, resolved):
                return False
    return True
