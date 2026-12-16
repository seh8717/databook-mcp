"""Stdlib-only argument validation and SQLite/FTS5 query handlers for databook-mcp."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Collection, Mapping

from .pageprep import normalize_for_fts

_FTS_TOKEN_RE = re.compile(r"\w+(?:\.\w+)*")
_UNSAFE_TEXT_RE = re.compile(r"[\x00\ud800-\udfff]")


def validate_tool_arguments(
    arguments: Mapping[str, Any] | None,
    allowed_keys: Collection[str],
) -> dict[str, Any]:
    """Validate tool argument keys and reject NUL bytes, unpaired surrogates, and unknown keys."""
    args = dict(arguments) if arguments is not None else {}
    for value in (*args, *args.values()):
        if isinstance(value, str) and _UNSAFE_TEXT_RE.search(value):
            raise ValueError("Arguments cannot contain NUL or unpaired surrogates")
    unknown = args.keys() - set(allowed_keys)
    if unknown:
        raise ValueError(f"Unknown argument(s): {', '.join(sorted(unknown))}")
    return args


def _coerce(
    args: Mapping[str, Any],
    field: str,
    expected_type: type,
    *,
    required: bool = False,
    default: Any = None,
    min_value: int | None = None,
    max_value: int | None = None,
    allow_empty: bool = False,
) -> Any:
    """Validate and coerce a single tool argument."""
    if field not in args or args[field] is None:
        if required:
            raise ValueError(f"Missing required argument '{field}'")
        return default

    val = args[field]
    if expected_type is bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            low = val.strip().lower()
            if low in {"true", "1", "yes"}:
                return True
            if low in {"false", "0", "no"}:
                return False
        raise ValueError(f"Argument '{field}' must be a boolean")

    if expected_type is int:
        if isinstance(val, bool):
            raise ValueError(f"Argument '{field}' must be an integer, not boolean")
        if isinstance(val, int):
            num = val
        elif isinstance(val, str) and re.fullmatch(r"[+-]?\d+", val.strip()):
            num = int(val.strip())
        else:
            raise ValueError(f"Argument '{field}' must be an integer")
        if not -(1 << 63) <= num < 1 << 63:
            raise ValueError(f"Argument '{field}' exceeds SQLite integer range")
        if min_value is not None and num < min_value:
            raise ValueError(f"Argument '{field}' must be >= {min_value}")
        if max_value is not None and num > max_value:
            raise ValueError(f"Argument '{field}' must be <= {max_value}")
        return num

    if expected_type is str:
        if not isinstance(val, str):
            raise ValueError(f"Argument '{field}' must be a string")
        text = val.strip()
        if not allow_empty and not text:
            raise ValueError(f"Argument '{field}' must be a non-empty string")
        return text

    raise TypeError(f"Unsupported expected_type: {expected_type}")


def _parse_quality_flags(raw_flags: str | None) -> list[str]:
    if not raw_flags:
        return []
    return [part.strip() for part in raw_flags.split(",") if part.strip()]


def _build_fts_match_expr(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(normalize_for_fts(query.strip()))
    if not tokens:
        return ""
    quoted = ['"' + tok.replace('"', '""') + '"' for tok in tokens]
    return " ".join(quoted)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_excerpt(text: str, needle: str, radius: int = 120) -> str:
    if not text:
        return ""
    idx = text.lower().find(needle.lower())
    if idx < 0:
        snippet = text[: radius * 2].strip()
        return snippet + ("..." if len(text) > radius * 2 else "")
    start = max(0, idx - radius)
    end = min(len(text), idx + len(needle) + radius)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def query_docs(con: sqlite3.Connection, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute the `docs` tool query."""
    role = _coerce(args, "role", str, required=False, default=None)
    if role is not None:
        doc_rows = con.execute(
            "SELECT * FROM docs WHERE role = ? ORDER BY doc_id", (role,)
        ).fetchall()
    else:
        doc_rows = con.execute("SELECT * FROM docs ORDER BY doc_id").fetchall()

    documents: list[dict[str, Any]] = []
    total_indexed = 0
    for dr in doc_rows:
        did = str(dr["doc_id"])
        quality = json.loads(dr["quality_counts_json"])
        idx_cnt = quality.get("indexed_pages", dr["page_count"])
        total_indexed += idx_cnt
        documents.append(
            {
                "doc_id": did,
                "title": dr["title"],
                "filename": dr["filename"],
                "sha256": dr["sha256"],
                "page_count": int(dr["page_count"]),
                "indexed_pages": idx_cnt,
                "role": dr["role"],
                "role_source": dr["role_source"],
                "revision": dr["revision"],
                "extractor": dr["extractor"],
                "extractor_version": dr["extractor_version"],
                "has_outline": bool(dr["has_outline"]),
                "flagged_pages": quality.get("flagged_pages", 0),
                "quality_flag_counts": quality.get("quality_flag_counts", {}),
            }
        )

    return {
        "total_docs": len(documents),
        "total_indexed_pages": total_indexed,
        "documents": documents,
    }


