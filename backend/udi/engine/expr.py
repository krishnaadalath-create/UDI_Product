"""Safe expression language. Python expression *syntax* parsed with `ast`, evaluated by our own
interpreter over an allowlist of node types and functions. No eval/exec, no attribute access,
no imports, no arbitrary calls."""
from __future__ import annotations

import ast
import operator
from datetime import datetime
from typing import Any, Callable


class ExprError(Exception):
    pass


def _s(v: Any) -> Any:
    return None if v is None else str(v)


def _fn_substr(v, start, length=None):
    if v is None:
        return None
    s = str(v)
    return s[int(start):] if length is None else s[int(start): int(start) + int(length)]


def _fn_to_date(v, fmt="%Y-%m-%d"):
    return None if v in (None, "") else datetime.strptime(str(v), fmt).date()


def _fn_fmt_date(v, fmt="%Y-%m-%d"):
    return None if v is None else v.strftime(fmt)


def _fn_bool(v):
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y", "t")
    return bool(v)


def _fn_int(v):
    return None if v in (None, "") else int(float(v))


def _fn_float(v):
    return None if v in (None, "") else float(v)


def _txt(v):
    return None if v is None else str(v)


def _fn_pad(v, width, ch=" ", left=True):
    if v is None:
        return None
    ch = (str(ch) or " ")[0]
    return str(v).rjust(int(width), ch) if left else str(v).ljust(int(width), ch)


def _fn_map_value(v, pairs, default=None):
    """Static lookup table: [["US", "United States"], ["DE", "Germany"]]. Keys are compared as trimmed text, exactly."""
    if v is None:
        return default
    key = str(v).strip()
    for p in pairs:
        if isinstance(p, list) and len(p) == 2 and str(p[0]).strip() == key:
            return p[1]
    return default


def _fn_col(_name):  # evaluated specially in Expression._ev (it needs the record); here only so the checker accepts the name
    raise ExprError("col() needs a record")


FUNCTIONS: dict[str, Callable] = {
    "left": lambda v, n: None if v is None else str(v)[: max(int(n), 0)],
    "right": lambda v, n: None if v is None else (str(v)[-int(n):] if int(n) > 0 else ""),
    "lpad": lambda v, width, ch=" ": _fn_pad(v, width, ch, True),
    "rpad": lambda v, width, ch=" ": _fn_pad(v, width, ch, False),
    "proper": lambda v: None if v is None else str(v).title(),
    "contains": lambda v, part: False if v is None else str(part) in str(v),
    "startswith": lambda v, part: False if v is None else str(v).startswith(str(part)),
    "endswith": lambda v, part: False if v is None else str(v).endswith(str(part)),
    "today": lambda: datetime.now().date().isoformat(),
    "map_value": _fn_map_value,
    "col": _fn_col,
    "upper": lambda v: None if v is None else str(v).upper(),
    "lower": lambda v: None if v is None else str(v).lower(),
    "trim": lambda v: None if v is None else str(v).strip(),
    "concat": lambda *a: "".join("" if x is None else str(x) for x in a),
    "substr": _fn_substr,
    "replace": lambda v, a, b: None if v is None else str(v).replace(a, b),
    "split": lambda v, sep, i: None if v is None else (str(v).split(sep) + [None] * (int(i) + 1))[int(i)],
    "coalesce": lambda *a: next((x for x in a if x not in (None, "")), None),
    "int": _fn_int, "float": _fn_float, "str": _s, "bool": _fn_bool,
    "len": lambda v: 0 if v is None else len(str(v)),
    "round": lambda v, n=0: None if v is None else round(float(v), int(n)),
    "abs": lambda v: None if v is None else abs(v),
    "to_date": _fn_to_date, "format_date": _fn_fmt_date,
    "is_null": lambda v: v in (None, ""),
    "days_between": lambda a, b: (b - a).days,
}

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod}
_CMP = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
        ast.Gt: operator.gt, ast.GtE: operator.ge,
        ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}


