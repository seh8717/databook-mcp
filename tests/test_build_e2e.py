#!/usr/bin/env python3
"""End-to-end build pipeline and adversarial synthetic PDF tests for databook-mcp."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import os
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

_TESTS_DIR = Path(__file__).resolve().parent
_SRC_DIR = _TESTS_DIR.parent / "src"
for _p in (_SRC_DIR, _TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from databook_mcp import builder, cli
from databook_mcp.builder import build_index
from databook_mcp.extractors import extract_pdf
from databook_mcp.server import DatabookServer
from pdf_factory import (
    SyntheticBookmark,
    SyntheticPageSpec,
    SyntheticPdfSpec,
    TwoColumnRow,
    write_synthetic_pdf,
)


def _make_six_page_manual_spec() -> SyntheticPdfSpec:
    running_hdr = "Generic MCU Technical Reference"
    pages = [
        SyntheticPageSpec(
            header=running_hdr,
            lines=[
                "1 Overview",
                "This manual describes the peripheral architecture and reset sequence.",
                "NOTE: Plain uppercase words like TABLE, FIGURE, and PAGE are prose.",
            ],
            footer="Page 26-101",
        ),
        SyntheticPageSpec(
            header=running_hdr,
            lines=[
                "1 Overview",
                "1 Overview ............................ 26-101",
                "Figure 1-1 Block Diagram of Peripheral Bus",
                "Clock tree feeds all bus domains after peripheral reset sequence.",
            ],
            footer="Page 26-102",
        ),
        SyntheticPageSpec(
            header=running_hdr,
            lines=[
                "2 GPIO",
                "General purpose input output port architecture and pin multiplexing.",
                "Supports push-pull and open-drain output stages across port banks.",
            ],
            footer="Page 26-103",
        ),
        SyntheticPageSpec(
            header=running_hdr,
            lines=[
                "2.1 Registers",
                "Configure GPIOA_MODER bits to choose input, output, or alternate mode.",
                "Table 2-1: GPIO Register Summary",
                "REG0 reset value is zero after power-on reset.",
            ],
            footer="Page 26-104",
        ),
        SyntheticPageSpec(
            header=running_hdr,
            lines=[
                "Table 2-1: GPIO Register Summary (cont'd)",
                "Additional port configuration details for GPIOA_MODER output speed.",
            ],
            footer="Page 26-105",
        ),
        SyntheticPageSpec(
            header=running_hdr,
            lines=[
                "3 Timers",
                "Enable counter by setting TIM1_CR1.CEN in the timer control register.",
                "Clear ERR_ADC_01 status latch before restarting conversions.",
            ],
            footer="Page 26-106",
        ),
    ]
    bookmarks = [
        SyntheticBookmark(level=1, title="1 Overview", page_index=0),
        SyntheticBookmark(level=1, title="2 GPIO", page_index=2),
        SyntheticBookmark(level=2, title="2.1 Registers", page_index=3),
        SyntheticBookmark(level=1, title="3 Timers", page_index=5),
    ]
    return SyntheticPdfSpec(
        pages=pages,
        bookmarks=bookmarks,
        title="Generic MCU Reference Manual",
    )


def _make_adversarial_spec() -> SyntheticPdfSpec:
    two_col_rows = [
        TwoColumnRow(
            left=f"Left column specification item {i:02d} alpha",
            right=f"Right column timing value {i:02d} microsec",
        )
        for i in range(8)
    ]
    pages = [
        # Page 1: completely empty
        SyntheticPageSpec(lines=[]),
        # Page 2: low character count (~15 non-whitespace chars)
        SyntheticPageSpec(lines=["Short note 12345"]),
        # Page 3: rotated 90 degrees with normal text length
        SyntheticPageSpec(
            rotation=90,
            lines=[
                "Rotated landscape electrical ratings table header.",
                "Supply voltage range VDD_CORE nominal operating limits verified.",
            ],
        ),
        # Page 4: two-column text page
        SyntheticPageSpec(two_column_rows=two_col_rows),
    ]
    return SyntheticPdfSpec(pages=pages, bookmarks=(), title="Adversarial Layout Sample")


class DatabookBuildE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="databook_build_e2e_"))

    def tearDown(self) -> None:
        # Strict deletion (no ignore_errors) verifies no leaked SQLite/PDF handles on Windows.
        if self.tmp_dir.exists():
            shutil.rmtree(self.tmp_dir)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_01_e2e_both_backends_pypdfium2_and_pypdf(self) -> None:
        pdf_path = write_synthetic_pdf(
            self.tmp_dir / "mcu_reference_manual.pdf",
            _make_six_page_manual_spec(),
        )

        for backend in ("pypdfium2", "pypdf"):
            with self.subTest(backend=backend):
                out_dir = self.tmp_dir / f"idx_{backend}"
                rc, stdout, stderr = self._run_cli(
                    [
                        "build",
                        "--source",
                        str(pdf_path),
                        "--out",
                        str(out_dir),
                        "--extractor",
                        backend,
                        "--doc-id",
                        "mcu_rm",
                        "--revision",
                        "Rev 2.0",
                    ]
                )
                self.assertEqual(rc, 0, msg=f"stderr={stderr}")
                summary = json.loads(stdout)
                self.assertEqual(summary["docs"], 1)
                self.assertEqual(summary["pages"], 6)
                self.assertEqual(summary["parsed_docs"], 1)
                self.assertEqual(summary["reused_docs"], 0)
                self.assertEqual(summary["extractor_counts"], {backend: 1})

                with DatabookServer(out_dir) as server:
                    # 1. docs
                    docs_res = server.call_tool("docs", {})
                    self.assertEqual(docs_res["total_docs"], 1)
                    doc_info = docs_res["documents"][0]
                    self.assertEqual(doc_info["doc_id"], "mcu_rm")
                    self.assertEqual(doc_info["page_count"], 6)
                    self.assertEqual(doc_info["extractor"], backend)
                    self.assertTrue(doc_info["has_outline"])
                    self.assertEqual(doc_info["role"], "manual")
                    self.assertEqual(doc_info["role_source"], "filename-guess")
                    self.assertEqual(doc_info["revision"], "Rev 2.0")

                    # 2. outline
                    out_res = server.call_tool("outline", {"doc_id": "mcu_rm"})
                    self.assertEqual(out_res["count"], 4)
                    entries = out_res["entries"]
                    self.assertEqual(
                        [(e["level"], e["number"], e["title"], e["page_start"], e["page_end"]) for e in entries],
                        [
                            (1, "1", "Overview", 1, 2),
                            (1, "2", "GPIO", 3, 5),
                            (2, "2.1", "Registers", 4, 5),
                            (1, "3", "Timers", 6, 6),
                        ],
                    )
                    self.assertEqual(entries[2]["parent_ord"], 1)
                    self.assertEqual(entries[2]["root_ord"], 1)
                    self.assertTrue(entries[0]["end_exact"])
                    self.assertTrue(entries[1]["end_exact"])

                    # 3. search exact symbol + FTS5
                    s_gpio = server.call_tool("search", {"query": "GPIOA_MODER"})
                    self.assertGreaterEqual(s_gpio["count"], 1)
                    first_hit = s_gpio["hits"][0]
                    self.assertEqual(first_hit["doc_id"], "mcu_rm")
                    self.assertEqual(first_hit["pdf_page"], 4)
                    self.assertEqual(first_hit["printed_page"], "26-104")
                    self.assertEqual(first_hit["match_source"], "symbol+fts")
                    self.assertEqual(first_hit["match_type"], "exact_symbol+fts_bm25")
                    self.assertIn("GPIOA_MODER", first_hit["matched_symbols"])
                    self.assertIn("2.1 Registers", first_hit["heading"])

                    s_bit = server.call_tool("search", {"query": "TIM1_CR1.CEN"})
                    self.assertEqual(s_bit["count"], 1)
                    self.assertEqual(s_bit["hits"][0]["pdf_page"], 6)
                    self.assertEqual(s_bit["hits"][0]["printed_page"], "26-106")
                    self.assertIn("TIM1_CR1.CEN", s_bit["hits"][0]["matched_symbols"])

                    # Prose FTS-only search distinguishes fts_bm25
                    s_prose = server.call_tool("search", {"query": "peripheral reset sequence"})
                    self.assertGreaterEqual(s_prose["count"], 1)
                    self.assertEqual(s_prose["hits"][0]["match_source"], "fts")
                    self.assertEqual(s_prose["hits"][0]["match_type"], "fts_bm25")

                    # 4. page lookup by printed_page and pdf_page + header stripping
                    p_printed = server.call_tool("page", {"doc_id": "mcu_rm", "printed_page": "26-103"})
                    self.assertEqual(p_printed["pdf_page"], 3)
                    self.assertEqual(p_printed["printed_page"], "26-103")
                    self.assertEqual(p_printed["header"], "Generic MCU Technical Reference")
                    self.assertNotIn("Generic MCU Technical Reference", p_printed["text"])
                    self.assertIn("2 GPIO", p_printed["text"])

                    p_raw = server.call_tool("page", {"doc_id": "mcu_rm", "pdf_page": 3, "raw": True})
                    self.assertEqual(p_raw["printed_page"], "26-103")
                    self.assertIn("Generic MCU Technical Reference", p_raw["text"])
                    self.assertIn("Page 26-103", p_raw["text"])

                    # Dot leader compaction on page 2
                    p2 = server.call_tool("page", {"doc_id": "mcu_rm", "pdf_page": 2})
                    self.assertIn(" ... ", p2["text"])
                    self.assertNotIn("........", p2["text"])

                    # 5. lookup (records + symbols, no cont'd duplicate, no plain uppercase prose words)
                    l_tab = server.call_tool("lookup", {"key": "Table 2-1"})
                    self.assertEqual(l_tab["record_count"], 1)
                    self.assertEqual(l_tab["records"][0]["kind"], "table")
                    self.assertEqual(l_tab["records"][0]["pdf_page"], 4)
                    self.assertEqual(l_tab["records"][0]["payload"]["number"], "2-1")
                    self.assertEqual(l_tab["records"][0]["payload"]["title"], "GPIO Register Summary")

                    l_sym = server.call_tool("lookup", {"key": "GPIOA_MODER"})
                    self.assertGreaterEqual(l_sym["symbol_count"], 1)
                    self.assertEqual(l_sym["symbols"][0]["symbol"], "GPIOA_MODER")
                    self.assertEqual(l_sym["symbols"][0]["pdf_page"], 4)

                    # Plain uppercase prose words must not be indexed as symbols
                    for plain_word in ("TABLE", "FIGURE", "NOTE", "PAGE"):
                        l_plain = server.call_tool("lookup", {"key": plain_word, "kind": "ident"})
                        self.assertEqual(l_plain["symbol_count"], 0, msg=f"Unexpected symbol: {plain_word}")

    def test_02_adversarial_pdf_quality_flags_both_backends(self) -> None:
        adv_pdf = write_synthetic_pdf(
            self.tmp_dir / "adversarial_sample.pdf",
            _make_adversarial_spec(),
        )

        for backend in ("pypdfium2", "pypdf"):
            with self.subTest(backend=backend):
                out_dir = self.tmp_dir / f"idx_adv_{backend}"
                rc, stdout, stderr = self._run_cli(
                    [
                        "build",
                        "--source",
                        str(adv_pdf),
                        "--out",
                        str(out_dir),
                        "--extractor",
                        backend,
                        "--doc-id",
                        "adv_doc",
                    ]
                )
                self.assertEqual(rc, 0, msg=f"stderr={stderr}")
                summary = json.loads(stdout)
                self.assertEqual(summary["pages"], 4)

                with DatabookServer(out_dir) as server:
                    docs_res = server.call_tool("docs", {})
                    doc_info = docs_res["documents"][0]
                    self.assertFalse(doc_info["has_outline"])
                    self.assertIsNone(doc_info["role"])
                    self.assertIsNone(doc_info["role_source"])
                    self.assertEqual(doc_info["flagged_pages"], 4)
                    self.assertEqual(
                        doc_info["quality_flag_counts"],
                        {
                            "empty": 1,
                            "low_chars": 1,
                            "rotated": 1,
                            "two_column_suspect": 1,
                        },
                    )

                    p1 = server.call_tool("page", {"doc_id": "adv_doc", "pdf_page": 1})
                    self.assertEqual(p1["quality_flags"], ["empty"])
                    self.assertTrue(p1["has_quality_warnings"])

                    p2 = server.call_tool("page", {"doc_id": "adv_doc", "pdf_page": 2})
                    self.assertEqual(p2["quality_flags"], ["low_chars"])

                    p3 = server.call_tool("page", {"doc_id": "adv_doc", "pdf_page": 3})
                    self.assertEqual(p3["quality_flags"], ["rotated"])
                    self.assertIn("VDD_CORE", p3["text"])

                    p4 = server.call_tool("page", {"doc_id": "adv_doc", "pdf_page": 4})
                    self.assertEqual(p4["quality_flags"], ["two_column_suspect"])
                    self.assertIn("Left column specification item 00 alpha", p4["text"])
                    self.assertIn("Right column timing value 07 microsec", p4["text"])

    def test_03_encrypted_pdf_explicit_failure(self) -> None:
        enc_pdf = write_synthetic_pdf(
            self.tmp_dir / "locked_doc.pdf",
            SyntheticPdfSpec(
                pages=[SyntheticPageSpec(lines=["Confidential text that must fail."])],
                password="secret-password",
            ),
        )

        for backend in ("pypdfium2", "pypdf"):
            with self.subTest(backend=backend):
                out_dir = self.tmp_dir / f"idx_enc_{backend}"
                rc, _stdout, stderr = self._run_cli(
                    [
                        "build",
                        "--source",
                        str(enc_pdf),
                        "--out",
                        str(out_dir),
                        "--extractor",
                        backend,
                    ]
                )
                self.assertEqual(rc, 1)
                self.assertIn("encrypt", stderr.lower())
                self.assertFalse((out_dir / "CURRENT").exists())

    def test_04_sha256_incremental_build_and_duplicate_skip(self) -> None:
        src_dir = self.tmp_dir / "corpus"
        out_dir = self.tmp_dir / "idx_inc"

        pdf_a = write_synthetic_pdf(
            src_dir / "device_manual.pdf",
            SyntheticPdfSpec(
                pages=[
                    SyntheticPageSpec(lines=["Manual page one with REG_ALPHA_1 settings."]),
                    SyntheticPageSpec(lines=["Manual page two with normal text."]),
                ]
            ),
        )
        pdf_b = write_synthetic_pdf(
            src_dir / "device_errata.pdf",
            SyntheticPdfSpec(
                pages=[
                    SyntheticPageSpec(lines=["Errata item ERR_OLD_01 workaround notes."]),
                ]
            ),
        )
        # Duplicate download copy must be automatically skipped
        shutil.copyfile(pdf_a, src_dir / "device_manual (1).pdf")

        # Initial build
        rc1, out1, err1 = self._run_cli(
            ["build", "--source", str(src_dir), "--out", str(out_dir)]
        )
        self.assertEqual(rc1, 0, msg=err1)
        s1 = json.loads(out1)
        self.assertEqual(s1["docs"], 2)
        self.assertEqual(s1["parsed_docs"], 2)
        self.assertEqual(s1["reused_docs"], 0)

        # Modify only pdf_b and rebuild
        write_synthetic_pdf(
            pdf_b,
            SyntheticPdfSpec(
                pages=[
                    SyntheticPageSpec(lines=["Errata item ERR_NEW_99 revised workaround notes."]),
                ]
            ),
        )
        rc2, out2, err2 = self._run_cli(
            ["build", "--source", str(src_dir), "--out", str(out_dir)]
        )
        self.assertEqual(rc2, 0, msg=err2)
        s2 = json.loads(out2)
        self.assertEqual(s2["docs"], 2)
        self.assertEqual(s2["parsed_docs"], 1)
        self.assertEqual(s2["reused_docs"], 1)

        with DatabookServer(out_dir) as server:
            hit_new = server.call_tool("search", {"query": "ERR_NEW_99"})
            self.assertEqual(hit_new["count"], 1)
            hit_old = server.call_tool("search", {"query": "ERR_OLD_01"})
            self.assertEqual(hit_old["count"], 0)
            hit_reused = server.call_tool("search", {"query": "REG_ALPHA_1"})
            self.assertEqual(hit_reused["count"], 1)

        # --no-incremental forces full reparse
        rc3, out3, err3 = self._run_cli(
            ["build", "--source", str(src_dir), "--out", str(out_dir), "--no-incremental"]
        )
        self.assertEqual(rc3, 0, msg=err3)
        s3 = json.loads(out3)
        self.assertEqual(s3["parsed_docs"], 2)
        self.assertEqual(s3["reused_docs"], 0)

    def test_05_shrink_guard_blocks_and_allow_shrink_overrides(self) -> None:
        out_dir = self.tmp_dir / "idx_shrink"
        six_page_pdf = write_synthetic_pdf(
            self.tmp_dir / "full_manual.pdf",
            _make_six_page_manual_spec(),
        )
        one_page_pdf = write_synthetic_pdf(
            self.tmp_dir / "tiny_manual.pdf",
            SyntheticPdfSpec(pages=[SyntheticPageSpec(lines=["Single page summary REG_TINY_1."])]),
        )

        rc1, out1, err1 = self._run_cli(
            ["build", "--source", str(six_page_pdf), "--out", str(out_dir)]
        )
        self.assertEqual(rc1, 0, msg=err1)
        self.assertEqual(json.loads(out1)["pages"], 6)
        current_before = (out_dir / "CURRENT").read_text(encoding="utf-8").strip()

        # Rebuilding with 1 page (< 95% of 6) must fail with exit code 2 and preserve CURRENT
        rc2, _out2, err2 = self._run_cli(
            ["build", "--source", str(one_page_pdf), "--out", str(out_dir)]
        )
        self.assertEqual(rc2, 2)
        self.assertIn("shrink guard", err2.lower())
        current_after_block = (out_dir / "CURRENT").read_text(encoding="utf-8").strip()
        self.assertEqual(current_after_block, current_before)
        # Ensure no leftover .tmp files
        leftover_tmps = list(out_dir.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

        # Rebuilding with --allow-shrink succeeds and replaces CURRENT
        rc3, out3, err3 = self._run_cli(
            ["build", "--source", str(one_page_pdf), "--out", str(out_dir), "--allow-shrink"]
        )
        self.assertEqual(rc3, 0, msg=err3)
        self.assertEqual(json.loads(out3)["pages"], 1)
        current_after_allow = (out_dir / "CURRENT").read_text(encoding="utf-8").strip()
        self.assertNotEqual(current_after_allow, current_before)

    def test_06_runtime_zero_dependency_and_symbols_only_lookup(self) -> None:
        # Build an index that has symbols (PWM_CTRL_0) but ZERO Table/Figure captions (records=0)
        sym_only_pdf = write_synthetic_pdf(
            self.tmp_dir / "symbols_only.pdf",
            SyntheticPdfSpec(
                pages=[
                    SyntheticPageSpec(
                        lines=[
                            "1 Control",
                            "Set PWM_CTRL_0 before enabling gate driver outputs.",
                        ],
                        footer="Page 1",
                    ),
                ],
                bookmarks=[SyntheticBookmark(level=1, title="1 Control", page_index=0)],
                title="Symbols Only Test",
            ),
        )
        out_dir = self.tmp_dir / "idx_zero_dep"
        rc, stdout, stderr = self._run_cli(
            ["build", "--source", str(sym_only_pdf), "--out", str(out_dir), "--doc-id", "sym_doc"]
        )
        self.assertEqual(rc, 0, msg=stderr)
        summary = json.loads(stdout)
        self.assertGreaterEqual(summary["symbols"], 1)
        self.assertEqual(summary["records"], 0)

        # Block pypdf and pypdfium2 completely during runtime MCP serving
        with mock.patch.dict(sys.modules, {"pypdf": None, "pypdfium2": None}):
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "zero-dep"}},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "docs", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "outline", "arguments": {}}},
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "search", "arguments": {"query": "PWM_CTRL_0"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "page", "arguments": {"doc_id": "sym_doc", "pdf_page": 1}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "lookup", "arguments": {"key": "PWM_CTRL_0"}},
                },
            ]

            in_stream = io.BytesIO(
                b"".join((json.dumps(req) + "\n").encode("utf-8") for req in requests)
            )
            out_stream = io.BytesIO()
            err_stream = io.StringIO()

            with DatabookServer(out_dir) as server:
                server.serve_streams(in_stream, out_stream, err_stream)

            self.assertEqual(err_stream.getvalue(), "")
            resps = [json.loads(line) for line in out_stream.getvalue().decode("utf-8").splitlines() if line.strip()]
            self.assertEqual([r["id"] for r in resps], [1, 2, 3, 4, 5, 6, 7])

            # tools/list exposes 4 core + lookup (because symbols table has rows)
            tool_names = [t["name"] for t in resps[1]["result"]["tools"]]
            self.assertEqual(tool_names, ["docs", "outline", "search", "page", "lookup"])

            # All 5 tool calls succeed without error
            for resp in resps[2:]:
                self.assertFalse(resp["result"]["isError"], msg=str(resp))

            # lookup returns symbol match even when records is empty
            lookup_payload = json.loads(resps[6]["result"]["content"][0]["text"])
            self.assertEqual(lookup_payload["record_count"], 0)
            self.assertEqual(lookup_payload["symbol_count"], 1)
            self.assertEqual(lookup_payload["symbols"][0]["symbol"], "PWM_CTRL_0")
            self.assertEqual(lookup_payload["symbols"][0]["pdf_page"], 1)

    def test_07_manifest_cli_role_keep_and_auto_fallback(self) -> None:
        src_dir = self.tmp_dir / "manifest_src"
        pdf_path = write_synthetic_pdf(
            src_dir / "chip_spec.pdf",
            SyntheticPdfSpec(
                pages=[
                    SyntheticPageSpec(
                        lines=[
                            "1.2 [ERR_01] ADC Calibration Offset",
                            "Apply ADC_CAL_REG offset correction after reset.",
                        ],
                        footer="- 12 -",
                    ),
                ],
                bookmarks=[
                    SyntheticBookmark(level=1, title="1.2 [ERR_01] ADC Calibration Offset", page_index=0)
                ],
            ),
        )

        manifest_path = self.tmp_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "docs": [
                        {
                            "file": "chip_spec.pdf",
                            "doc_id": "CHIP_ERR",
                            "title": "Chip Errata Manifest Title",
                            "role": "errata",
                            "revision": "Rev C",
                        }
                    ],
                    "records": [
                        {
                            "kind": "erratum",
                            "key": "ERR_01",
                            "doc_id": "CHIP_ERR",
                            "pdf_page": 1,
                            "payload": {"severity": "medium", "module": "ADC"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        out_dir = self.tmp_dir / "idx_manifest"
        rc, stdout, stderr = self._run_cli(
            [
                "build",
                "--source",
                str(src_dir),
                "--out",
                str(out_dir),
                "--manifest",
                str(manifest_path),
                "--keep",
                "1",
            ]
        )
        self.assertEqual(rc, 0, msg=stderr)
        summary = json.loads(stdout)
        self.assertEqual(summary["docs"], 1)
        self.assertEqual(summary["records"], 1)

        with DatabookServer(out_dir) as server:
            doc_info = server.call_tool("docs", {})["documents"][0]
            self.assertEqual(doc_info["doc_id"], "CHIP_ERR")
            self.assertEqual(doc_info["title"], "Chip Errata Manifest Title")
            self.assertEqual(doc_info["role"], "errata")
            self.assertEqual(doc_info["role_source"], "manifest")
            self.assertEqual(doc_info["revision"], "Rev C")

            ol = server.call_tool("outline", {"doc_id": "CHIP_ERR"})["entries"][0]
            self.assertEqual(ol["number"], "1.2")
            self.assertEqual(ol["tag"], "[ERR_01]")
            self.assertEqual(ol["title"], "ADC Calibration Offset")

            pg = server.call_tool("page", {"doc_id": "CHIP_ERR", "printed_page": "12"})
            self.assertEqual(pg["pdf_page"], 1)

            lk = server.call_tool("lookup", {"key": "ERR_01"})
            self.assertEqual(lk["record_count"], 1)
            self.assertEqual(lk["records"][0]["payload"]["module"], "ADC")

        # Rebuild with CLI --role override and --keep 1 -> old sqlite pruned, role_source="cli"
        rc2, _out2, err2 = self._run_cli(
            [
                "build",
                "--source",
                str(pdf_path),
                "--out",
                str(out_dir),
                "--doc-id",
                "CHIP_CLI",
                "--role",
                "datasheet",
                "--keep",
                "1",
            ]
        )
        self.assertEqual(rc2, 0, msg=err2)
        sqlite_files = list(out_dir.glob("databook_index.*.sqlite"))
        self.assertEqual(len(sqlite_files), 1)
        with DatabookServer(out_dir) as server:
            doc_info2 = server.call_tool("docs", {})["documents"][0]
            self.assertEqual(doc_info2["role"], "datasheet")
            self.assertEqual(doc_info2["role_source"], "cli")

        # Auto fallback to pypdf when pypdfium2 is unavailable, explicit pypdfium2 fails with rc=1
        out_fallback = self.tmp_dir / "idx_fallback"
        with mock.patch.dict(sys.modules, {"pypdfium2": None}):
            rc_auto, out_auto, err_auto = self._run_cli(
                ["build", "--source", str(pdf_path), "--out", str(out_fallback), "--extractor", "auto"]
            )
            self.assertEqual(rc_auto, 0, msg=err_auto)
            self.assertEqual(json.loads(out_auto)["extractor_counts"], {"pypdf": 1})

            rc_explicit, _out_exp, err_exp = self._run_cli(
                ["build", "--source", str(pdf_path), "--out", str(self.tmp_dir / "idx_fail"), "--extractor", "pypdfium2"]
            )
            self.assertEqual(rc_explicit, 1)
            self.assertIn("pypdfium2", err_exp.lower())


class BuildRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "src"
        self.out = self.root / "out"
        self.manifest = self.root / "manifest.json"
        self.spec = SyntheticPdfSpec(
            [SyntheticPageSpec(lines=["Table 1: Timing", "See CTRL0.EN_BIT."])],
            title="Original",
        )
        self.pdf = write_synthetic_pdf(self.source / "spec.pdf", self.spec)

    def build(self, **options):
        return build_index(source=self.source, out=self.out,
                           manifest=self.manifest if self.manifest.exists() else None, **options)

    def docs(self):
        with DatabookServer(self.out) as server:
            return {d["doc_id"]: d["title"] for d in server.call_tool("docs")["documents"]}

    def test_paths_ambiguity_and_stable_ids(self):
        self.pdf.unlink()
        write_synthetic_pdf(self.source / "b/spec.pdf", self.spec)
        self.build()
        original, = self.docs()
        self.manifest.write_text(json.dumps({"docs": [{"file": "spec.pdf", "title": "Only"}]}))
        self.build()
        self.assertEqual(self.docs(), {original: "Only"})
        a = write_synthetic_pdf(self.source / "a/spec.pdf", self.spec)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.build()
        self.manifest.write_text(json.dumps({"docs": [
            {"file": "a/spec.pdf", "title": "First"},
            {"file": "b/spec.pdf", "title": "Second"},
        ]}))
        self.build()
        self.assertEqual(self.docs()[original], "Second")
        self.assertEqual(set(self.docs().values()), {"First", "Second"})
        a.unlink()
        self.build(allow_shrink=True)
        self.assertEqual(self.docs(), {original: "Second"})

    def test_manifest_records_replaced_even_for_table_kind(self):
        record = {"kind": "table", "doc_id": "spec", "pdf_page": 1, "key": "extra"}
        for i in range(2):
            record["payload"] = {"n": i}
            self.manifest.write_text(json.dumps({"records": [record, record]}))
            summary = self.build()
            self.assertEqual(summary["reused_docs"], i)
            self.assertEqual(summary["records"], 2)
            with DatabookServer(self.out) as server:
                hits = server.call_tool("lookup", {"key": "extra"})["records"]
                self.assertEqual([r["payload"] for r in hits], [{"n": i}])
        for fields in ({"doc_id": "missing"}, {"pdf_page": 0}, {"pdf_page": 2}, {"pdf_page": True}):
            self.manifest.write_text(json.dumps({"records": [record | fields]}))
            with self.assertRaises(ValueError):
                self.build()
        self.manifest.unlink()
        self.assertEqual(self.build()["records"], 1)
        with DatabookServer(self.out) as server:
            self.assertEqual(server.call_tool("lookup", {"key": "Table 1"})["record_count"], 1)

    def test_incremental_title_version_backend_and_row_counts(self):
        self.build(title="Overridden")
        self.assertEqual(self.build()["parsed_docs"], 1)
        self.assertEqual(self.docs(), {"spec": "Original"})
        self.assertEqual(self.build()["reused_docs"], 1)
        with mock.patch.dict(sys.modules, {"pypdfium2": None}):
            self.assertEqual(self.build()["extractor_counts"], {"pypdf": 1})
        state = self.build()
        self.assertEqual(state["extractor_counts"], {"pypdfium2": 1})
        for sql in ("UPDATE docs SET extractor_version='old'", "DELETE FROM pages", "DELETE FROM pages_fts"):
            with closing(sqlite3.connect(state["index_file"])) as con:
                con.execute(sql)
                con.commit()
            state = self.build()
            self.assertEqual(state["parsed_docs"], 1, sql)

    def test_bad_current_requires_both_recovery_options(self):
        state = self.build()
        pointer = self.out / "CURRENT"
        for damage in ("missing", "empty", "dangling", "schema", "corrupt"):
            with self.subTest(damage=damage):
                if damage == "missing":
                    pointer.unlink()
                elif damage == "empty":
                    pointer.write_bytes(b"")
                elif damage == "dangling":
                    pointer.write_text("databook_index.absent.sqlite\n")
                elif damage == "schema":
                    with closing(sqlite3.connect(state["index_file"])) as con:
                        con.execute("UPDATE meta SET value='old' WHERE key='schema_version'")
                        con.commit()
                else:
                    Path(state["index_file"]).write_bytes(b"broken")
                for options in ({}, {"no_incremental": True}, {"allow_shrink": True}):
                    with self.assertRaisesRegex(ValueError, "CURRENT"):
                        self.build(**options)
                state = self.build(allow_shrink=True, no_incremental=True)
                self.assertEqual(state["parsed_docs"], 1)

    def test_hot_reload_and_tool_notification(self):
        write_synthetic_pdf(self.pdf, SyntheticPdfSpec([SyntheticPageSpec(lines=["Plain prose."])]))
        self.build()
        with DatabookServer(self.out) as server:
            self.assertNotIn("lookup", server.list_tool_names())
            init = server.handle_message({"jsonrpc": "2.0", "method": "initialize", "id": 1})["result"]
            self.assertTrue(init["capabilities"]["tools"]["listChanged"])
            self.assertIn("printed_page", init["instructions"])
            old = server.con
            write_synthetic_pdf(self.source / "new.pdf", self.spec)
            self.manifest.write_text(json.dumps({"examples": [{"id": "x", "title": "Example"}]}))
            state = self.build(keep=1)
            if os.name == "nt":
                self.assertIn(server.index_path.name, state["prune_skipped"])
            messages = [
                {"method": "tools/call", "params": {"name": "docs"}},
                {"method": "tools/call", "params": {"name": "search", "arguments": {"query": "CTRL0.EN_BIT"}}},
                {"method": "tools/list"},
            ]
            raw = "".join(json.dumps(dict(msg, id=i, jsonrpc="2.0")) + "\n"
                          for i, msg in enumerate(messages)).encode()
            out = io.BytesIO()
            server.serve_streams(io.BytesIO(raw), out)
            notice, docs, search, tools = map(json.loads, out.getvalue().splitlines())
            self.assertEqual(notice, {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            self.assertEqual(json.loads(docs["result"]["content"][0]["text"])["total_docs"], 2)
            self.assertEqual(json.loads(search["result"]["content"][0]["text"])["hits"][0]["doc_id"], "new")
            self.assertEqual([t["name"] for t in tools["result"]["tools"]][-2:], ["lookup", "examples"])
            with self.assertRaises(sqlite3.ProgrammingError):
                old.execute("SELECT 1")
            self.assertEqual(self.build()["reused_docs"], 2)
            out = io.BytesIO()
            server.serve_streams(io.BytesIO(raw), out)
            self.assertNotIn(b"list_changed", out.getvalue())
            self.manifest.unlink()
            self.build()
            self.assertNotIn("examples", server.list_tool_names())

    def test_stale_live_force_and_replaced_locks(self):
        self.out.mkdir()
        lock = self.out / ".build.lock"
        lock.write_text(json.dumps({"pid": 2147483647}))
        self.assertEqual(self.build()["parsed_docs"], 1)
        self.assertFalse(lock.exists())
        lock.write_text(json.dumps({"pid": os.getpid()}))
        with self.assertRaisesRegex(ValueError, "active"):
            self.build()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--source", str(self.source), "--out",
                                       str(self.out), "--force-unlock"]), 0)
        self.assertFalse(lock.exists())
        with builder._build_lock(lock, "first", False):
            info = json.loads(lock.read_bytes())
            self.assertEqual(set(info), {"pid", "started_at", "build_id"})
            self.assertEqual(info["pid"], os.getpid())
            self.assertEqual(info["build_id"], "first")
            replacement = json.dumps(dict(info, build_id="second"))
            lock.write_text(replacement, encoding="utf-8")
        self.assertEqual(lock.read_text(), replacement)

    def test_retry_and_keep_active_even_if_oldest(self):
        self.build()
        replace = os.replace
        attempts = []

        def busy(src, dest):
            if dest.name == "CURRENT":
                attempts.append(dest)
                if len(attempts) <= 2:
                    raise PermissionError("reader")
            replace(src, dest)

        with mock.patch.object(builder.os, "replace", busy), mock.patch.object(builder.time, "sleep") as sleep:
            state = self.build()
        self.assertEqual(sleep.call_args_list, [mock.call(0.02), mock.call(0.04)])
        current = Path(state["index_file"])
        os.utime(current, (100, 100))
        extra = self.out / "databook_index.later.sqlite"
        extra.touch()
        os.utime(extra, (200, 200))
        self.assertEqual(builder._prune_old_indices(self.out, current.name, 2), [])
        self.assertTrue(current.exists())
        self.assertFalse(extra.exists())
        self.assertEqual(len(list(self.out.glob("*.sqlite"))), 2)

    def test_reuse_pageprep_and_outline(self):
        write_synthetic_pdf(self.pdf, _make_six_page_manual_spec())
        self.build()
        state = self.build()
        self.assertEqual(state["reused_docs"], 1)
        with DatabookServer(self.out) as server:
            hit = server.call_tool("search", {"query": "GPIOA_MODER."})["hits"][0]
            self.assertEqual((hit["pdf_page"], hit["heading"]), (4, "2.1 Registers"))
        with closing(sqlite3.connect(state["index_file"])) as con:
            con.execute("UPDATE docs SET pageprep_version='old'")
            con.commit()
        self.assertEqual(self.build()["parsed_docs"], 1)

    def test_lock_and_atomic_cleanup(self):
        self.build()
        lock = self.out / ".build.lock"
        lock.write_text("busy")
        with self.assertRaisesRegex(ValueError, "lock"):
            self.build()
        self.assertEqual(lock.read_text(), "busy")
        lock.unlink()
        original = set(self.out.iterdir())
        pointer = self.out / "CURRENT"
        before = pointer.read_bytes()
        replace = os.replace
        for fail_pointer in (False, True):
            def fail(src, dest):
                if (dest == pointer) == fail_pointer:
                    raise OSError("simulated failure")
                replace(src, dest)
            with mock.patch("databook_mcp.builder.os.replace", fail), self.assertRaises(OSError):
                self.build()
            self.assertEqual(pointer.read_bytes(), before)
            self.assertEqual(set(self.out.iterdir()), original)

    def test_pypdf_rotated_text_inside_unrotated_page(self):
        stream = (b"BT /F1 10 Tf 50 716 Td (Normal) Tj ET\n"
                  b"BT /F1 10 Tf 0 1 -1 0 100 100 Tm (SIDE_90) Tj ET")
        with mock.patch("pdf_factory._build_content_stream", return_value=stream):
            write_synthetic_pdf(self.pdf, self.spec)
        page, = extract_pdf(self.pdf, "pypdf").pages
        self.assertEqual(page.rotation, 0)
        self.assertIn("Normal", page.raw_text)
        self.assertIn("SIDE_90", page.raw_text)

    def test_single_pdf_flags_rejected_for_multi_pdf_directory(self):
        write_synthetic_pdf(self.source / "second.pdf", self.spec)
        for kwargs, flag in (
            ({"doc_id": "custom_id"}, "--doc-id"),
            ({"title": "Custom Title"}, "--title"),
            ({"role": "manual"}, "--role"),
            ({"revision": "Rev 2.0"}, "--revision"),
        ):
            with self.assertRaises(ValueError) as ctx:
                self.build(**kwargs)
            self.assertIn(flag, str(ctx.exception))
            self.assertIn("--manifest", str(ctx.exception))

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = cli.main(["build", "--source", str(self.source), "--out", str(self.out), "--title", "Bad"])
        self.assertEqual(rc, 1)
        self.assertIn("--title", err_buf.getvalue())
        self.assertIn("--manifest", err_buf.getvalue())

    def test_manifest_examples_loaded_and_replaced_incrementally(self):
        self.manifest.write_text(
            json.dumps(
                {
                    "examples": [
                        {
                            "id": "ex_gpio_init",
                            "title": "GPIO Output Setup",
                            "summary": "Enable output mode on pin 0",
                            "path": "examples/gpio.c",
                            "body": "GPIOA_MODER |= 1U;",
                        },
                        {
                            "id": "ex_tim_start",
                            "title": "Timer Counter Enable",
                            "summary": "Set TIM1_CR1.CEN",
                            "body": "TIM1_CR1 |= 1U;",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        s1 = self.build()
        self.assertEqual(s1["parsed_docs"], 1)
        self.assertEqual(s1["examples"], 2)
        with DatabookServer(self.out) as server:
            self.assertIn("examples", server.list_tool_names())
            ex = server.call_tool("examples", {"id": "ex_gpio_init"})
            self.assertEqual(ex["count"], 1)
            self.assertEqual(ex["examples"][0]["path"], "examples/gpio.c")
            self.assertEqual(ex["examples"][0]["body"], "GPIOA_MODER |= 1U;")

        # Incremental rebuild replaces manifest examples even when PDF pages are reused.
        self.manifest.write_text(
            json.dumps(
                {
                    "examples": [
                        {
                            "id": "ex_replaced",
                            "title": "Updated Example",
                            "summary": "Replaces previous manifest examples",
                            "body": "REG0 = 0U;",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        s2 = self.build()
        self.assertEqual(s2["reused_docs"], 1)
        self.assertEqual(s2["examples"], 1)
        with DatabookServer(self.out) as server:
            listed = server.call_tool("examples", {})
            self.assertEqual([e["id"] for e in listed["examples"]], ["ex_replaced"])

        # Validation failures on malformed manifest examples.
        bad_payloads = (
            {"examples": "not-a-list"},
            {"examples": [{"title": "Missing ID"}]},
            {"examples": [{"id": "dup", "title": "A"}, {"id": "dup", "title": "B"}]},
            {"examples": [{"id": "bad_body", "title": "Bad", "body": 123}]},
        )
        for bad in bad_payloads:
            self.manifest.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.build()

        # Removing manifest clears examples and hides the conditional tool.
        self.manifest.unlink()
        s3 = self.build()
        self.assertEqual(s3["reused_docs"], 1)
        self.assertEqual(s3["examples"], 0)
        with DatabookServer(self.out) as server:
            self.assertNotIn("examples", server.list_tool_names())

    def test_embedded_printed_page_e2e_lookup_and_pageprep_version(self):
        pages = [SyntheticPageSpec(lines=["Fictional MCU Datasheet", "Cover Page"])]
        no_footer_pages = [SyntheticPageSpec(lines=["Fictional MCU Datasheet", "Cover Page"])]
        for idx in range(1, 17):
            section = ("Overview ", "Clocks ", "Timers ", "Errata ")[(idx - 1) // 4]
            body = "ERR_PLL_01 workaround notes." if idx == 15 else f"Section {section.strip()} details."
            heading_lines = [f"{section.strip()} Notes", body]
            pages.append(
                SyntheticPageSpec(
                    lines=heading_lines,
                    two_column_rows=[TwoColumnRow(section, str(idx))],
                )
            )
            no_footer_pages.append(SyntheticPageSpec(lines=heading_lines))
        write_synthetic_pdf(self.pdf, SyntheticPdfSpec(pages=pages, title="Fictional MCU Datasheet"))
        no_footer_pdf = write_synthetic_pdf(
            self.root / "no_footer.pdf",
            SyntheticPdfSpec(pages=no_footer_pages, title="Fictional MCU Datasheet"),
        )
        for backend in ("pypdfium2", "pypdf"):
            with self.subTest(backend=backend):
                # Emptying footer rows must leave all printed_page labels null (proving footers drive detection).
                nf_out = self.root / f"out_nf_{backend}"
                build_index(source=no_footer_pdf, out=nf_out, extractor=backend, doc_id="mcu_nf")
                with DatabookServer(nf_out) as server:
                    with self.assertRaises(ValueError):
                        server.call_tool("page", {"doc_id": "mcu_nf", "printed_page": "15"})

                out_dir = self.root / f"out_{backend}"
                state = build_index(source=self.pdf, out=out_dir, extractor=backend, doc_id="mcu_ds")
                self.assertEqual(state["parsed_docs"], 1)
                with DatabookServer(out_dir) as server:
                    cover = server.call_tool("page", {"doc_id": "mcu_ds", "pdf_page": 1})
                    self.assertIsNone(cover["printed_page"])

                    errata_page = server.call_tool("page", {"doc_id": "mcu_ds", "printed_page": "15"})
                    self.assertEqual(errata_page["pdf_page"], 16)
                    self.assertEqual(errata_page["printed_page"], "15")
                    self.assertIn("ERR_PLL_01 workaround notes.", errata_page["text"])

                    hit = server.call_tool("search", {"query": "ERR_PLL_01"})["hits"][0]
                    self.assertEqual(hit["pdf_page"], 16)
                    self.assertEqual(hit["printed_page"], "15")

                # Simulate an index built with old pageprep_version='2' -> must re-parse, not reuse.
                with closing(sqlite3.connect(state["index_file"])) as con:
                    con.execute("UPDATE docs SET pageprep_version='2'")
                    con.commit()
                rebuilt = build_index(source=self.pdf, out=out_dir, extractor=backend, doc_id="mcu_ds")
                self.assertEqual(rebuilt["parsed_docs"], 1)
                self.assertEqual(rebuilt["reused_docs"], 0)


class DemoSyntheticSmokeTests(unittest.TestCase):
    def test_demo_synthetic_runs_cleanly(self) -> None:
        repo_root = _TESTS_DIR.parent
        demo_script = repo_root / "examples" / "demo_synthetic.py"
        self.assertTrue(demo_script.is_file(), f"Missing demo script: {demo_script}")

        before_entries = set((repo_root / "examples").iterdir())
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_SRC_DIR)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(demo_script)],
            cwd=str(repo_root),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

        self.assertEqual(
            proc.returncode,
            0,
            f"demo_synthetic.py failed (rc={proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        out = proc.stdout
        self.assertIn(
            "=== databook-mcp Synthetic Fictional MCU Demo (No Real Hardware Data) ===",
            out,
        )
        for expected in (
            "demo32_reference_manual",
            "demo32_errata_sheet",
            "demo32_datasheet_pinout",
            "TIM1_CR1.CEN",
            "printed_page='2-3'",
            "GPIOA_MODER",
            "Table 2-1",
            "low_chars",
            "rotated",
            "Temporary synthetic PDFs and SQLite index cleaned up.",
        ):
            self.assertIn(expected, out)

        after_entries = set((repo_root / "examples").iterdir())
        self.assertEqual(before_entries, after_entries)


if __name__ == "__main__":
    unittest.main()