def query_outline(con: sqlite3.Connection, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute the `outline` tool query."""
    doc_id = _coerce(args, "doc_id", str, required=False, default=None)
    max_level = _coerce(args, "max_level", int, required=False, default=None, min_value=1)
    query = _coerce(args, "query", str, required=False, default=None)
    limit = _coerce(args, "limit", int, required=False, default=100, min_value=1, max_value=500)

    clauses: list[str] = []
    params: list[Any] = []
    if doc_id is not None:
        clauses.append("doc_id = ?")
        params.append(doc_id)
    if max_level is not None:
        clauses.append("level <= ?")
        params.append(max_level)
    if query is not None:
        like = f"%{_escape_like(query)}%"
        clauses.append(
            "(title LIKE ? ESCAPE '\\' COLLATE NOCASE OR number LIKE ? ESCAPE '\\' COLLATE NOCASE "
            "OR COALESCE(tag, '') LIKE ? ESCAPE '\\' COLLATE NOCASE)"
        )
        params.extend([like, like, like])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT doc_id, ord, level, number, tag, title,
               page_start, page_end, end_exact, parent_ord, root_ord
        FROM outline
        {where_sql}
        ORDER BY doc_id ASC, ord ASC
        LIMIT ? OFFSET ?
    """
    params.extend([limit, _coerce(args, "offset", int, default=0, min_value=0)])
    rows = con.execute(sql, params).fetchall()
    entries = [
        {
            "doc_id": str(r["doc_id"]),
            "ord": int(r["ord"]),
            "level": int(r["level"]),
            "number": str(r["number"]),
            "tag": r["tag"],
            "title": str(r["title"]),
            "page_start": int(r["page_start"]),
            "page_end": int(r["page_end"]),
            "end_exact": bool(r["end_exact"]),
            "parent_ord": r["parent_ord"],
            "root_ord": r["root_ord"],
        }
        for r in rows
    ]
    return {
        "doc_id": doc_id,
        "count": len(entries),
        "entries": entries,
    }


def query_search(con: sqlite3.Connection, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute the `search` tool query (exact symbol + FTS5 BM25 ranking)."""
    query = _coerce(args, "query", str, required=True)
    doc_id = _coerce(args, "doc_id", str, required=False, default=None)
    limit = _coerce(args, "limit", int, required=False, default=20, min_value=1, max_value=100)

    offset = _coerce(args, "offset", int, default=0, min_value=0)
    pool = min(max((offset + limit) * 4, 100), (1 << 63) - 1)
    fts_expr = _build_fts_match_expr(query)
    tokens = _FTS_TOKEN_RE.findall(normalize_for_fts(query))
    needle = " ".join(tokens)
    ranks: dict[tuple[str, int], tuple[float, bool, bool]] = {}
    symbols: dict[tuple[str, int], list[str]] = {}
    doc_filter = " AND doc_id = ?" if doc_id is not None else ""
    params = [doc_id] if doc_id is not None else []
    if fts_expr:
        rows = con.execute(
            "SELECT doc_id, pdf_page, bm25(pages_fts) AS score, "
            "instr(lower(heading), lower(?)) AS in_heading, section_start FROM pages_fts "
            "WHERE pages_fts MATCH ?" + doc_filter +
            " ORDER BY score, doc_id, pdf_page LIMIT ?",
            [needle, fts_expr, *params, pool],
        )
        for row in rows:
            ranks[row["doc_id"], row["pdf_page"]] = (
                row["score"],
                bool(row["in_heading"]),
                bool(row["section_start"]),
            )
    if len(tokens) == 1:
        rows = con.execute(
            "SELECT doc_id,pdf_page,symbol FROM symbols WHERE symbol = ? COLLATE NOCASE"
            + doc_filter,
            [needle, *params],
        )
        for row in rows:
            symbols.setdefault((row["doc_id"], row["pdf_page"]), []).append(row["symbol"])

    def order(key: tuple[str, int]) -> tuple[float, tuple[str, int]]:
        rank, heading, start = ranks.get(key, (None, False, False))
        # SQLite BM25 is negative. Preserve its order within each bonus tier.
        relevance = -(rank or 0.0)
        score = relevance / (1 + relevance) + 0.5 * (key in symbols) + 0.25 * heading
        # Prefer a section opening over a short continuation table.
        if start and key in symbols:
            score += 0.25 * relevance / (1 + relevance)
        return -score, key

    keys = sorted(ranks.keys() | symbols.keys(), key=order)
    results = []
    for key in keys[offset : offset + limit]:
        row = con.execute(
            """SELECT p.printed_page,p.quality_flags,p.body,
                      o.number, o.title, p.header
               FROM pages p LEFT JOIN outline o ON o.doc_id=p.doc_id AND o.ord=p.outline_ord
               WHERE p.doc_id=? AND p.pdf_page=?""",
            key,
        ).fetchone()
        if row is None:
            continue
        matched = symbols.get(key, [])
        source, match_type = ("symbol", "exact_symbol") if matched else ("fts", "fts_bm25")
        if matched and key in ranks:
            source, match_type = "symbol+fts", "exact_symbol+fts_bm25"
        heading = (
            f"{row['number']} {row['title']}".strip()
            if row["title"] is not None
            else row["header"]
        )
        body = row["body"]
        results.append(
            {
                "doc_id": key[0],
                "pdf_page": key[1],
                "printed_page": row["printed_page"],
                "heading": heading,
                "quality_flags": _parse_quality_flags(row["quality_flags"]),
                "snippet": _extract_excerpt(
                    body, needle if needle.lower() in body.lower() else tokens[0]
                ),
                "match_source": source,
                "match_type": match_type,
                "matched_symbols": matched,
                "bm25": ranks[key][0] if key in ranks else None,
            }
        )
    return {
        "query": query,
        "doc_id": doc_id,
        "fts_expression": fts_expr,
        "count": len(results),
        "hits": results,
    }


def query_page(con: sqlite3.Connection, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute the `page` tool query with character-window pagination."""
    doc_id = _coerce(args, "doc_id", str, required=True)
    pdf_page = _coerce(args, "pdf_page", int, required=False, default=None, min_value=1)
    printed_page = _coerce(args, "printed_page", str, required=False, default=None)
    use_raw = _coerce(args, "raw", bool, required=False, default=False)

    if pdf_page is None and printed_page is None:
        raise ValueError("Provide exactly one of 'pdf_page' or 'printed_page'")
    if pdf_page is not None and printed_page is not None:
        raise ValueError("Arguments 'pdf_page' and 'printed_page' are mutually exclusive")

    offset = _coerce(args, "offset", int, default=0, min_value=0)
    budget = _coerce(args, "max_chars", int, default=16000, min_value=200, max_value=100000)
    lookup_mode = "pdf_page" if pdf_page is not None else "printed_page"
    target = pdf_page if pdf_page is not None else printed_page
    field = "raw" if use_raw else "body"
    rows = con.execute(
        f"SELECT doc_id,pdf_page,printed_page,{field},header,quality_flags FROM pages "
        f"WHERE doc_id=? AND {lookup_mode}=? ORDER BY pdf_page",
        (doc_id, target),
    )
    # One character window over the concatenated page texts. Retain every
    # physical coordinate, including matches outside the requested window.
    matches = []
    total = 0
    for row in rows:
        text = row[field]
        start = max(0, offset - total)
        stop = max(0, offset + budget - total)
        flags = _parse_quality_flags(row["quality_flags"])
        matches.append(
            {
                "doc_id": doc_id,
                "pdf_page": row["pdf_page"],
                "printed_page": row["printed_page"],
                "header": row["header"],
                "quality_flags": flags,
                "quality_flags_raw": row["quality_flags"],
                "has_quality_warnings": bool(flags),
                "text": text[start:stop],
                "text_kind": field,
                "total_chars": len(text),
                "truncated": stop < len(text),
            }
        )
        total += len(text)
    if not matches:
        raise ValueError(f"Page not found for doc_id={doc_id!r}, {lookup_mode}={target!r}")
    result: dict[str, Any] = {
        "lookup_mode": lookup_mode,
        "match_count": len(matches),
        "total_chars": total,
        "truncated": offset + budget < total,
    }
    if result["truncated"]:
        result["next_offset"] = offset + budget
    if len(matches) == 1:
        result.update(matches[0])
    else:
        result["matches"] = matches
    return result


def query_lookup(con: sqlite3.Connection, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute the conditional `lookup` tool query over records and symbols."""
    key = _coerce(args, "key", str, required=True)
    kind = _coerce(args, "kind", str, required=False, default=None)
    doc_id = _coerce(args, "doc_id", str, required=False, default=None)
    limit = _coerce(args, "limit", int, required=False, default=20, min_value=1, max_value=100)

    skip = _coerce(args, "offset", int, default=0, min_value=0)
    records_out: list[dict[str, Any]] = []
    symbols_out: list[dict[str, Any]] = []
    filters: list[str] = []
    values: list[Any] = []
    for field, value in (("kind", kind), ("doc_id", doc_id)):
        if value is not None:
            filters.append(f"{field}=?")
            values.append(value)
    # Global order is exact records, exact symbols, partial records, partial
    # symbols. Stop before substring scans if exact hits fill the window.
    remaining = limit
    for exact in (True, False):
        for table, column, order in (
            ("records", "key", "id"),
            ("symbols", "symbol", "doc_id,pdf_page,symbol"),
        ):
            if not remaining:
                break
            predicate = f"{column} = ? COLLATE NOCASE"
            params = [key]
            if not exact:
                predicate = f"{column} != ? COLLATE NOCASE AND {column} LIKE ? ESCAPE '\\'"
                params.append(f"%{_escape_like(key)}%")
            where = " AND ".join([predicate, *filters])
            sql = f"SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ?"
            for row in con.execute(
                sql, [*params, *values, min(skip + remaining, (1 << 63) - 1)]
            ):
                if skip:
                    skip -= 1
                    continue
                remaining -= 1
                if table == "records":
                    item = dict(row)
                    item.pop("origin")
                    raw = item.pop("payload_json")
                    try:
                        item["payload"] = json.loads(raw)
                    except json.JSONDecodeError:
                        item["payload"] = raw
                    records_out.append(item)
                else:
                    printed = con.execute(
                        "SELECT printed_page FROM pages WHERE doc_id=? AND pdf_page=?",
                        (row["doc_id"], row["pdf_page"]),
                    ).fetchone()
                    symbols_out.append(dict(row, printed_page=printed[0] if printed else None))

    return {
        "key": key,
        "kind": kind,
        "doc_id": doc_id,
        "record_count": len(records_out),
        "symbol_count": len(symbols_out),
        "total_count": len(records_out) + len(symbols_out),
        "records": records_out,
        "symbols": symbols_out,
    }


def query_examples(con: sqlite3.Connection, args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute the conditional `examples` tool query."""
    example_id = _coerce(args, "id", str, required=False, default=None)
    query = _coerce(args, "query", str, required=False, default=None)
    limit = _coerce(args, "limit", int, required=False, default=20, min_value=1, max_value=100)

    offset = _coerce(args, "offset", int, default=0, min_value=0)
    include_body = _coerce(args, "include_body", bool, default=False)
    projection = "body" if example_id or include_body else "length(body) AS body_chars"
    where, params = "", []
    if example_id is not None:
        where = "WHERE id=?"
        params = [example_id]
    elif query is not None:
        where = "WHERE " + " OR ".join(
            f"{field} LIKE ? ESCAPE '\\'" for field in ("title", "summary", "body")
        )
        params = [f"%{_escape_like(query)}%"] * 3
    rows = con.execute(
        f"SELECT id,title,summary,path,{projection} FROM examples {where} ORDER BY id LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    items = [dict(row) for row in rows]
    if example_id and not items and not offset:
        raise ValueError(f"Example not found: {example_id!r}")
    return {"count": len(items), "examples": items}
