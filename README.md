# databook-mcp

Page-cited full-text, symbol, and outline MCP server for long hardware datasheets and technical manuals, backed by local SQLite FTS5.

[![CI](https://github.com/seh8717/databook-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/seh8717/databook-mcp/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Serving: stdlib only (optional build extra)](https://img.shields.io/badge/Serving-stdlib%20only%20%28optional%20build%20extra%29-2ea44f.svg)](pyproject.toml)

![databook-mcp real manuals demo](docs/demo.svg)

*Rendered from [`docs/demo.txt`](docs/demo.txt), trimmed from real CLI output on two public manuals; manual text and extra fields are omitted with `...` here and shown locally when you run the commands.*

## On Real Manuals

Measured on **2 public manuals (4,962 pages)**: the Raspberry Pi [RP2350 Datasheet](https://datasheets.raspberrypi.com/rp2350/rp2350-datasheet.pdf) (Release 9, 1,371 pages) and the Texas Instruments [TMS320F28003x Real-Time Microcontrollers Technical Reference Manual](https://www.ti.com/lit/pdf/spruiw9) (`SPRUIW9C`, Rev. March 2024, 3,591 pages). On one Windows PC, building the SQLite/FTS5 index took **about 15 to 20 seconds** (41,832 symbols, 7,957 captions/records) and detected `printed_page` labels on **1,369 of 1,371** RP2350 pages and **3,588 of 3,591** TMS320F28003x pages.

After [installing `databook-mcp[build]`](#quickstart), download both manuals locally, build the index, and run two lookups:

```sh
mkdir -p manuals
curl -fsSL -o manuals/rp2350-datasheet.pdf https://datasheets.raspberrypi.com/rp2350/rp2350-datasheet.pdf
curl -fsSL -o manuals/spruiw9.pdf https://www.ti.com/lit/pdf/spruiw9

databook build --source ./manuals --out ./.databook
databook call search query=COMPHYS --index ./.databook
databook call page doc_id=rp2350-datasheet printed_page=1358 --index ./.databook
```

- `COMPHYS` hits `spruiw9` section `18.8.2 CMPSS_REGS Registers` (`pdf_page=2061`, `printed_page="2061"`).
- `printed_page=1358` in `rp2350-datasheet` resolves to `pdf_page=1359`, where errata `RP2350-E8` and `RP2350-E9` begin.

## Why `databook-mcp`?

- **Local SQLite FTS5, stdlib-only serving**: Index 2,000–6,000+ page manuals once and serve read-only over stdio MCP with only the Python 3.11+ stdlib—no embeddings, vector DB, or daemon.
- **Exact register and bitfield tokenization**: An exact `symbols` table plus FTS5 `tokenchars '_.'` keeps identifiers like `GPIO0_CTRL` and `TIM1_CR1.CEN` intact across manuals, datasheets, and errata in one query.
- **Separate physical and printed page numbers**: Every hit and page read returns 1-based `pdf_page` alongside detected `printed_page` labels (`1358`, `iv`, `2-4`, `E-1`), or `null` when undetermined. Explicit `Page N` labels on the first or last line work in documents of any length; numbers embedded in other header or footer text need 16 or more pages with consistent numbering. On a page without its own header or footer, a body number near a page edge that happens to match that numbering can be taken as the label.
- **Degraded pages are flagged, not hidden**: Empty, low-text, rotated, or multi-column suspect pages carry explicit `quality_flags` (`empty`, `low_chars`, `rotated`, `two_column_suspect`), under Apache-2.0 with permissive optional extractors (`pypdfium2`, `pypdf`).

**Ask your agent:** *"On the TMS320F28003x, what does the value 3 in `COMPHYSCTL.COMPHYS` select? Cite both `pdf_page` and `printed_page`."*

## Quickstart

Install directly from the GitHub release tag (add `[build]` on machines that index PDFs; omit it on serving-only machines for zero third-party runtime dependencies):

```sh
# Build + serve (installs optional pypdfium2 and pypdf extractors)
uv tool install "databook-mcp[build] @ git+https://github.com/seh8717/databook-mcp.git@v0.1.1"
# or with pip:
python -m pip install "databook-mcp[build] @ git+https://github.com/seh8717/databook-mcp.git@v0.1.1"

# Serve-only (Python 3.11+ stdlib only, zero third-party runtime dependencies)
python -m pip install "databook-mcp @ git+https://github.com/seh8717/databook-mcp.git@v0.1.1"
```

Build an index from your own local PDFs, inspect it, and start the stdio MCP server:

```sh
databook build --source ./manuals --out ./.databook
databook status --index ./.databook
databook serve --index ./.databook
```

## How It Compares

| Dimension | Vector-RAG PDF MCPs | On-the-fly PDF Reader MCPs | **`databook-mcp`** |
| --- | --- | --- | --- |
| **Runtime dependencies** | Heavy (embedding model + vector DB / daemon) | PDF parser loaded at query time | **0 serving deps** (Python 3.11+ stdlib `sqlite3` + FTS5; optional `[build]` extra) |
| **Exact identifiers (`GPIO0_CTRL`, `CTRL.CHAIN_TO`)** | Frequently split or blurred by semantic retrieval | Linear scan / ad-hoc regex per call | **Exact `symbols` table + FTS5 `tokenchars '_.'`** across all docs |
| **Page provenance** | Chunk IDs; physical vs printed labels conflated | Usually physical page index only | **Separate 1-based `pdf_page` and detected `printed_page`** (`null` if undetermined) |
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

Every registered tool declares `annotations.readOnlyHint: true`, enforces `additionalProperties: false`, and rejects NUL bytes or unpaired surrogates. Startup asserts all four core tools are present.

### Core tools (always registered)

| Tool | Arguments | Behavior & return shape |
| --- | --- | --- |
| `docs` | `role?` | Lists indexed `doc_id`s, roles, `page_count`, `indexed_pages`, `has_outline`, `flagged_pages`, and `quality_flag_counts`. |
| `outline` | `doc_id?`, `max_level?` (`>= 1`), `query?`, `offset?` (`>= 0`, default `0`), `limit?` (`1–500`, default `100`) | Browses chapter/section hierarchy with physical 1-based inclusive `page_start`..`page_end` ranges and `end_exact` flags. |
| `search` | **`query`**, `doc_id?`, `offset?` (`>= 0`, default `0`), `limit?` (`1–100`, default `20`) | Searches across **all** indexed documents by default (filter with `doc_id` when needed). Combines exact `symbols` hits with FTS5 BM25 ranking (`match_source`: `symbol`, `fts`, or `symbol+fts`). |
| `page` | **`doc_id`**, `pdf_page?` (`>= 1`) **XOR** `printed_page?`, `offset?` (`>= 0`, default `0`), `max_chars?` (`200–100000`, default `16000`), `raw?` (default `false`) | Reads page text (`text` for single match, `matches[]` when a `printed_page` matches multiple physical pages) windowed by `offset`/`max_chars`, returning `total_chars`, `truncated`, `next_offset` (when truncated), `pdf_page`, `printed_page` (`null` if undetermined), stripped `header`, and `quality_flags`. |

### Conditional tools (registered only when populated)

| Tool | Activation condition | Arguments | Behavior & return shape |
| --- | --- | --- | --- |
| `lookup` | `records` or `symbols` table has rows | **`key`**, `kind?`, `doc_id?`, `offset?` (`>= 0`, default `0`), `limit?` (`1–100`, default `20`) | Queries auto-extracted `Table`/`Figure` captions, manifest `records`, and exact/partial `symbols` matches. |
| `examples` | `examples` table has rows | `id?`, `query?`, `include_body?` (default `false`), `offset?` (`>= 0`, default `0`), `limit?` (`1–100`, default `20`) | Lists, searches, or reads indexed reference examples. List/search queries omit `body` and return `body_chars` unless `id` or `include_body=true` is passed. `examples[].path` is display-only (the server never reads files from disk). |

## Manifest, Incremental Build, Lock Safety, and Hot-Reload

```sh
# Directory build (use --manifest for per-document metadata, records, and examples)
databook build --source /path/to/manuals --out /path/to/index_dir \
  [--extractor auto|pypdfium2|pypdf] [--manifest /path/to/manifest.json] \
  [--no-incremental] [--allow-shrink] [--keep 2] [--force-unlock]

# Single-PDF build (accepts single-PDF metadata overrides only)
databook build --source /path/to/manual.pdf --out /path/to/index_dir \
  [--doc-id ID] [--title TITLE] [--role ROLE] [--revision REV]
```

- **Extractor & flags**: `--extractor auto` (default) prefers `pypdfium2` and falls back to `pypdf`. `--doc-id`, `--title`, `--role`, and `--revision` apply only to single-PDF builds; multi-PDF builds use `--manifest`.
- **Manifest (`--manifest`)**: `docs[].file` accepts paths relative to `--source` or unique basenames; nested PDFs get deterministic path-derived `doc_id`s unless pinned. `records[]` requires `kind`, `key`, a known `doc_id`, and a 1-based `pdf_page`. `examples[]` (`id`, `title`, optional `summary`, display-only `path`, `body`) populates `examples`. Both `records` and `examples` are replaced on every build.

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

- **Incremental build, lock safety & atomic swap**: Acquires `.build.lock` (`pid`, `started_at`, `build_id`) in `--out`, reclaims stale locks from exited PIDs, and refuses active/unknown locks unless `--force-unlock` is passed. Unchanged documents (matching SHA-256, metadata, extractor version, and `pageprep_version`) are reused; builds promote atomically via `CURRENT` and prune beyond `--keep` (default `2`).
- **Zero-downtime hot-reload**: `databook serve` picks up a new `CURRENT` snapshot on the next request without restarting, emits `notifications/tools/list_changed` when conditional tools change, and stays on the last valid snapshot if `CURRENT` is invalid.
- **Shrink guard & schema version (`3`)**: A >5% total page drop vs `CURRENT` aborts activation (exit code `2`) unless `--allow-shrink` is passed. To rebuild an incompatible or damaged index in place, pass `--no-incremental --allow-shrink`.

## Capability Contract & Honest Limitations (v0.1)

### Runtime guarantees
- **Strict read-only, offline serving**: Opens SQLite via `file:...?mode=ro` with `PRAGMA query_only = ON` and imports zero networking modules.
- **Dual-framing stdio MCP (JSON-RPC 2.0)**: Uses newline-delimited JSON by default and auto-switches to `Content-Length` framing on headered messages (16 MiB limit, surrogate-safe UTF-8). `stdout` carries protocol frames only; diagnostics go to `stderr`.
- **Bounded responses**: Page reads paginate via `offset`/`max_chars` and hot-reload `CURRENT` at request boundaries.

### Intentionally NOT done in v0.1
- **No OCR for scanned PDFs**: Image-only pages are flagged (`empty` / `low_chars`) rather than passed through OCR.
- **No heuristic multi-column reflow**: In `pypdfium2` extraction, wide horizontal gaps (`>= 36 pt` on a shared baseline) are preserved as spaces without reordering reading order; suspected multi-column pages are flagged `two_column_suspect`.
- **No graphical bitfield or timing-diagram reconstruction**: Vector/raster figures are not converted into synthetic register definitions.
- **No speculative register address calculation**: Base addresses, offsets, and bit ranges are returned only as present in indexed text or explicit manifest records.

## Offline Synthetic Demo

To inspect full extracted text output without downloading external PDFs, run the self-contained fictional MCU demo from a clone:

```sh
git clone https://github.com/seh8717/databook-mcp.git
cd databook-mcp
python -m pip install -e ".[build]"
python -I -B examples/demo_synthetic.py
```

<details>
<summary>Sample synthetic demo output (full text)</summary>

```text
[build] Indexed 3 fictional PDFs (8 pages, 16 symbols, 1 caption record) via pypdfium2(3) in 0.60s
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
```

</details>

## Development & Tests

```sh
# Core serving and page-processing tests (Python 3.11+ stdlib + SQLite FTS5)
python -I -B -m unittest discover -s tests -p "test_core_v01.py" -v

# Full suite including PDF build, scaling, and demo smoke tests (requires [build] extra)
python -I -B -m unittest discover -s tests -v
```

### Regenerating the demo image

After updating `docs/demo.txt` from trimmed real CLI output (with manual text omitted), re-render `docs/demo.svg` with:

```sh
python -I -B tools/render_terminal_svg.py docs/demo.txt docs/demo.svg --title "databook-mcp - real manuals demo" --max-cols 112
```

## Lawful Local Use Notice

Index only local PDFs you are authorized to possess and use. This repository ships code only—zero vendor PDFs and zero pre-built vendor indices. Product names and trademarks belong to their respective owners; this project is not affiliated with or endorsed by Raspberry Pi Ltd or Texas Instruments.

## License

Apache License, Version 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