def _check(node: ast.AST) -> None:
    allowed = (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.BinOp, ast.UnaryOp, ast.Not, ast.USub,
               ast.Compare, ast.IfExp, ast.Call, ast.Name, ast.Load, ast.Constant, ast.Tuple, ast.List,
               ast.Attribute, *_BIN, *_CMP)
    for n in ast.walk(node):
        if not isinstance(n, allowed):
            raise ExprError(f"disallowed syntax: {type(n).__name__}")
        if isinstance(n, ast.Call):
            if not isinstance(n.func, ast.Name) or n.func.id not in FUNCTIONS or n.keywords:
                raise ExprError("only allowlisted functions with positional args may be called")
        if isinstance(n, ast.Attribute) and not isinstance(n.value, ast.Name):
            raise ExprError("only simple dotted field names are allowed")


class Expression:
    def __init__(self, text: str):
        self.text = text
        try:
            self._tree = ast.parse(text.strip(), mode="eval")
        except SyntaxError as e:
            raise ExprError(f"syntax error in '{text}': {e.msg}") from e
        _check(self._tree)

    def fields(self) -> set[str]:
        out = set()
        for n in ast.walk(self._tree):
            if isinstance(n, ast.Attribute):
                out.add(f"{n.value.id}.{n.attr}")  # type: ignore[attr-defined]
        for n in ast.walk(self._tree):
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "col" and len(n.args) == 1 and isinstance(n.args[0], ast.Constant):
                out.add(str(n.args[0].value))
        for n in ast.walk(self._tree):
            if isinstance(n, ast.Name) and n.id not in FUNCTIONS:
                if not any(o.startswith(n.id + ".") for o in out):
                    out.add(n.id)
        return out

    def __call__(self, rec: dict) -> Any:
        try:
            return self._ev(self._tree.body, rec)
        except ExprError:
            raise
        except Exception as e:  # runtime data errors become ExprError (record-level failures)
            raise ExprError(f"{self.text}: {type(e).__name__}: {e}") from e

    def _ev(self, n: ast.AST, rec: dict) -> Any:
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Name):
            if n.id not in rec:
                raise ExprError(f"unknown field '{n.id}'")
            return rec[n.id]
        if isinstance(n, ast.Attribute):
            key = f"{n.value.id}.{n.attr}"  # type: ignore[attr-defined]
            if key not in rec:
                raise ExprError(f"unknown field '{key}'")
            return rec[key]
        if isinstance(n, ast.BoolOp):
            vals = (self._ev(v, rec) for v in n.values)
            return all(vals) if isinstance(n.op, ast.And) else any(vals)
        if isinstance(n, ast.UnaryOp):
            v = self._ev(n.operand, rec)
            return (not v) if isinstance(n.op, ast.Not) else -v
        if isinstance(n, ast.BinOp):
            return _BIN[type(n.op)](self._ev(n.left, rec), self._ev(n.right, rec))
        if isinstance(n, ast.Compare):
            left = self._ev(n.left, rec)
            for op, comp in zip(n.ops, n.comparators):
                right = self._ev(comp, rec)
                if not _CMP[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(n, ast.IfExp):
            return self._ev(n.body if self._ev(n.test, rec) else n.orelse, rec)
        if isinstance(n, (ast.Tuple, ast.List)):
            return [self._ev(e, rec) for e in n.elts]
        if isinstance(n, ast.Call):
            if n.func.id == "col":  # type: ignore[attr-defined]  col("First Name"): a field whose name is not a plain identifier
                if len(n.args) != 1 or not isinstance(n.args[0], ast.Constant) or not isinstance(n.args[0].value, str):
                    raise ExprError('col() takes one field name in quotes, e.g. col("First Name")')
                if n.args[0].value not in rec:
                    raise ExprError(f"unknown field '{n.args[0].value}'")
                return rec[n.args[0].value]
            return FUNCTIONS[n.func.id](*[self._ev(a, rec) for a in n.args])  # type: ignore[attr-defined]
        raise ExprError(f"unsupported node {type(n).__name__}")
