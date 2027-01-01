"""The condition language: a small, typed subset of Python expressions.

Conditions are parsed and interpreted here. Nothing is ever passed to eval().
"""

import ast
import re
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

# Every variable a rule may use, with its type. A new worker registers its facts here.
VARIABLES: dict[str, str] = {
    "nav_mismatch_bps": "number",
    "max_position_change_pct": "number",
    "disciplinary_event_disclosed": "bool",
    # Subrogation claims (app.claims): the desk's numbers and the AI cross-check.
    "liability_score": "number",
    "net_recovery": "number",
    "days_to_deadline": "number",
    "unsupported_signal_count": "number",
    "adverse_party_cited": "bool",
    "payment_proof_cited": "bool",
    "desk_decision": "string",
    "document_type": "string",
}
# Context, not evidence: sharing one of these does not make two rules conflict.
CONTEXT_VARIABLES = frozenset({"document_type", "desk_decision"})

VAGUE_STEMS = (
    "unusual", "suspicio", "review", "abnormal", "anomal", "irregular", "significant", "material",
    "reasonabl", "unreasonabl", "appropriat", "inappropriat", "concern", "excessive", "questionabl",
    "problematic", "potential", "possibl", "probabl", "maybe", "seem", "appear", "strange", "odd",
)
_FUNCTIONS = {"abs": (1, 1), "min": (2, 10), "max": (2, 10)}
_MAX_LENGTH, _MAX_NODES, _MAX_DEPTH = 500, 100, 20


class ConditionError(ValueError):
    pass


