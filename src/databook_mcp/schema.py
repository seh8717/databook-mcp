"""SQLite/FTS5 schema definition for databook-mcp v0.1."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

SCHEMA_VERSION = "3"

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS docs (
    doc_id TEXT PRIMARY KEY,
    title TEXT,
    filename TEXT,
    sha256 TEXT NOT NULL,
    page_count INTEGER NOT NULL,
    role TEXT,
    role_source TEXT,
    revision TEXT,
    extractor TEXT NOT NULL,
    extractor_version TEXT,
    has_outline INTEGER NOT NULL DEFAULT 0,
    pdf_title TEXT,
    quality_counts_json TEXT NOT NULL DEFAULT '{}',
    pageprep_version TEXT NOT NULL DEFAULT '1'
);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    doc_id TEXT NOT NULL,
    pdf_page INTEGER NOT NULL,
    printed_page TEXT,
    body TEXT NOT NULL,
    raw TEXT NOT NULL,
    header TEXT NOT NULL DEFAULT '',
    quality_flags TEXT NOT NULL DEFAULT '',
    outline_ord INTEGER,
    UNIQUE(doc_id, pdf_page)
);

CREATE INDEX IF NOT EXISTS idx_pages_doc_printed
    ON pages(doc_id, printed_page, pdf_page);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    doc_id UNINDEXED,
    pdf_page UNINDEXED,
    heading,
    body,
    section_start UNINDEXED,
    tokenize="unicode61 remove_diacritics 2 tokenchars '_.'"
);

CREATE TABLE IF NOT EXISTS outline (
    doc_id TEXT NOT NULL,
    ord INTEGER NOT NULL,
    level INTEGER NOT NULL,
    number TEXT NOT NULL DEFAULT '',
    tag TEXT,
    title TEXT NOT NULL,
    page_start INTEGER NOT NULL,
    page_end INTEGER NOT NULL,
    end_exact INTEGER NOT NULL DEFAULT 0,
    parent_ord INTEGER,
    root_ord INTEGER,
    PRIMARY KEY(doc_id, ord)
);

CREATE TABLE IF NOT EXISTS symbols (
    symbol TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    pdf_page INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'ident',
    PRIMARY KEY(symbol, doc_id, pdf_page)
);

CREATE INDEX IF NOT EXISTS idx_symbols_symbol
    ON symbols(symbol COLLATE NOCASE, doc_id, pdf_page);

CREATE INDEX IF NOT EXISTS idx_symbols_doc_page
    ON symbols(doc_id, pdf_page);

CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    doc_id TEXT,
    pdf_page INTEGER,
    payload_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'manifest' CHECK(origin IN ('caption', 'manifest'))
);

CREATE INDEX IF NOT EXISTS idx_records_kind_key
    ON records(kind, key COLLATE NOCASE);

CREATE INDEX IF NOT EXISTS idx_records_key
    ON records(key COLLATE NOCASE);

CREATE INDEX IF NOT EXISTS idx_records_doc_origin
    ON records(doc_id, origin);

CREATE TABLE IF NOT EXISTS examples (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    path TEXT,
    body TEXT NOT NULL DEFAULT ''
);
"""


def init_schema(con: sqlite3.Connection, *, build_id: str | None = None) -> None:
    """Create all v0.1 databook-mcp tables, indexes, and FTS5 virtual table."""
    con.executescript(SCHEMA_DDL)
    resolved_build_id = build_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    con.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
        ("schema_version", SCHEMA_VERSION),
    )
    con.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
        ("build_id", resolved_build_id),
    )
    con.commit()
