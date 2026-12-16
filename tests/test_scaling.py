"""Regression checks for serving cost, page preparation and offline operation."""

import ast
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from databook_mcp import cli
from databook_mcp.db import resolve_index_path
from databook_mcp.extractors import ExtractedPage, OutlineEntry, _restore_pdfium_column_gaps
from databook_mcp.pageprep import compute_outline, compute_page_headings, prepare_pages
from databook_mcp.schema import init_schema
from databook_mcp.server import DatabookServer


class ServingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.db = self.directory / "sample.sqlite"
        self.pointer = self.directory / "CURRENT"
        self.pointer.write_text(self.db.name)
        with closing(sqlite3.connect(self.db)) as con:
            init_schema(con)
            con.execute("INSERT INTO docs(doc_id,sha256,page_count,extractor) VALUES ('d','abc',30,'test')")
            for i in range(1, 31):
                body = "GPIOA_MODER " + "reference " * 40
                if i == 29:
                    body = "GPIOA_MODER definition GPIOA_MODER pre charge GPIOA_MODER"
                heading = "Register definitions" if i == 29 else "General reference"
                con.execute("INSERT INTO outline(doc_id,ord,level,title,page_start,page_end) "
                            "VALUES ('d',?,1,?,?,?)", (i, heading, i, i))
                con.execute("INSERT INTO pages(doc_id,pdf_page,printed_page,body,raw,outline_ord) "
                            "VALUES ('d',?,?,?,?,?)", (i, "iv" if i <= 2 else str(i), body, "α" * 17000, i))
                con.execute("INSERT INTO pages_fts(doc_id,pdf_page,heading,body) VALUES ('d',?,?,?)",
                            (i, heading, body))
                con.execute("INSERT INTO symbols(symbol,doc_id,pdf_page) VALUES ('GPIOA_MODER','d',?)", (i,))
            con.execute("INSERT INTO records(kind,key,payload_json) VALUES ('reg','GPIOA_MODER','{}')")
            con.execute("INSERT INTO records(kind,key,payload_json) VALUES ('reg','GPIOA_MODER_2','{}')")
            con.executemany("INSERT INTO examples(id,title,body) VALUES (?,?,?)",
                            [(key, key, "αβ" * 100) for key in ("a", "b")])
            con.commit()
        self.server = DatabookServer(self.directory)
        self.addCleanup(self.server.close)
        self.call = self.server.call_tool

    def test_actual_query_plans(self):
        con = self.server.con

        def plans(tool, **args):
            statements = []
            con.set_trace_callback(statements.append)
            try:
                self.call(tool, args)
            finally:
                con.set_trace_callback(None)
            selects = [q for q in statements if q.lstrip().upper().startswith("SELECT")]
            self.assertTrue(selects)
            plan = "\n".join(r[3] for q in selects for r in con.execute("EXPLAIN QUERY PLAN " + q))
            self.assertNotRegex(plan, r"(?i)\bSCAN (pages|records|symbols)\b")
            return " ".join(selects), plan

        docs, _ = plans("docs")
        self.assertNotRegex(docs, r"(?i)\bpages\b")
        _, plan = plans("page", doc_id="d", printed_page="iv")
        self.assertIn("SEARCH pages USING INDEX idx_pages_doc_printed (doc_id=? AND printed_page=?)", plan)
        self.assertNotIn("TEMP B-TREE", plan)
        self.assertEqual([r[2] for r in con.execute("PRAGMA index_info(idx_pages_doc_printed)")],
                         ["doc_id", "printed_page", "pdf_page"])
        queries, plan = plans("lookup", key="gpioa_moder", limit=2)
        self.assertNotIn(" LIKE ", queries)
        self.assertIn("SEARCH records USING INDEX idx_records_key", plan)
        self.assertIn("SEARCH symbols USING INDEX idx_symbols_symbol", plan)

    def test_compact_content_and_windows(self):
        base = dict(doc_id="d", pdf_page=1, raw=True)
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "page", "arguments": base}}
        response = self.server.handle_message(req)["result"]
        self.assertNotIn("structuredContent", response)
        self.assertEqual(len(response["content"]), 1)
        text = response["content"][0]["text"]
        page = json.loads(text)
        self.assertEqual(text, json.dumps(page, ensure_ascii=False, separators=(",", ":")))
        self.assertNotIn("matches", page)
        self.assertEqual(page["text"], "α" * 16000)
        self.assertTrue(page["truncated"])
        self.assertEqual(page["total_chars"], 17000)
        tail = self.call("page", dict(base, offset=page["next_offset"]))
        self.assertEqual(tail["text"], "α" * 1000)
        self.assertFalse(tail["truncated"])
        self.assertNotIn("next_offset", tail)
        multi = self.call("page", dict(doc_id="d", printed_page="iv", max_chars=200, offset=400))
        self.assertNotIn("text", multi)
        self.assertTrue(multi["truncated"])
        self.assertEqual(multi["next_offset"], 600)
        self.assertEqual([len(p["text"]) for p in multi["matches"]], [12, 188])
        for extra in (dict(max_chars=199), dict(max_chars=100001), dict(offset=-1), dict(offset=True)):
            with self.assertRaises(ValueError):
                self.call("page", base | extra)
        req["params"]["arguments"] = dict(base, offest=1)
        error = self.server.handle_message(req)["result"]
        self.assertTrue(error["isError"])
        self.assertIn("Unknown argument(s)", error["content"][0]["text"])

    def test_search_and_offsets(self):
        for query in ("GPIOA_MODER.", "gpioa_moder", "pre-charge"):
            hit = self.call("search", dict(query=query, limit=1))["hits"][0]
            self.assertEqual(hit["pdf_page"], 29)
            self.assertEqual(hit["heading"], "Register definitions")
            if query != "pre-charge":
                self.assertEqual(hit["match_source"], "symbol+fts")
        query = dict(query="GPIOA_MODER")
        hits = self.call("search", query)["hits"]
        self.assertEqual(self.call("search", dict(query, offset=1, limit=1))["hits"], hits[1:2])
        self.assertEqual(self.call("outline", dict(offset=1, limit=1))["entries"][0]["ord"], 2)
        args = dict(key="gpioa_moder", limit=1)
        self.assertEqual(self.call("lookup", dict(args, offset=1))["symbols"][0]["pdf_page"], 1)
        self.assertEqual(self.call("lookup", dict(args, offset=31))["records"][0]["key"], "GPIOA_MODER_2")
        example = self.call("examples", dict(offset=1, query="β"))["examples"][0]
        self.assertEqual(example, dict(id="b", title="b", path=None, summary="", body_chars=200))
        for args in (dict(id="a"), dict(include_body=True)):
            self.assertEqual(self.call("examples", args)["examples"][0]["body"], "αβ" * 100)

    def test_invalid_pointer_keeps_last_good_handle(self):
        with redirect_stderr(io.StringIO()) as err:
            for bad in ("../bad", "foo/bar", "foo\\bar", "x:y", "bad..name", str(self.db)):
                self.pointer.write_text(bad)
                with self.assertRaises(ValueError):
                    resolve_index_path(self.directory)
            self.assertEqual(self.call("docs")["total_docs"], 1)
            self.assertNotIn(str(self.directory), err.getvalue())

    def test_process_exit_on_disconnected_stdout(self):
        command = [sys.executable, "-I", "-B", "-c",
                   "import sys; sys.path.insert(0, sys.argv.pop(1)); "
                   "from databook_mcp.cli import main; sys.exit(main())",
                   str(SRC), "serve", "--index", str(self.db)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            process.stdout.close()
            process.stdin.write(b'{"jsonrpc":"2.0","method":"tools/list","id":1}\n')
            process.stdin.close()
            try:
                self.assertEqual(process.wait(timeout=10), 0)
                self.assertEqual(process.stderr.read(), b"")
            finally:
                if process.poll() is None:
                    process.kill()

    def test_clean_exit_and_cli_errors(self):
        for exc in (KeyboardInterrupt(), BrokenPipeError()):
            with patch.object(self.server, "serve_streams", side_effect=exc):
                self.assertEqual(self.server.serve_stdio(), 0)
        for exc in (sqlite3.OperationalError("invalid"), PermissionError("busy")):
            with patch.object(cli, "get_index_status", side_effect=exc), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(["status", "--index", "test"]), 1)
                self.assertEqual(err.getvalue(), f"error: {exc}\n")
        self.server.close()
        self.assertIsNone(self.server.con)


