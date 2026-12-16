#!/usr/bin/env python3
"""Core v0.1 unit tests for databook-mcp (stdlib-only)."""

from __future__ import annotations

import io
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

# Support isolated mode (`python -I -B`) without requiring package installation.
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from databook_mcp import __version__, cli
from databook_mcp.db import open_readonly
from databook_mcp.extractors import ExtractedPage, OutlineEntry
from databook_mcp.pageprep import compute_outline, extract_page_symbols, prepare_pages
from databook_mcp.schema import SCHEMA_VERSION, init_schema
from databook_mcp.server import (
    CORE_TOOL_NAMES,
    DatabookServer,
    assert_core_tools,
)


def _encode_content_length(obj: dict) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def _decode_content_length_stream(raw: bytes) -> list[dict]:
    stream = io.BytesIO(raw)
    messages: list[dict] = []
    while True:
        line = stream.readline()
        if not line:
            break
        if not line.strip():
            continue
        assert line.lower().startswith(b"content-length:"), f"Unexpected header: {line!r}"
        length = int(line.split(b":", 1)[1].strip())
        # Read until blank line
        while True:
            sep = stream.readline()
            if not sep or not sep.strip():
                break
        body = stream.read(length)
        assert len(body) == length, f"Truncated frame: expected {length}, got {len(body)}"
        messages.append(json.loads(body.decode("utf-8")))
    return messages


