#!/usr/bin/env python3
"""10-second synthetic end-to-end demo for databook-mcp.

Generates fictional MCU PDF manuals in a temporary directory, builds a local
SQLite/FTS5 index with `databook build`, queries it through `DatabookServer`,
and deletes all temporary files on exit.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import time
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

# Allow running directly from a fresh clone, even in isolated mode (`python -I -B`).
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from databook_mcp import cli
from databook_mcp.server import DatabookServer


@dataclass(frozen=True)
class _PageSpec:
    lines: Sequence[str] = ()
    header: str | None = None
    footer: str | None = None
    rotation: int = 0
    font_size: int = 10


@dataclass(frozen=True)
class _BookmarkSpec:
    level: int
    title: str
    page_index: int


@dataclass(frozen=True)
class _PdfSpec:
    pages: Sequence[_PageSpec]
    bookmarks: Sequence[_BookmarkSpec] = field(default_factory=tuple)
    title: str | None = None


def _pdf_escape(text: str) -> str:
    safe = text.encode("ascii", errors="replace").decode("ascii")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_content_stream(page_spec: _PageSpec) -> bytes:
    cmds: list[str] = []
    fs = int(page_spec.font_size)
    if page_spec.header:
        cmds.append(f"BT /F1 {fs} Tf 50 756 Td ({_pdf_escape(page_spec.header)}) Tj ET")

    y = 716
    line_step = max(14, fs + 5)
    for line in page_spec.lines:
        if line:
            cmds.append(f"BT /F1 {fs} Tf 50 {y} Td ({_pdf_escape(line)}) Tj ET")
        y -= line_step

    if page_spec.footer:
        cmds.append(f"BT /F1 {fs} Tf 50 54 Td ({_pdf_escape(page_spec.footer)}) Tj ET")
    return "\n".join(cmds).encode("ascii")


def _write_synthetic_pdf(dest: Path, spec: _PdfSpec) -> Path:
    try:
        import pypdf
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject
    except ImportError as exc:
        raise ImportError(
            'Generating synthetic PDFs requires the optional build extra: '
            'pip install "databook-mcp[build]"'
        ) from exc

    dest.parent.mkdir(parents=True, exist_ok=True)
    writer = pypdf.PdfWriter()
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Courier"),
        }
    )
    font_ref = writer._add_object(font_dict)

    for page_spec in spec.pages:
        page = writer.add_blank_page(width=612, height=792)
        if page_spec.rotation % 360 != 0:
            page[NameObject("/Rotate")] = NumberObject(int(page_spec.rotation) % 360)
        stream_bytes = _build_content_stream(page_spec)
        if stream_bytes:
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
            )
            stream = DecodedStreamObject()
            stream.set_data(stream_bytes)
            page[NameObject("/Contents")] = writer._add_object(stream)

    if spec.bookmarks:
        parent_stack: list[tuple[int, object]] = []
        for bm in spec.bookmarks:
            level = max(1, int(bm.level))
            while parent_stack and parent_stack[-1][0] >= level:
                parent_stack.pop()
            parent = parent_stack[-1][1] if parent_stack else None
            node = writer.add_outline_item(bm.title, int(bm.page_index), parent=parent)
            parent_stack.append((level, node))

    if spec.title:
        writer.add_metadata({"/Title": spec.title})

    with dest.open("wb") as fh:
        writer.write(fh)
    return dest


def _create_fictional_manuals(manuals_dir: Path) -> None:
    running_header = "Fictional MCU Technical Reference Manual"
    rm_spec = _PdfSpec(
        title="DEMO32 Fictional MCU Reference Manual",
        pages=[
            _PageSpec(
                header=running_header,
                lines=[
                    "1 Overview",
                    "The fictional DEMO32 microcontroller integrates GPIO and timer peripherals.",
                    "Peripheral clocks remain gated after reset until enabled by firmware.",
                ],
                footer="Page 2-1",
            ),
            _PageSpec(
                header=running_header,
                lines=[
                    "2 GPIO",
                    "Each general-purpose I/O port provides 16 configurable pins.",
                    "Output stages support push-pull and open-drain configurations.",
                ],
                footer="Page 2-2",
            ),
            _PageSpec(
                header=running_header,
                lines=[
                    "2.1 GPIO Registers",
                    "Configure GPIOA_MODER bits [1:0] to select input, output, or alternate mode.",
                    "Table 2-1: GPIO Register Summary",
                    "GPIOA_MODER  offset 0x0000  reset 0x00000000  Port A mode control",
                    "GPIOA_ODR    offset 0x0014  reset 0x00000000  Port A output data",
                ],
                footer="Page 2-3",
            ),
            _PageSpec(
                header=running_header,
                lines=[
                    "3 Timers",
                    "Set TIM1_CR1.CEN to 1 after loading TIM1_ARR to start the 16-bit counter.",
                    "Clear TIM1_CR1.CEN before modifying TIM1_PSC to avoid glitch pulses.",
                    "Refer to errata item ERR_TIM_01 for prescaler reload sequencing.",
                ],
                footer="Page 2-4",
            ),
            _PageSpec(
                header=running_header,
                lines=[
                    "4 Clock Control",
                    "Select the system clock source in RCC_CFGR.SW after PLL lock is asserted.",
                    "Confirm peripheral bus dividers before enabling high-speed timer domains.",
                ],
                footer="Page 2-5",
            ),
        ],
        bookmarks=[
            _BookmarkSpec(level=1, title="1 Overview", page_index=0),
            _BookmarkSpec(level=1, title="2 GPIO", page_index=1),
            _BookmarkSpec(level=2, title="2.1 GPIO Registers", page_index=2),
            _BookmarkSpec(level=1, title="3 Timers", page_index=3),
            _BookmarkSpec(level=1, title="4 Clock Control", page_index=4),
        ],
    )

    errata_spec = _PdfSpec(
        title="DEMO32 Fictional MCU Errata Sheet",
        pages=[
            _PageSpec(
                lines=[
                    "DEMO32 Errata Sheet - Rev 1.0",
                    "ERR_TIM_01: Prescaler update while timer counter is active",
                    "Description: Writing TIM1_PSC while TIM1_CR1.CEN is set delays reload by one cycle.",
                    "Workaround: Clear TIM1_CR1.CEN before updating TIM1_PSC, then re-enable the counter.",
                ],
                footer="Page E-1",
            ),
            _PageSpec(
                lines=[
                    "ERR_GPIO_02: Open-drain rise time with high capacitive load",
                    "Description: External load above 50 pF increases rise time on GPIOA_MODER outputs.",
                    "Workaround: Use a 4.7 kOhm pull-up resistor when toggling above 10 MHz.",
                ],
                footer="Page E-2",
            ),
        ],
    )

    pinout_spec = _PdfSpec(
        title="DEMO32 Fictional MCU Datasheet Pinout",
        pages=[
            _PageSpec(
                lines=["DEMO32 QFP64 pinout"],
                footer="Page D-1",
                rotation=90,
            ),
        ],
    )

    _write_synthetic_pdf(manuals_dir / "demo32_reference_manual.pdf", rm_spec)
    _write_synthetic_pdf(manuals_dir / "demo32_errata_sheet.pdf", errata_spec)
    _write_synthetic_pdf(manuals_dir / "demo32_datasheet_pinout.pdf", pinout_spec)


def main() -> int:
    print("=== databook-mcp Synthetic Fictional MCU Demo (No Real Hardware Data) ===")
    t0 = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="databook_demo_") as tmp:
        root = Path(tmp)
        manuals_dir = root / "manuals"
        index_dir = root / "index"

        try:
            _create_fictional_manuals(manuals_dir)
        except ImportError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["build", "--source", str(manuals_dir), "--out", str(index_dir)])
        if rc != 0:
            print(f"error: databook build failed with exit code {rc}", file=sys.stderr)
            return rc

        build_summary = json.loads(buf.getvalue())
        elapsed = time.perf_counter() - t0
        extractors = ", ".join(
            f"{name}({cnt})" for name, cnt in sorted(build_summary["extractor_counts"].items())
        )
        rec_label = "caption record" if build_summary["records"] == 1 else "caption records"
        print(
            f"\n[build] Indexed {build_summary['docs']} fictional PDFs "
            f"({build_summary['pages']} pages, {build_summary['symbols']} symbols, "
            f"{build_summary['records']} {rec_label}) via {extractors} in {elapsed:.2f}s"
        )

        with DatabookServer(index_dir) as server:
            print(f"[tools] Active MCP tools: {', '.join(server.list_tool_names())}")

            # 1. docs
            docs_res = server.call_tool("docs", {})
            print(f"\n[1/5] docs -> {docs_res['total_docs']} documents, {docs_res['total_indexed_pages']} pages:")
            for doc in docs_res["documents"]:
                flags_str = (
                    f", quality_flags={doc['quality_flag_counts']}"
                    if doc["quality_flag_counts"]
                    else ""
                )
                print(
                    f"  - {doc['doc_id']} (role={doc['role']}, pages={doc['page_count']}, "
                    f"outline={doc['has_outline']}{flags_str})"
                )

            # 2. outline
            outline_res = server.call_tool("outline", {"doc_id": "demo32_reference_manual"})
            print(f"\n[2/5] outline(doc_id='demo32_reference_manual') -> {outline_res['count']} entries:")
            for entry in outline_res["entries"]:
                indent = "  " * entry["level"]
                page_span = (
                    f"p.{entry['page_start']}"
                    if entry["page_start"] == entry["page_end"]
                    else f"p.{entry['page_start']}-{entry['page_end']}"
                )
                print(f"{indent}- {entry['number']} {entry['title']} ({page_span})")

            # 3. search (exact dotted + underscore symbol across all docs)
            search_res = server.call_tool("search", {"query": "TIM1_CR1.CEN"})
            print(
                f"\n[3/5] search(query='TIM1_CR1.CEN') -> {search_res['count']} hits "
                f"(fts={search_res['fts_expression']}):"
            )
            for hit in search_res["hits"]:
                print(
                    f"  - {hit['doc_id']} pdf_page={hit['pdf_page']} "
                    f"printed_page={hit['printed_page']!r} [{hit['match_source']}]"
                )
                snippet = " ".join(hit["snippet"].split())
                print(f"    snippet: {snippet}")

            # 4. page (by printed_page + quality-flagged rotated/low_chars page)
            page_res = server.call_tool(
                "page",
                {"doc_id": "demo32_reference_manual", "printed_page": "2-3"},
            )
            print(
                f"\n[4/5] page(doc_id='demo32_reference_manual', printed_page='2-3') -> "
                f"pdf_page={page_res['pdf_page']}, printed_page={page_res['printed_page']!r}, "
                f"header={page_res['header']!r}, quality_flags={page_res['quality_flags']}"
            )
            for line in page_res["text"].splitlines():
                print(f"  | {line}")

            flagged_res = server.call_tool(
                "page",
                {"doc_id": "demo32_datasheet_pinout", "pdf_page": 1},
            )
            print(
                f"  [quality warning check] {flagged_res['doc_id']} pdf_page={flagged_res['pdf_page']} "
                f"printed_page={flagged_res['printed_page']!r} "
                f"quality_flags={flagged_res['quality_flags']} "
                f"has_quality_warnings={flagged_res['has_quality_warnings']}"
            )

            # 5. lookup (auto-extracted table caption)
            lookup_res = server.call_tool("lookup", {"key": "Table 2-1"})
            print(
                f"\n[5/5] lookup(key='Table 2-1') -> "
                f"{lookup_res['record_count']} record(s), {lookup_res['symbol_count']} symbol(s):"
            )
            for rec in lookup_res["records"]:
                print(
                    f"  - [{rec['kind']}] {rec['key']} -> {rec['doc_id']} "
                    f"pdf_page={rec['pdf_page']} title={rec['payload'].get('title')!r}"
                )

    print("\nTemporary synthetic PDFs and SQLite index cleaned up.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
