# databook-mcp

Page-cited full-text, symbol, and outline MCP server for long hardware datasheets and technical manuals, backed by local SQLite FTS5.

[![CI](https://github.com/seh8717/databook-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/seh8717/databook-mcp/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Serving: stdlib only (optional build extra)](https://img.shields.io/badge/Serving-stdlib%20only%20%28optional%20build%20extra%29-2ea44f.svg)](pyproject.toml)

## Why `databook-mcp`?

- **Page-cited answers without a vector database**: Index 2,000–6,000+ page reference manuals once into SQLite FTS5 and serve read-only over stdio MCP using only the Python 3.11+ standard library—no embeddings, no vector DB, and no daemon.
- **Register and bitfield names stay searchable**: An exact `symbols` table plus FTS5 `tokenchars '_.'` keeps identifiers like `TIM1_CR1.CEN` and `GPIOA_MODER` intact across reference manuals, datasheets, and errata sheets in one query.
- **Separate physical and printed page numbers**: Every search hit and page read returns both 1-based `pdf_page` and document-printed `printed_page` labels (such as `2-4` or `E-1`), so citations stay verifiable.
- **Degraded pages are flagged, not hidden**: Empty, low-text, rotated, or multi-column suspect pages carry explicit `quality_flags` (`empty`, `low_chars`, `rotated`, `two_column_suspect`), with an Apache-2.0 core and optional permissive PDF extractors (`pypdfium2`, `pypdf`).

**Ask your agent:** *"What happens if I write `TIM1_PSC` while `TIM1_CR1.CEN` is set? Cite both `pdf_page` and `printed_page`."*

## Quickstart

Install directly from the GitHub release tag (add `[build]` on machines that index PDFs; omit it on serving-only machines for zero third-party runtime dependencies):

```sh
# Build + serve (installs optional pypdfium2 and pypdf extractors)
uv tool install "databook-mcp[build] @ git+https://github.com/seh8717/databook-mcp.git@v0.1.0"
# or with pip:
python -m pip install "databook-mcp[build] @ git+https://github.com/seh8717/databook-mcp.git@v0.1.0"

# Serve-only (Python 3.11+ stdlib only, zero third-party runtime dependencies)
python -m pip install "databook-mcp @ git+https://github.com/seh8717/databook-mcp.git@v0.1.0"
```

Build an index from local PDFs, inspect it, and query or serve it:

```sh
databook build --source ./manuals --out ./.databook
databook status --index ./.databook
databook call search query=TIM1_CR1.CEN --index ./.databook
databook serve --index ./.databook
```

Or try the self-contained synthetic demo from a clone (no real vendor PDFs needed):

```sh
git clone https://github.com/seh8717/databook-mcp.git
cd databook-mcp
python -m pip install -e ".[build]"
python -I -B examples/demo_synthetic.py
```

## Example Output

From `python -I -B examples/demo_synthetic.py` (trimmed to build, `search`, and `page`):

```text
[build] Indexed 3 fictional PDFs (8 pages, 16 symbols, 1 caption record) via pypdfium2(3) in 0.60s
[tools] Active MCP tools: docs, outline, search, page, lookup

[3/5] search(query='TIM1_CR1.CEN') -> 2 hits (fts="TIM1_CR1.CEN"):
  - demo32_reference_manual pdf_page=4 printed_page='2-4' [symbol+fts]
    snippet: 3 Timers Set TIM1_CR1.CEN to 1 after loading TIM1_ARR to start the 16-bit counter. Clear TIM1_CR1.CEN before modifying TIM1_PSC to avoid glitch p...
  - demo32_errata_sheet pdf_page=1 printed_page='E-1' [symbol+fts]
    snippet: ...2 Errata Sheet - Rev 1.0 ERR_TIM_01: Prescaler update while timer counter is active Description: Writing TIM1_PSC while TIM1_CR1.CEN is set delays reload by one cycle. Workaround: Clear TIM1_CR1.CEN before updating TIM1_PSC, then re-enable the counter.

[4/5] page(doc_id='demo32_reference_manual', printed_page='2-3') -> pdf_page=3, printed_page='2-3', header='Fictional MCU Technical Reference Manual', quality_flags=[]
  | 2.1 GPIO Registers
  | Configure GPIOA_MODER bits [1:0] to select input, output, or alternate mode.
  | Table 2-1: GPIO Register Summary
  | GPIOA_MODER offset 0x0000 reset 0x00000000 Port A mode control
  | GPIOA_ODR offset 0x0014 reset 0x00000000 Port A output data
  [quality warning check] demo32_datasheet_pinout pdf_page=1 printed_page='D-1' quality_flags=['low_chars', 'rotated'] has_quality_warnings=True
```

> **Coordinate note:** `outline` spans like `(p.2-3)` are physical 1-based `pdf_page` ranges, whereas `page(..., printed_page='2-3')` resolves the document's printed chapter-page label (physical `pdf_page=3`).

<details>
<summary>Full synthetic demo output</summary>

```text
=== databook-mcp Synthetic Fictional MCU Demo (No Real Hardware Data) ===

[build] Indexed 3 fictional PDFs (8 pages, 16 symbols, 1 caption record) via pypdfium2(3) in 0.60s
[tools] Active MCP tools: docs, outline, search, page, lookup

[1/5] docs -> 3 documents, 8 pages:
  - demo32_datasheet_pinout (role=datasheet, pages=1, outline=False, quality_flags={'low_chars': 1, 'rotated': 1})
  - demo32_errata_sheet (role=errata, pages=2, outline=False)
  - demo32_reference_manual (role=manual, pages=5, outline=True)

[2/5] outline(doc_id='demo32_reference_manual') -> 5 entries:
  - 1 Overview (p.1)
  - 2 GPIO (p.2-3)
    - 2.1 GPIO Registers (p.3)
  - 3 Timers (p.4)
  - 4 Clock Control (p.5)

[3/5] search(query='TIM1_CR1.CEN') -> 2 hits (fts="TIM1_CR1.CEN"):
  - demo32_reference_manual pdf_page=4 printed_page='2-4' [symbol+fts]
    snippet: 3 Timers Set TIM1_CR1.CEN to 1 after loading TIM1_ARR to start the 16-bit counter. Clear TIM1_CR1.CEN before modifying TIM1_PSC to avoid glitch p...
  - demo32_errata_sheet pdf_page=1 printed_page='E-1' [symbol+fts]
    snippet: ...2 Errata Sheet - Rev 1.0 ERR_TIM_01: Prescaler update while timer counter is active Description: Writing TIM1_PSC while TIM1_CR1.CEN is set delays reload by one cycle. Workaround: Clear TIM1_CR1.CEN before updating TIM1_PSC, then re-enable the counter.

[4/5] page(doc_id='demo32_reference_manual', printed_page='2-3') -> pdf_page=3, printed_page='2-3', header='Fictional MCU Technical Reference Manual', quality_flags=[]
  | 2.1 GPIO Registers
  | Configure GPIOA_MODER bits [1:0] to select input, output, or alternate mode.
  | Table 2-1: GPIO Register Summary
  | GPIOA_MODER offset 0x0000 reset 0x00000000 Port A mode control
  | GPIOA_ODR offset 0x0014 reset 0x00000000 Port A output data
  [quality warning check] demo32_datasheet_pinout pdf_page=1 printed_page='D-1' quality_flags=['low_chars', 'rotated'] has_quality_warnings=True

[5/5] lookup(key='Table 2-1') -> 1 record(s), 0 symbol(s):
  - [table] Table 2-1 -> demo32_reference_manual pdf_page=3 title='GPIO Register Summary'

Temporary synthetic PDFs and SQLite index cleaned up.
```

</details>

## How It Compares

| Dimension | Vector-RAG PDF MCPs | On-the-fly PDF Reader MCPs | **`databook-mcp`** |
| --- | --- | --- | --- |
| **Runtime dependencies** | Heavy (embedding model + vector DB / daemon) | PDF parser loaded at query time | **0 serving deps** (Python 3.11+ stdlib `sqlite3` + FTS5; optional `[build]` extra for PDF extraction) |
| **Exact identifiers (`GPIOA_MODER`, `CTRL0.EN_BIT`)** | Frequently split or blurred by semantic retrieval | Linear scan / ad-hoc regex per call | **Exact `symbols` table + FTS5 `tokenchars '_.'`** across all docs |
| **Page provenance** | Chunk IDs; physical vs printed labels conflated | Usually physical page index only | **Separate 1-based `pdf_page` and `printed_page`** on every hit/page |
| **Degraded pages** | Silently dropped or embedded as garbled text | Rarely flagged | **Explicit `quality_flags`** (`empty`, `low_chars`, `rotated`, `two_column_suspect`) |
| **License chain** | Mixed ML & database stacks | Frequently relies on AGPL-licensed PDF libraries | **Apache-2.0**; optional build backends restricted to permissive `pypdfium2` and `pypdf` |

## MCP Client Configuration

`DATABOOK_INDEX=/path/to/.databook` replaces `--index` for `serve`, `status`, `tools`, and `call` (`build` always requires `--out`).

- **Claude Code CLI:**
  ```sh
  claude mcp add databook -- databook serve --index /path/to/.databook
  ```
- **Claude Code (`.mcp.json`) / Cursor (`.cursor/mcp.json`):** *(On Windows, use e.g. `"C:/Manuals/.databook"`.)*
  ```json
  {
    "mcpServers": {
      "databook": {
        "command": "databook",
        "args": ["serve", "--index", "/path/to/.databook"]
      }
    }
  }
  ```
- **Codex (`~/.codex/config.toml`):**
  ```toml
  [mcp_servers.databook]
  command = "databook"
  args = ["serve", "--index", "/path/to/.databook"]
  ```
- **Uninstalled stdlib-only checkout (zero install):** run `PYTHONPATH=/path/to/databook-mcp/src python -m databook_mcp serve --index ./.databook` (or set `"command": "python"`, `"args": ["-m", "databook_mcp", "serve", "--index", "./.databook"]`, `"env": {"PYTHONPATH": "/path/to/databook-mcp/src"}` in `.mcp.json`).

## Tool Surface (4 Core + 2 Conditional)

Every registered tool declares `annotations.readOnlyHint: true`, enforces `additionalProperties: false` (unknown keys fail with a validation error), and rejects NUL bytes or unpaired surrogates. Startup asserts all four core tools are present.

### Core tools (always registered)

| Tool | Arguments | Behavior & return shape |
| --- | --- | --- |
| `docs` | `role?` | Lists indexed `doc_id`s, roles, `page_count`, `indexed_pages`, `has_outline`, `flagged_pages`, and `quality_flag_counts`. |
| `outline` | `doc_id?`, `max_level?` (`>= 1`), `query?`, `offset?` (`>= 0`, default `0`), `limit?` (`1–500`, default `100`) | Browses chapter/section hierarchy with physical 1-based inclusive `page_start`..`page_end` ranges and `end_exact` flags. |
| `search` | **`query`**, `doc_id?`, `offset?` (`>= 0`, default `0`), `limit?` (`1–100`, default `20`) | Searches across **all** indexed documents by default (filter with `doc_id` when needed). Combines exact `symbols` hits with FTS5 BM25 ranking (`match_source`: `symbol`, `fts`, or `symbol+fts`). |
| `page` | **`doc_id`**, `pdf_page?` (`>= 1`) **XOR** `printed_page?`, `offset?` (`>= 0`, default `0`), `max_chars?` (`200–100000`, default `16000`), `raw?` (default `false`) | Reads page text (`text` for single match, `matches[]` when a `printed_page` matches multiple physical pages) windowed by `offset`/`max_chars`, returning `total_chars`, `truncated`, and `next_offset` (when truncated), plus `pdf_page`, `printed_page`, stripped `header`, and `quality_flags`. |

### Conditional tools (registered only when populated)

| Tool | Activation condition | Arguments | Behavior & return shape |
| --- | --- | --- | --- |
| `lookup` | `records` or `symbols` table has rows | **`key`**, `kind?`, `doc_id?`, `offset?` (`>= 0`, default `0`), `limit?` (`1–100`, default `20`) | Queries auto-extracted `Table`/`Figure` captions, manifest `records`, and exact/partial `symbols` matches. |
| `examples` | `examples` table has rows | `id?`, `query?`, `include_body?` (default `false`), `offset?` (`>= 0`, default `0`), `limit?` (`1–100`, default `20`) | Lists, searches, or reads indexed reference examples. List/search queries omit `body` and return `body_chars` unless `id` or `include_body=true` is passed. `examples[].path` is a display-only relative path string (the server never reads files from disk). |

## Manifest, Incremental Build, Lock Safety, and Hot-Reload

```sh
# Directory build (use --manifest for per-document metadata, records, and examples)
databook build --source /path/to/manuals --out /path/to/index_dir \
  [--extractor auto|pypdfium2|pypdf] \
  [--manifest /path/to/manifest.json] \
  [--no-incremental] [--allow-shrink] [--keep 2] [--force-unlock]

# Single-PDF build (accepts single-PDF metadata overrides)
databook build --source /path/to/manual.pdf --out /path/to/index_dir \
  [--doc-id ID] [--title TITLE] [--role ROLE] [--revision REV]
```

- **Single-PDF flags**: `--doc-id`, `--title`, `--role`, and `--revision` are accepted only for single-PDF builds; multi-PDF directory builds require `--manifest`.
- **Extractor selection**: `--extractor auto` (default) prefers `pypdfium2` and falls back to `pypdf` when unavailable.
- **Manifest (`--manifest`)**:
  - `docs[].file` accepts paths relative to `--source` (e.g. `sub_a/spec.pdf`), or a bare filename if unique under `--source`. Nested PDFs receive deterministic path-derived `doc_id`s unless pinned via `docs[].doc_id`.
  - `records[]` requires `kind`, `key`, a known `doc_id`, and a 1-based `pdf_page` within that document's page count.
  - `examples[]` (`id`, `title`, optional `summary`, relative display-only `path`, `body`) populates the conditional `examples` tool.
  - Both manifest `records` and `examples` are replaced on every build, even when PDF pages are incrementally reused.

<details>
<summary>Example manifest.json</summary>

```json
{
  "docs": [
    {
      "file": "rm/demo32_reference_manual.pdf",
      "doc_id": "demo32_rm",
      "title": "DEMO32 Reference Manual",
      "role": "manual",
      "revision": "Rev 1.0"
    }
  ],
  "records": [
    {
      "kind": "register",
      "key": "GPIOA_MODER",
      "doc_id": "demo32_rm",
      "pdf_page": 3,
      "payload": { "offset": "0x0000", "reset": "0x00000000" }
    }
  ],
  "examples": [
    {
      "id": "gpio_output_init",
      "title": "GPIO Output Setup",
      "summary": "Configure pin 0 as push-pull output",
      "path": "examples/gpio.c",
      "body": "GPIOA_MODER |= 1U;"
    }
  ]
}
```

</details>

- **Incremental build, lock safety & atomic swap**: Acquires `.build.lock` (with `pid`, `started_at`, `build_id`) in `--out`, automatically reclaims stale locks left by exited PIDs, and refuses active/unknown locks unless `--force-unlock` is passed. Unchanged documents matching SHA-256, metadata, extractor version, and `pageprep_version` are reused; new builds promote atomically via `CURRENT` and prune older snapshots beyond `--keep` (default `2`).
- **Zero-downtime Hot-reload**: When serving an index directory, `databook serve` detects a newly promoted `CURRENT` snapshot on the next request boundary and switches without restarting. If conditional tools (`lookup`/`examples`) appear or disappear, the server emits `notifications/tools/list_changed`. If `CURRENT` becomes unreadable or invalid, the server logs once to `stderr` and keeps serving the previous valid snapshot.
- **Shrink guard & schema version (`3`)**: A total page drop exceeding 5% vs `CURRENT` aborts activation (exit code `2`) unless `--allow-shrink` is passed. Current index schema version is `3`; to replace an incompatible or damaged index in place, pass `--no-incremental --allow-shrink` together (or build into a fresh output directory).

## Capability Contract & Honest Limitations (v0.1)

### Runtime guarantees
- **Strict read-only, offline serving**: Opens SQLite strictly via `file:...?mode=ro` with `PRAGMA query_only = ON` and imports zero networking modules.
- **Dual-framing stdio MCP (JSON-RPC 2.0)**: Speaks newline-delimited JSON by default and auto-switches to `Content-Length` framing on headered messages (16 MiB frame limit, surrogate-safe UTF-8). `stdout` carries protocol frames only; diagnostics go to `stderr`.
- **Zero-downtime updates & compact pagination**: Hot-reloads `CURRENT` at request boundaries and bounds page payloads via `offset`/`max_chars`.

### Intentionally NOT done in v0.1
- **No OCR for scanned PDFs**: Image-only pages are flagged (`empty` / `low_chars`) rather than passed through OCR.
- **No heuristic multi-column reflow**: In `pypdfium2` extraction, wide horizontal gaps (`>= 36 pt` on a shared baseline) are preserved as spaces without reordering reading order, and suspected multi-column pages are flagged `two_column_suspect` rather than speculatively reflowed.
- **No graphical bitfield or timing-diagram reconstruction**: Vector/raster figures are not converted into synthetic register definitions.
- **No speculative register address calculation**: Base addresses, offsets, and bit ranges are returned only as present in indexed text or explicit manifest records.

## Development & Tests

Core serving and page-processing tests require only Python 3.11+ with SQLite FTS5:

```sh
python -I -B -m unittest discover -s tests -p "test_core_v01.py" -v
```

Full end-to-end build, scaling, and demo smoke tests require the optional `build` extra (`pypdfium2` and `pypdf`):

```sh
python -I -B -m unittest discover -s tests -v
```

## Lawful Local Use Notice

Index only local PDFs you are authorized to possess and use. This repository ships code only — zero vendor PDFs and zero pre-built vendor indices.

## License

Apache License, Version 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