class DatabookCoreV01Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="databook_mcp_test_"))
        self.index_dir = self.tmp_dir / "idx"
        self.index_dir.mkdir()
        self.db_path = self.index_dir / "v01_sample.sqlite"
        (self.index_dir / "CURRENT").write_text("v01_sample.sqlite\n", encoding="utf-8")

        con = sqlite3.connect(str(self.db_path))
        init_schema(con, build_id="test-build-001")
        self._seed_base_data(con)
        con.close()

    def tearDown(self) -> None:
        if self.tmp_dir.exists():
            shutil.rmtree(self.tmp_dir)

    def _seed_base_data(self, con: sqlite3.Connection) -> None:
        con.execute(
            """
            INSERT INTO docs(
                doc_id, title, filename, sha256, page_count,
                role, role_source, revision, extractor, extractor_version, has_outline
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "doc_rm",
                "Generic MCU Reference Manual",
                "mcu_rm.pdf",
                "a" * 64,
                20,
                "reference_manual",
                "manual",
                "Rev 1.0",
                "pypdfium2",
                "5.14.0",
                1,
            ),
        )
        con.execute(
            """
            INSERT INTO docs(
                doc_id, title, filename, sha256, page_count,
                role, role_source, revision, extractor, extractor_version, has_outline
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "doc_unclassified",
                "Supplemental Errata Sheet",
                "errata.pdf",
                "b" * 64,
                5,
                None,
                None,
                "Rev A",
                "pypdf",
                "6.21.4",
                0,
            ),
        )
        con.execute(
            """
            INSERT INTO docs(
                doc_id, title, filename, sha256, page_count,
                role, role_source, revision, extractor, extractor_version, has_outline
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "doc_noise",
                "Overview Brochure",
                "brochure.pdf",
                "c" * 64,
                4,
                "datasheet",
                "heuristic",
                "Rev 0.9",
                "pypdfium2",
                "5.14.0",
                0,
            ),
        )

        pages = [
            (
                "doc_rm",
                4,
                "iv",
                "Preface and document conventions.",
                "RAW Preface and document conventions.",
                "Preface",
                "",
            ),
            (
                "doc_rm",
                10,
                "1-4",
                "Configure GPIOA_MODER bits [1:0] to select general-purpose output mode.",
                "RAW Configure GPIOA_MODER bits [1:0] to select general-purpose output mode.",
                "GPIO Port Mode Register",
                "",
            ),
            (
                "doc_rm",
                12,
                "4",
                "Pin electrical limits table (rotated landscape extract).",
                "RAW Pin electrical limits table (rotated landscape extract).",
                "Electrical Characteristics",
                "rotated,low_chars",
            ),
            (
                "doc_unclassified",
                3,
                "iii",
                "Workaround: clear CTRL0.EN_BIT before switching clock mux.",
                "RAW Workaround: clear CTRL0.EN_BIT before switching clock mux.",
                "Clock Switching Workaround",
                "",
            ),
            (
                "doc_noise",
                1,
                "1",
                "Mentions GPIOA and MODER in separate words, plus CTRL0 and EN and BIT separately.",
                "RAW Mentions GPIOA and MODER in separate words, plus CTRL0 and EN and BIT separately.",
                "Product Overview",
                "",
            ),
        ]
        for doc, count in (("doc_rm", 3), ("doc_unclassified", 1), ("doc_noise", 1)):
            quality = {"indexed_pages": count, "flagged_pages": int(doc == "doc_rm"),
                       "quality_flag_counts": {"rotated": 1, "low_chars": 1} if doc == "doc_rm" else {}}
            con.execute("UPDATE docs SET quality_counts_json=? WHERE doc_id=?", (json.dumps(quality), doc))
        for doc_id, pdf_page, printed_page, body, raw, header, flags in pages:
            con.execute(
                """
                INSERT INTO pages(doc_id, pdf_page, printed_page, body, raw, header, quality_flags)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (doc_id, pdf_page, printed_page, body, raw, header, flags),
            )
            con.execute(
                "INSERT INTO pages_fts(doc_id, pdf_page, heading, body) VALUES (?, ?, ?, ?)",
                (doc_id, pdf_page, header, body),
            )

        con.execute(
            """
            INSERT INTO outline(
                doc_id, ord, level, number, tag, title,
                page_start, page_end, end_exact, parent_ord, root_ord
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("doc_rm", 1, 1, "1", "GPIO", "General-Purpose I/O", 10, 12, 1, None, 1),
        )
        con.commit()

    def test_01_core_tools_assert_and_readonly_db(self) -> None:
        with DatabookServer(self.index_dir) as server:
            assert_core_tools(server._tools)
            self.assertEqual(server.list_tool_names(), list(CORE_TOOL_NAMES))
            for spec in server.list_tool_specs():
                self.assertTrue(spec["annotations"]["readOnlyHint"])

            # Verify read-only enforcement on SQLite connection
            with self.assertRaises(sqlite3.OperationalError):
                server.con.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")

            # Missing any core tool must raise RuntimeError explicitly
            broken = dict(server._tools)
            del broken["search"]
            with self.assertRaises(RuntimeError):
                assert_core_tools(broken)

    def test_02_conditional_tools_activation(self) -> None:
        # Initially records, symbols, examples are empty -> only 4 core tools
        with DatabookServer(self.index_dir) as server:
            resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = [t["name"] for t in resp["result"]["tools"]]
            self.assertEqual(names, ["docs", "outline", "search", "page"])

        # Add a record -> lookup becomes active; examples remains hidden
        con = sqlite3.connect(str(self.db_path))
        con.execute(
            "INSERT INTO records(kind, key, doc_id, pdf_page, payload_json) VALUES (?, ?, ?, ?, ?)",
            ("register", "GPIOA_MODER", "doc_rm", 10, json.dumps({"offset": "0x00", "reset": "0x00000000"})),
        )
        con.commit()
        con.close()

        with DatabookServer(self.index_dir) as server:
            resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = [t["name"] for t in resp["result"]["tools"]]
            self.assertEqual(names, ["docs", "outline", "search", "page", "lookup"])
            res_lookup = server.call_tool("lookup", {"key": "GPIOA_MODER"})
            self.assertEqual(res_lookup["record_count"], 1)
            self.assertEqual(res_lookup["records"][0]["payload"]["offset"], "0x00")

        # Add an example -> both lookup and examples are active
        con = sqlite3.connect(str(self.db_path))
        con.execute(
            "INSERT INTO examples(id, title, summary, path, body) VALUES (?, ?, ?, ?, ?)",
            ("ex_gpio", "GPIO Output Init", "Set pin 0 to output", "examples/gpio.c", "GPIOA_MODER |= 1U;"),
        )
        con.commit()
        con.close()

        with DatabookServer(self.index_dir) as server:
            resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            names = [t["name"] for t in resp["result"]["tools"]]
            self.assertEqual(names, ["docs", "outline", "search", "page", "lookup", "examples"])
            res_ex = server.call_tool("examples", {"id": "ex_gpio"})
            self.assertEqual(res_ex["count"], 1)
            self.assertIn("GPIOA_MODER", res_ex["examples"][0]["body"])

    def test_03_fts5_tokenchars_underscore_dot_and_all_docs_search(self) -> None:
        # Also test symbol + FTS5 synergy across classified and role=None documents
        con = sqlite3.connect(str(self.db_path))
        con.execute(
            "INSERT INTO symbols(symbol, doc_id, pdf_page, kind) VALUES (?, ?, ?, ?)",
            ("CTRL0.EN_BIT", "doc_unclassified", 3, "bitfield"),
        )
        con.commit()
        con.close()

        with DatabookServer(self.index_dir) as server:
            # 1) Underscore identifier must not split or match separated tokens in doc_noise
            res_gpio = server.call_tool("search", {"query": "GPIOA_MODER"})
            self.assertEqual(res_gpio["count"], 1)
            self.assertEqual(res_gpio["hits"][0]["doc_id"], "doc_rm")
            self.assertEqual(res_gpio["hits"][0]["pdf_page"], 10)
            self.assertEqual(res_gpio["hits"][0]["printed_page"], "1-4")
            self.assertEqual(res_gpio["hits"][0]["match_source"], "fts")

            # 2) Dotted + underscore identifier in role=None document must be found by default
            res_ctrl = server.call_tool("search", {"query": "CTRL0.EN_BIT"})
            self.assertEqual(res_ctrl["count"], 1)
            hit = res_ctrl["hits"][0]
            self.assertEqual(hit["doc_id"], "doc_unclassified")
            self.assertEqual(hit["pdf_page"], 3)
            self.assertEqual(hit["printed_page"], "iii")
            self.assertEqual(hit["match_source"], "symbol+fts")
            self.assertIn("CTRL0.EN_BIT", hit["matched_symbols"])

    def test_04_page_pdf_vs_printed_and_quality_flags(self) -> None:
        with DatabookServer(self.index_dir) as server:
            # Lookup by physical pdf_page=4 must return Preface (printed_page="iv")
            p_phys = server.call_tool("page", {"doc_id": "doc_rm", "pdf_page": 4})
            self.assertEqual(p_phys["lookup_mode"], "pdf_page")
            self.assertEqual(p_phys["pdf_page"], 4)
            self.assertEqual(p_phys["printed_page"], "iv")
            self.assertFalse(p_phys["has_quality_warnings"])
            self.assertEqual(p_phys["quality_flags"], [])
            self.assertIn("Preface", p_phys["text"])

            # Lookup by printed_page="4" must return pdf_page=12 with quality_flags preserved
            p_print = server.call_tool("page", {"doc_id": "doc_rm", "printed_page": "4"})
            self.assertEqual(p_print["lookup_mode"], "printed_page")
            self.assertEqual(p_print["pdf_page"], 12)
            self.assertEqual(p_print["printed_page"], "4")
            self.assertTrue(p_print["has_quality_warnings"])
            self.assertEqual(p_print["quality_flags"], ["rotated", "low_chars"])
            self.assertEqual(p_print["quality_flags_raw"], "rotated,low_chars")
            self.assertIn("electrical limits", p_print["text"])

            # Raw mode returns raw text
            p_raw = server.call_tool("page", {"doc_id": "doc_rm", "pdf_page": 12, "raw": True})
            self.assertEqual(p_raw["text_kind"], "raw")
            self.assertTrue(p_raw["text"].startswith("RAW "))

            # Providing both pdf_page and printed_page is rejected
            with self.assertRaises(ValueError):
                server.call_tool("page", {"doc_id": "doc_rm", "pdf_page": 12, "printed_page": "4"})

            # docs tool summarizes quality flags accurately
            docs_res = server.call_tool("docs", {})
            self.assertEqual(docs_res["total_docs"], 3)
            rm_entry = next(d for d in docs_res["documents"] if d["doc_id"] == "doc_rm")
            self.assertEqual(rm_entry["flagged_pages"], 1)
            self.assertEqual(rm_entry["quality_flag_counts"], {"rotated": 1, "low_chars": 1})

    def test_05_stdio_dual_framing_newline_and_content_length(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test"}},
            },
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "page",
                    "arguments": {"doc_id": "doc_rm", "printed_page": "4"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "ping",
            },
        ]

        with DatabookServer(self.index_dir) as server:
            # Mode A: Newline-delimited JSON
            nl_in = io.BytesIO(
                b"".join(
                    (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
                    for req in requests
                )
            )
            nl_out = io.BytesIO()
            nl_err = io.StringIO()
            server.serve_streams(nl_in, nl_out, nl_err)
            self.assertEqual(nl_err.getvalue(), "")
            nl_lines = [ln for ln in nl_out.getvalue().decode("utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(nl_lines), 4)  # notification produces no response
            nl_resps = [json.loads(ln) for ln in nl_lines]
            self.assertEqual([r["id"] for r in nl_resps], [1, 2, 3, 4])
            self.assertEqual(nl_resps[0]["result"]["serverInfo"]["name"], "databook")
            self.assertEqual(nl_resps[0]["result"]["serverInfo"]["version"], __version__)
            self.assertEqual(
                [t["name"] for t in nl_resps[1]["result"]["tools"]],
                ["docs", "outline", "search", "page"],
            )
            self.assertFalse(nl_resps[2]["result"]["isError"])
            self.assertEqual(json.loads(nl_resps[2]["result"]["content"][0]["text"])["pdf_page"], 12)
            self.assertEqual(json.loads(nl_resps[2]["result"]["content"][0]["text"])["quality_flags"], ["rotated", "low_chars"])
            self.assertEqual(nl_resps[3]["result"], {})

            # Mode B: Content-Length framing (including multi-byte UTF-8 payload check)
            cl_requests = list(requests)
            cl_requests[3] = {
                "jsonrpc": "2.0",
                "id": "utf8-β",
                "method": "tools/call",
                "params": {
                    "name": "search",
                    "arguments": {"query": "CTRL0.EN_BIT"},
                },
            }
            cl_in = io.BytesIO(b"".join(_encode_content_length(req) for req in cl_requests))
            cl_out = io.BytesIO()
            cl_err = io.StringIO()
            server.serve_streams(cl_in, cl_out, cl_err)
            self.assertEqual(cl_err.getvalue(), "")
            raw_out = cl_out.getvalue()
            self.assertTrue(raw_out.startswith(b"Content-Length:"))
            cl_resps = _decode_content_length_stream(raw_out)
            self.assertEqual([r["id"] for r in cl_resps], [1, 2, "utf8-β", 4])
            self.assertEqual(json.loads(cl_resps[2]["result"]["content"][0]["text"])["hits"][0]["doc_id"], "doc_unclassified")
            self.assertEqual(cl_resps[3]["result"], {})

    def test_06_cli_subcommands(self) -> None:
        out_status = io.StringIO()
        with redirect_stdout(out_status):
            rc = cli.main(["status", "--index", str(self.index_dir)])
        self.assertEqual(rc, 0)
        status_data = json.loads(out_status.getvalue())
        self.assertEqual(status_data["schema_version"], SCHEMA_VERSION)
        self.assertEqual(status_data["counts"]["docs"], 3)

        out_call = io.StringIO()
        with redirect_stdout(out_call):
            rc = cli.main(["call", "page", "doc_id=doc_rm", "printed_page=4", "--index", str(self.index_dir)])
        self.assertEqual(rc, 0)
        page_data = json.loads(out_call.getvalue())
        self.assertEqual(page_data["pdf_page"], 12)
        self.assertEqual(page_data["printed_page"], "4")

        err_build = io.StringIO()
        with redirect_stderr(err_build):
            rc_build = cli.main(["build", "--source", "dummy.pdf", "--out", str(self.tmp_dir / "out")])
        self.assertEqual(rc_build, 1)
        self.assertIn("does not exist", err_build.getvalue().lower())


    def test_strict_requests_and_tool_inputs(self):
        with DatabookServer(self.index_dir) as server:
            req = {"id": 1, "method": "tools/call", "params": {"name": "docs"}}
            for version in (None, "1.0"):
                self.assertEqual(server.handle_message(req | {"jsonrpc": version})["error"]["code"], -32600)
            req["jsonrpc"] = "2.0"
            for value in (False, 0, "", [], None):
                req["params"]["arguments"] = value
                self.assertEqual(server.handle_message(req)["error"]["code"], -32602)
            for tool, args in (("search", {"query": "a\x00b"}), ("outline", {"query": "\ud800"}),
                               ("page", {"doc_id": "doc_rm", "pdf_page": 2**63}),
                               ("outline", {"max_level": str(2**63)})):
                with self.assertRaises(ValueError):
                    server.call_tool(tool, args)

    def test_frame_limits_parse_recovery_and_surrogate(self):
        def serve(data):
            out = io.BytesIO()
            with DatabookServer(self.index_dir) as server:
                server.serve_streams(io.BytesIO(data), out, io.StringIO())
            return out.getvalue()

        for value in (b"16777217", b"9" * 5000, b"-1", b"4\r\nContent-Length: 4", b"5"):
            response, = _decode_content_length_stream(serve(b"Content-Length: " + value + b"\r\n\r\n{}"))
            self.assertEqual(response["error"]["code"], -32700)
        data = (b'{"id":' + b'9' * 6000 + b'}\n{bad\nNaN\n'
                b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n')
        messages = [json.loads(line) for line in serve(data).splitlines()]
        self.assertEqual([m["error"]["code"] for m in messages[:-1]], [-32700] * 3)
        self.assertEqual(messages[-1]["id"], "\ufffd")
        self.assertEqual(messages[-1]["result"], {})

    def test_like_literals_and_combined_limit(self):
        with closing(sqlite3.connect(self.db_path)) as con:
            for i, title in enumerate(("ab", "a_b", "a%b", "a\\b")):
                con.execute("INSERT INTO examples(id,title) VALUES (?,?)", (str(i), title))
                con.execute("INSERT INTO outline(doc_id,ord,level,title,page_start,page_end) "
                            "VALUES ('sample',?,1,?,1,1)", (i, title))
            con.execute("INSERT INTO records(kind,key,payload_json) VALUES ('field','FLAG_01','{}')")
            con.execute("INSERT INTO symbols(symbol,doc_id,pdf_page) VALUES ('FLAG_01','sample',1)")
            con.commit()
        with DatabookServer(self.index_dir) as server:
            for tool in ("outline", "examples"):
                for query in ("a_b", "a%b", "a\\b"):
                    self.assertEqual(server.call_tool(tool, {"query": query})["count"], 1)
            for limit in (1, 2):
                result = server.call_tool("lookup", {"key": "FLAG_01", "limit": limit})
                self.assertEqual(result["total_count"], limit)


class PageRegressionTests(unittest.TestCase):
    def test_license_text(self):
        text = (_SRC_DIR.parent / "LICENSE").read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(),
                         "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30")

    def test_page_numbers_symbols_and_rows(self):
        for values in (["31", "32"], ["1/2"] * 5, ["31", "32", "33", "99"]):
            pages = prepare_pages([ExtractedPage(i, f"Body {i}\n{v}", 0)
                                   for i, v in enumerate(values, 1)])
            for page, value in zip(pages, values):
                self.assertIn(value, page.body)
                self.assertIsNone(page.printed_page)
        pages = prepare_pages([ExtractedPage(i, f"CTRL0.EN_BIT.\nBody {i}\n{i}", 0)
                               for i in range(1, 5)])
        self.assertEqual([p.printed_page for p in pages], ["1", "2", "3", "4"])
        self.assertTrue(all("CTRL0.EN_BIT." in p.body for p in pages))
        rows = prepare_pages([ExtractedPage(i, f"Name    Mode\nBody {i}\n12 | 34", 0)
                              for i in range(1, 5)])
        self.assertTrue(all(p.raw == p.body for p in rows))
        self.assertEqual(extract_page_symbols("GPIOA_MODER. CTRL0.EN_BIT. Next."),
                         [("GPIOA_MODER", "ident"), ("CTRL0.EN_BIT", "bitfield")])

    def test_outline_inclusive_boundary(self):
        for start, end, body, expected in [
            (1, 3, "2 Timing\nnext", (2, 1)),
            (1, 3, "prior text\n2 Timing", (3, 1)),
            (1, 3, "See 2 Timing for details", (3, 0)),
            (1, 3, "3 Timing", (3, 0)),
            (3, 2, "2 Timing", (3, 0)),
            (2, 2, "2 Timing", (2, 0)),
        ]:
            outline = [OutlineEntry(1, "1 Intro", start), OutlineEntry(1, "2 Timing", end)]
            entry = compute_outline(outline, 4, {end: body})[0]
            self.assertEqual((entry.page_end, entry.end_exact), expected, body)


if __name__ == "__main__":
    unittest.main()