def parse_condition(source: str) -> ast.expr:
    """Validate and return the expression, or raise ConditionError naming the problem."""
    if not source.strip():
        raise ConditionError("condition is empty")
    if len(source) > _MAX_LENGTH:
        raise ConditionError(f"condition is longer than {_MAX_LENGTH} characters")
    for word in re.findall(r"[A-Za-z]+", source):
        if word.lower().startswith(VAGUE_STEMS):
            raise ConditionError(f"condition uses the vague word {word!r}; state a measurable test instead")
    try:
        node = ast.parse(source.strip(), mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise ConditionError("condition is not a valid Python expression") from None
    if sum(1 for _ in ast.walk(node)) > _MAX_NODES:
        raise ConditionError("condition is too complex")
    if _type_of(node, source.strip(), 0) != "bool":
        raise ConditionError("condition does not evaluate to true or false")
    if not fields_of(node):
        raise ConditionError("condition does not test any extracted or computed value")
    return node


def fields_of(node: ast.expr) -> frozenset[str]:
    return names_of(node) - CONTEXT_VARIABLES


def names_of(node: ast.expr) -> frozenset[str]:
    return frozenset(n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in VARIABLES)


def _type_of(node: ast.expr, src: str, depth: int) -> str:
    if depth > _MAX_DEPTH:
        raise ConditionError("condition is nested too deeply")

    def sub(n: ast.expr) -> str:
        return _type_of(n, src, depth + 1)

    def need(n: ast.expr, kind: str) -> None:
        if sub(n) != kind:
            raise ConditionError(f"{ast.get_source_segment(src, n)!r} must be a {kind}")

    match node:
        case ast.Constant(value=bool()):
            return "bool"
        case ast.Constant(value=int() | float()):
            _number(node, src)
            return "number"
        case ast.Constant(value=str()):
            return "string"
        case ast.Name(id=name):
            if name not in VARIABLES:
                raise ConditionError(f"unknown variable {name!r}; known: {', '.join(sorted(VARIABLES))}")
            return VARIABLES[name]
        case ast.BoolOp(values=values):
            for v in values:
                need(v, "bool")
                if isinstance(v, ast.Constant):
                    raise ConditionError("a bare True or False makes part of the condition meaningless")
            return "bool"
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            need(operand, "bool")
            return "bool"
        case ast.UnaryOp(op=ast.USub() | ast.UAdd(), operand=operand):
            need(operand, "number")
            return "number"
        case ast.BinOp(left=left, op=ast.Add() | ast.Sub() | ast.Mult() | ast.Div(), right=right):
            need(left, "number")
            need(right, "number")
            return "number"
        case ast.Compare(left=left, ops=ops, comparators=comparators):
            operands = [left, *comparators]
            kinds = {sub(o) for o in operands}
            if len(kinds) != 1:
                raise ConditionError("condition compares values of different types")
            ordered = (ast.Lt, ast.LtE, ast.Gt, ast.GtE) if kinds == {"number"} else ()
            for op in ops:
                if not isinstance(op, (ast.Eq, ast.NotEq, *ordered)):
                    raise ConditionError(f"comparison {type(op).__name__} is not allowed here")
            for a, b in zip(operands, operands[1:]):
                if ast.dump(a) == ast.dump(b):
                    raise ConditionError("condition compares a value with itself")
            return "bool"
        case ast.Call(func=ast.Name(id=name), args=args, keywords=[]) if name in _FUNCTIONS:
            low, high = _FUNCTIONS[name]
            if not low <= len(args) <= high:
                raise ConditionError(f"{name}() has the wrong number of arguments")
            for a in args:
                need(a, "number")
            return "number"
    raise ConditionError(f"{type(node).__name__} is not allowed in a condition")


def _number(node: ast.Constant, src: str) -> Decimal:
    # Read the literal as written: 0.1 must mean one tenth, not its binary float.
    literal = (ast.get_source_segment(src, node) or "").replace("_", "")
    if not re.fullmatch(r"\d+(\.\d*)?|\.\d+", literal):
        raise ConditionError(f"number {literal!r} must be written in plain decimal form")
    return Decimal(literal)


def evaluate(source: str, facts: dict[str, Any]) -> bool:
    """Evaluate a condition, or raise ConditionError if the answer is not known.

    A missing fact is "unknown", never false, and logic is three-valued: `False and
    unknown` is False because the missing value cannot matter, while `True and unknown`
    is unknown and raises, naming what is missing. Operand order never matters.
    """
    node = parse_condition(source)
    src = source.strip()
    names = sorted(names_of(node))
    missing = [n for n in names if facts.get(n) is None]
    values = {n: _coerce(n, facts[n]) for n in names if n not in missing}

    def ev(n: ast.expr) -> Any:  # None means unknown
        match n:
            case ast.Constant(value=value):
                return value if isinstance(value, (bool, str)) else _number(n, src)
            case ast.Name(id=name):
                return values.get(name)
            case ast.BoolOp(op=op, values=parts):
                results = [ev(p) for p in parts]
                decisive = isinstance(op, ast.Or)  # True settles an `or`, False settles an `and`
                if decisive in results:
                    return decisive
                return None if None in results else not decisive
            case ast.UnaryOp(op=op, operand=operand):
                v = ev(operand)
                if v is None:
                    return None
                return (not v) if isinstance(op, ast.Not) else (-v if isinstance(op, ast.USub) else v)
            case ast.BinOp(left=left, op=op, right=right):
                a, b = ev(left), ev(right)
                if a is None or b is None:
                    return None
                match op:
                    case ast.Add():
                        return a + b
                    case ast.Sub():
                        return a - b
                    case ast.Mult():
                        return a * b
                    case _:
                        return a / b
            case ast.Compare(left=left, ops=ops, comparators=comparators):
                operands = [ev(left), *(ev(c) for c in comparators)]
                results = [
                    None if a is None or b is None else _compare(op, a, b)
                    for op, a, b in zip(ops, operands, operands[1:])
                ]
                if False in results:
                    return False
                return None if None in results else True
            case ast.Call(func=func, args=args):
                resolved = [ev(a) for a in args]
                if None in resolved:
                    return None
                return {"abs": abs, "min": min, "max": max}[func.id](*resolved)
        raise ConditionError("unsupported expression")

    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 50, ROUND_HALF_EVEN
        try:
            result = ev(node)
        except ArithmeticError as exc:
            raise ConditionError(f"arithmetic failed: {type(exc).__name__}") from None
    if result is None:
        raise ConditionError(f"missing value: {', '.join(missing)}")
    return result


def _coerce(name: str, value: Any) -> Any:
    kind = VARIABLES[name]
    if kind == "bool" and isinstance(value, bool):
        return value
    if kind == "string" and isinstance(value, str):
        return value
    if kind == "number" and isinstance(value, (int, str, Decimal)) and not isinstance(value, bool):
        try:
            number = Decimal(value)
        except ArithmeticError:
            number = Decimal("NaN")
        if number.is_finite():
            return number
    raise ConditionError(f"{name} is not a valid {kind}")


def _compare(op: ast.cmpop, a: Any, b: Any) -> bool:
    match op:
        case ast.Eq():
            return a == b
        case ast.NotEq():
            return a != b
        case ast.Lt():
            return a < b
        case ast.LtE():
            return a <= b
        case ast.Gt():
            return a > b
        case _:
            return a >= b
