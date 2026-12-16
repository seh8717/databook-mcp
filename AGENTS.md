# AGENTS.md — databook-mcp Contributor & Agent Guide

## Architectural Invariants
1. **Stdlib-only runtime**: The MCP server (`src/databook_mcp/`) MUST depend solely on the Python 3.11+ standard library (`dependencies = []` in `pyproject.toml`). Never introduce third-party runtime dependencies, vector databases, or external daemon requirements.
2. **Permissive licensing only**: This repository is Apache-2.0. AGPL and GPL dependencies are strictly prohibited across runtime code, optional extras, build scripts, and tests. Optional build-time PDF extractors are restricted to permissively licensed packages (`pypdfium2`, `pypdf`).
3. **Copyright and fixture hygiene**: Never commit vendor-copyrighted PDFs, proprietary manuals, or derived SQLite index databases (`*.sqlite*`, `*.db`, `*-wal`, `*-shm`). Tests must generate synthetic SQLite and PDF files in temporary directories. Never store PDF fixtures in the repository or release archives.
4. **Page-pinning honesty**: Always distinguish physical 1-based `pdf_page` from document-labeled `printed_page`. Preserve and surface per-page `quality_flags` (`empty`, `rotated`, `low_chars`, etc.) without silently dropping degraded pages.
5. **Protocol strictness**: Keep `stdout` strictly reserved for JSON-RPC 2.0 responses in `databook serve`; write all diagnostics to `stderr`. Maintain dual-framing support (newline-delimited JSON by default, `Content-Length` framing when requested by the client).

## Running Tests

Core serving and page-processing tests use only Python 3.11+ with SQLite FTS5.

```sh
python -I -B -m unittest discover -s tests -p test_core_v01.py -v
```

PDF build end-to-end tests require both `pypdf` (including synthetic PDF creation) and `pypdfium2` from the optional `build` extra. Run the full suite with both available.

```sh
python -I -B -m unittest discover -s tests -v
```

Tests locate `src/` directly because isolated mode ignores `PYTHONPATH`.
