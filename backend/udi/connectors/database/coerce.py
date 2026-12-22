"""Column metadata and value coercion for database targets and keyed lookups.

Values arriving from files are strings ("42", "2026-01-31", "true"); a database column has a type. Converting here (instead of letting the driver or the
database guess) gives the SAME behaviour on every database and turns a bad value into a per-ROW rejection with a reason, instead of a failed chunk."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

FAMILIES = ("integer", "decimal", "float", "boolean", "date", "datetime", "time", "string", "binary", "other")
_TRUE, _FALSE = {"true", "t", "yes", "y", "1", "on"}, {"false", "f", "no", "n", "0", "off"}


@dataclass
class Col:
    name: str
    family: str = "other"
    nullable: bool = True
    length: int | None = None         # max characters for strings (None = unknown/unbounded)
    has_default: bool = False
    type_name: str = ""

    def view(self) -> dict:
        return {"name": self.name, "type": self.type_name.lower() or self.family, "family": self.family, "nullable": self.nullable, "length": self.length}


def family_of(type_name: str) -> str:
    t = type_name.upper()
    if re.search(r"\b(BOOL|BOOLEAN|BIT)\b", t):
        return "boolean"
    if re.search(r"INT|SERIAL|COUNTER|LONG\b|SMALLINT|TINYINT|BIGINT", t) and "INTERVAL" not in t and "POINT" not in t:
        return "integer"
    if re.search(r"NUMERIC|DECIMAL|NUMBER|MONEY|CURRENCY", t):
        return "decimal"
    if re.search(r"FLOAT|DOUBLE|REAL|BINARY_DOUBLE|BINARY_FLOAT", t):
        return "float"
    if "TIMESTAMP" in t or "DATETIME" in t:
        return "datetime"
    if re.fullmatch(r"\s*DATE\s*", t):
        return "date"
    if re.fullmatch(r"\s*TIME(\s*\(\d+\))?(\s+WITHOUT TIME ZONE)?\s*", t):
        return "time"
    if re.search(r"CHAR|TEXT|CLOB|STRING|VARCHAR|NVARCHAR|UUID|GUID|XML|JSON|MEMO", t):
        return "string"
    if re.search(r"BLOB|BINARY|BYTEA|IMAGE|RAW", t):
        return "binary"
    return "other"


class Reject(Exception):
    def __init__(self, field: str | None, code: str, message: str):
        super().__init__(message)
        self.field, self.code, self.message = field, code, message


def _dec(v: Any, name: str) -> Decimal:
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError) as e:
        raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' is not a number") from e
    if not d.is_finite():
        raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' is not a finite number")
    return d


def _short(v: Any) -> str:
    s = str(v)
    return s if len(s) <= 40 else s[:37] + "..."


def coerce(col: Col, v: Any, *, empty_as_null: bool = True, date_formats: tuple[str, ...] = ()) -> Any:
    """Convert one value for `col`. Raises Reject with a message that names the column (and only a SHORT form of the value)."""
    name = col.name
    if isinstance(v, str) and v == "" and empty_as_null and col.family != "string":
        v = None
    if v is None:
        if not col.nullable and not col.has_default:
            raise Reject(name, "NOT_NULL", f"{name} is required (the column does not accept empty values)")
        return None
    f = col.family
    if f == "integer":
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, int):
            return v
        d = _dec(v, name)
        if d != d.to_integral_value():
            raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' is not a whole number")
        return int(d)
    if f == "decimal":
        return v if isinstance(v, Decimal) else _dec(v, name)
    if f == "float":
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        return float(_dec(v, name))
    if f == "boolean":
        if isinstance(v, bool):
            return v
        s = str(v).strip().lower()
        if s in _TRUE:
            return True
        if s in _FALSE:
            return False
        raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' is not true/false")
    if f in ("date", "datetime"):
        if isinstance(v, dt.datetime):
            return v.date() if f == "date" else v
        if isinstance(v, dt.date):
            return v if f == "date" else dt.datetime(v.year, v.month, v.day)
        s = str(v).strip()
        for fmt in date_formats:
            try:
                p = dt.datetime.strptime(s, fmt)
                return p.date() if f == "date" else p
            except ValueError:
                continue
        try:
            p = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError as e:
            raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' is not a {'date' if f == 'date' else 'date/time'} (expected YYYY-MM-DD"
                         f"{'' if f == 'date' else '[ HH:MM[:SS]]'}{' or ' + ', '.join(date_formats) if date_formats else ''})") from e
        if f == "date":
            if p.time() != dt.time(0) and len(s) > 10:
                raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' has a time, but the column holds dates only")
            return p.date()
        return p.replace(tzinfo=None) if p.tzinfo is None else p
    if f == "time":
        if isinstance(v, dt.time):
            return v
        try:
            return dt.time.fromisoformat(str(v).strip())
        except ValueError as e:
            raise Reject(name, "TYPE_MISMATCH", f"{name}: '{_short(v)}' is not a time (HH:MM[:SS])") from e
    if f == "string":
        s = v if isinstance(v, str) else (v.isoformat() if isinstance(v, (dt.date, dt.datetime, dt.time)) else str(v))
        if col.length and len(s) > col.length:
            raise Reject(name, "TOO_LONG", f"{name}: value is {len(s)} characters, the column allows {col.length}")
        return s
    return v


def norm_key(v: Any, family: str | None = None) -> Any:
    """Comparable form of a key value, driven by the REFERENCE column's type family:
      numeric columns: "42", 42, 42.0 and Decimal('42.0') all compare equal (strings are parsed);
      date/datetime columns: date objects and ISO strings compare equal;
      string (or unknown) columns: exact text, so zero-padded codes such as "007" never match "7"."""
    if v is None or (isinstance(v, str) and v == "" and family not in (None, "string")):
        return None
    if family in ("integer", "decimal", "float"):
        try:
            d = Decimal(str(v).strip()) if not isinstance(v, bool) else Decimal(int(v))
        except (InvalidOperation, ValueError):
            return ("!", str(v))  # cannot be a number: matches nothing numeric
        if not d.is_finite():
            return ("!", str(v))
        return str(int(d)) if d == d.to_integral_value() else str(d.normalize())
    if family in ("date", "datetime"):
        if isinstance(v, dt.datetime):
            return (v.date() if family == "date" else v.replace(tzinfo=None)).isoformat()
        if isinstance(v, dt.date):
            return v.isoformat() if family == "date" else dt.datetime(v.year, v.month, v.day).isoformat()
        try:
            p = dt.datetime.fromisoformat(str(v).strip())
            return p.date().isoformat() if family == "date" else p.replace(tzinfo=None).isoformat()
        except ValueError:
            return ("!", str(v))
    if family == "boolean":
        s2 = str(v).strip().lower()
        return "1" if v is True or s2 in _TRUE else "0" if v is False or s2 in _FALSE else ("!", str(v))
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)
