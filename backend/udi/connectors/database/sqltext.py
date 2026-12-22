"""SQL text handling for user-written queries: a tokenizer that knows string literals, quoted identifiers and comments, the read-only guard, and
`:name` -> `?` conversion for ODBC.

THE READ-ONLY GUARD IS DEFENCE IN DEPTH, NOT THE CONTROL. It refuses anything but a single SELECT/WITH statement that contains no data-changing keyword
outside literals, and the connector additionally runs source queries in a read-only transaction where the database supports one. The real control is
the database account: give UDI's source connections a read-only login. (A SELECT can still call a function with side effects, or be slow: neither can be
detected from the text.)"""
from __future__ import annotations

import re

from udi.sdk import ConnectorError

FORBIDDEN = {"INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT", "DROP", "ALTER", "CREATE", "TRUNCATE", "GRANT", "REVOKE", "EXEC", "EXECUTE", "CALL", "INTO",
             "LOCK", "COPY", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "REINDEX", "COMMENT", "RENAME", "SET", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT",
             "DECLARE", "HANDLER", "LOAD", "OUTFILE", "DUMPFILE", "SHUTDOWN", "KILL", "REPLACE"}
# REPLACE is also a string function: allowed when it is called, i.e. directly followed by "(" (see check_read_only)
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$#]*")


def tokens(sql: str) -> list[tuple[str, str]]:
    """-> [(kind, text)] with kind in: word, string, ident, comment, param, punct, space. Raises on an unterminated literal or comment."""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            j = i
            while j < n and sql[j].isspace():
                j += 1
            out.append(("space", sql[i:j])); i = j; continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(("comment", sql[i:j])); i = j; continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                raise ConnectorError("unterminated /* comment in the query", "INVALID_QUERY")
            out.append(("comment", sql[i:j + 2])); i = j + 2; continue
        if c == "'" or (c in "nNeE" and i + 1 < n and sql[i + 1] == "'" and not (i and (sql[i - 1].isalnum() or sql[i - 1] == "_"))):
            j = i + (2 if c != "'" else 1)
            while True:
                k = sql.find("'", j)
                if k < 0:
                    raise ConnectorError("unterminated string literal in the query", "INVALID_QUERY")
                if k + 1 < n and sql[k + 1] == "'":
                    j = k + 2; continue
                break
            out.append(("string", sql[i:k + 1])); i = k + 1; continue
        if c == "$":  # PostgreSQL dollar quoting: $tag$ ... $tag$
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                k = sql.find(tag, i + len(tag))
                if k < 0:
                    raise ConnectorError("unterminated dollar-quoted string in the query", "INVALID_QUERY")
                out.append(("string", sql[i:k + len(tag)])); i = k + len(tag); continue
        if c in '"`[':
            close = {'"': '"', "`": "`", "[": "]"}[c]
            k = sql.find(close, i + 1)
            if k < 0:
                raise ConnectorError("unterminated quoted identifier in the query", "INVALID_QUERY")
            out.append(("ident", sql[i:k + 1])); i = k + 1; continue
        if c == ":" and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_") and not (i and sql[i - 1] == ":"):
            m = _WORD.match(sql, i + 1)
            out.append(("param", sql[i:m.end()])); i = m.end(); continue
        m = _WORD.match(sql, i)
        if m:
            out.append(("word", m.group(0))); i = m.end(); continue
        out.append(("punct", c)); i += 1
    return out


def check_read_only(sql: str) -> str:
    """Returns the query without a trailing semicolon. Raises INVALID_QUERY (a configuration error, not retryable) otherwise."""
    if not sql or not sql.strip():
        raise ConnectorError("the query is empty", "INVALID_QUERY")
    if len(sql) > 100_000:
        raise ConnectorError("the query is longer than 100,000 characters", "INVALID_QUERY")
    toks = tokens(sql)
    code = [(k, t) for k, t in toks if k not in ("space", "comment")]
    while code and code[-1] == ("punct", ";"):
        code.pop()
    if not code:
        raise ConnectorError("the query is empty", "INVALID_QUERY")
    if any(t == ";" for k, t in code if k == "punct"):
        raise ConnectorError("only ONE statement is allowed (remove the ';' between statements)", "INVALID_QUERY")
    first = code[0][1].upper() if code[0][0] == "word" else ""
    if code[0] == ("punct", "("):
        first = next((t.upper() for k, t in code if k == "word"), "")
    if first not in ("SELECT", "WITH"):
        raise ConnectorError("a source query must be a SELECT (or WITH ... SELECT) statement", "INVALID_QUERY")
    for idx, (k, t) in enumerate(code):
        if k == "word" and t.upper() in FORBIDDEN:
            if t.upper() == "REPLACE" and idx + 1 < len(code) and code[idx + 1] == ("punct", "("):
                continue  # the REPLACE() string function
            raise ConnectorError(f"the query contains '{t}', which is not allowed in a read-only source query", "INVALID_QUERY")
    # strip the trailing ';' (and anything after it that is only whitespace/comments)
    last = max(i for i, (k, _) in enumerate(toks) if k not in ("space", "comment") and (k, _) != ("punct", ";")) if code else 0
    return "".join(t for _, t in toks[:last + 1])


def param_names(sql: str) -> list[str]:
    return [t[1:] for k, t in tokens(sql) if k == "param"]


def to_qmark(sql: str, params: dict) -> tuple[str, list]:
    """`:name` placeholders -> `?` (ODBC), in order, leaving literals and comments untouched. Every placeholder must have a value."""
    out, values = [], []
    for k, t in tokens(sql):
        if k == "param":
            name = t[1:]
            if name not in params:
                raise ConnectorError(f"no value for query parameter :{name}", "INVALID_QUERY")
            out.append("?"); values.append(params[name])
        else:
            out.append(t)
    return "".join(out), values


def check_params(sql: str, params: dict | None) -> dict:
    params = dict(params or {})
    names = set(param_names(sql))
    missing = sorted(names - set(params))
    if missing:
        raise ConnectorError(f"no value for query parameter(s): {', '.join(':' + m for m in missing)}", "INVALID_QUERY")
    for k, v in params.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)):
            raise ConnectorError(f"invalid parameter name '{k}'", "INVALID_QUERY")
        if isinstance(v, (dict, list)):
            raise ConnectorError(f"parameter :{k} must be a single value", "INVALID_QUERY")
    return {k: v for k, v in params.items() if k in names}
