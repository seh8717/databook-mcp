"""Read-only SQLite index access helpers for databook-mcp."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

KNOWN_TABLES = frozenset(
    {"meta", "docs", "pages", "pages_fts", "outline", "symbols", "records", "examples"}
)


def resolve_index_path(index_path_or_dir: str | Path) -> Path:
    """Resolve an index SQLite file path directly or via a directory's CURRENT pointer."""
    target = Path(index_path_or_dir)
    if not target.exists():
        raise FileNotFoundError(f"Index path does not exist: {target}")

    if target.is_dir():
        pointer = target / "CURRENT"
        if not pointer.is_file():
            raise FileNotFoundError(f"Missing CURRENT pointer file in directory: {target}")
        if pointer.is_symlink():
            raise ValueError("Invalid CURRENT pointer")
        raw_ref = pointer.read_text(encoding="utf-8").strip()
        if not raw_ref or any(x in raw_ref for x in ("..", "/", "\\", ":", "\0", "\n", "\r")):
            raise ValueError("Invalid CURRENT filename")
        resolved = (target / raw_ref).resolve()
        if resolved.parent != target.resolve():
            raise ValueError("CURRENT must reference a file in the index directory")
        if not resolved.is_file():
            raise FileNotFoundError("Missing CURRENT target")
        return resolved

    if not target.is_file():
        raise ValueError(f"Index path is neither a file nor a directory: {target}")
    return target.resolve()


def _to_readonly_sqlite_uri(db_path: Path) -> str:
    return f"{db_path.resolve().as_uri()}?mode=ro"


def open_readonly(index_path_or_dir: str | Path) -> sqlite3.Connection:
    """Open a databook SQLite index strictly in read-only URI mode."""
    db_path = resolve_index_path(index_path_or_dir)
    uri = _to_readonly_sqlite_uri(db_path)
    con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON;")
    return con


def table_exists(con: sqlite3.Connection, table_name: str) -> bool:
    if table_name not in KNOWN_TABLES:
        raise ValueError(f"Unknown table name: {table_name}")
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def table_has_rows(con: sqlite3.Connection, table_name: str) -> bool:
    if not table_exists(con, table_name):
        return False
    row = con.execute(f"SELECT 1 FROM {table_name} LIMIT 1").fetchone()
    return row is not None


def has_lookup_rows(con: sqlite3.Connection) -> bool:
    """Return True if structured lookup targets exist in records or symbols."""
    return table_has_rows(con, "records") or table_has_rows(con, "symbols")


def has_examples(con: sqlite3.Connection) -> bool:
    """Return True if at least one row exists in examples."""
    return table_has_rows(con, "examples")


def get_meta(con: sqlite3.Connection) -> dict[str, str]:
    if not table_exists(con, "meta"):
        return {}
    rows = con.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
    return {str(r["key"]): "" if r["value"] is None else str(r["value"]) for r in rows}


def get_index_status(index_path_or_dir: str | Path) -> dict[str, Any]:
    """Return a read-only summary of the active index and its conditional tools."""
    resolved = resolve_index_path(index_path_or_dir)
    con = open_readonly(resolved)
    try:
        meta = get_meta(con)
        counts: dict[str, int] = {}
        for tbl in ("docs", "pages", "outline", "symbols", "records", "examples"):
            if table_exists(con, tbl):
                row = con.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
                counts[tbl] = int(row["cnt"]) if row else 0
            else:
                counts[tbl] = 0
        lookup_active = has_lookup_rows(con)
        examples_active = has_examples(con)
        return {
            "index_path": str(resolved),
            "schema_version": meta.get("schema_version"),
            "build_id": meta.get("build_id"),
            "meta": meta,
            "counts": counts,
            "conditional_tools": {
                "lookup": lookup_active,
                "examples": examples_active,
            },
        }
    finally:
        con.close()