class OfflineAndPreparationTests(unittest.TestCase):
    def test_offline_imports(self):
        forbidden = set("socket socketserver urllib http ssl ftplib smtplib webbrowser xmlrpc "
                        "requests httpx aiohttp telnetlib poplib imaplib asyncio httpcore urllib3".split())
        violations = []
        files = list((SRC / "databook_mcp").rglob("*.py"))
        self.assertTrue(files)
        for path in files:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                if any(name.partition(".")[0] in forbidden for name in names):
                    violations.append((path.name, node.lineno))
        self.assertEqual(violations, [])

    def test_three_columns_after_missing_pair(self):
        class Page:
            def count_rects(self):
                return 5

            def get_rect(self, i):
                x, y = (i * 60, 20) if i < 2 else ((i - 2) * 60, 0)
                return x, y, x + 12, y + 10

            def get_text_bounded(self, x, y, *_):
                return "missing" if y > 0 else "ABC"[round(x / 60)]

        self.assertEqual(_restore_pdfium_column_gaps(Page(), "intro\nA B C\nlast"),
                         "intro\nA        B        C\nlast")

    def test_5000_pages(self):
        pages = [ExtractedPage(i, "Manual\n" + "Technical data and configuration\n" * 38
                               + f"Page {i}", 0) for i in range(1, 5001)]
        entries = [OutlineEntry(1, f"{i} Registers", i) for i in range(1, 5001)]
        outline = compute_outline(entries, len(pages), {})
        start = time.perf_counter()
        prepared = prepare_pages(pages, outline)
        headings = compute_page_headings(outline, len(pages))
        elapsed = time.perf_counter() - start
        print(f"5000 pages, 200000 lines, 5000 outline entries: {elapsed:.4f}s")
        self.assertLessEqual(elapsed, 0.5)
        self.assertEqual(prepared[-1].heading, headings[5000])
        self.assertEqual(headings[5000], "5000 Registers")
