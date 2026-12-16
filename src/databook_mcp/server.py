"""Stdlib-only stdio MCP (JSON-RPC 2.0) server for databook-mcp v0.1."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, TextIO

from . import __version__
from .db import get_meta, has_examples, has_lookup_rows, open_readonly, resolve_index_path
from .queries import (
    _FTS_TOKEN_RE,
    _build_fts_match_expr,
    _coerce,
    _escape_like,
    _extract_excerpt,
    _parse_quality_flags,
    query_docs,
    query_examples,
    query_lookup,
    query_outline,
    query_page,
    query_search,
    validate_tool_arguments,
)
from .schema import SCHEMA_VERSION
from .transport import (
    MAX_FRAME_BYTES,
    MAX_HEADER_BYTES,
    FrameError,
    _FrameError,
    _MAX_FRAME,
    _MAX_HEADERS,
    _finite,
    _read_framed_message,
    _write_framed_message,
    decode_json_payload,
    read_framed_message,
    write_framed_message,
)

SERVER_NAME = "databook"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-03-26", "2024-11-05"})
CORE_TOOL_NAMES = ("docs", "outline", "search", "page")


@dataclass(frozen=True)
class ToolEntry:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]

    def to_mcp_spec(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": dict(self.annotations),
        }


def assert_core_tools(registry: Mapping[str, ToolEntry]) -> None:
    """Fail fast if any required core tool is missing or misconfigured."""
    missing = [name for name in CORE_TOOL_NAMES if name not in registry]
    if missing:
        raise RuntimeError(
            f"Required core MCP tool(s) missing from registry: {', '.join(missing)}"
        )
    for name in CORE_TOOL_NAMES:
        entry = registry[name]
        if not callable(entry.handler):
            raise RuntimeError(f"Core MCP tool '{name}' has non-callable handler")
        if not entry.annotations.get("readOnlyHint", False):
            raise RuntimeError(f"Core MCP tool '{name}' must declare readOnlyHint=True")


class DatabookServer:
    """Read-only SQLite/FTS5 MCP server with conditional tool activation."""

    def __init__(self, index_path: str | Path) -> None:
        source = Path(index_path)
        self._directory = source.resolve() if source.is_dir() else None
        self._list_changed = False
        self._reload_failed = False
        self.index_path = resolve_index_path(source)
        self.con, self._tools = self._open(self.index_path)

    def _open(self, path: Path) -> tuple[sqlite3.Connection, dict[str, ToolEntry]]:
        with ExitStack() as cleanup:
            con = open_readonly(path)
            cleanup.callback(con.close)
            if get_meta(con).get("schema_version") != SCHEMA_VERSION:
                raise ValueError("Incompatible index schema. Rebuild the index.")
            con.execute("SELECT quality_counts_json FROM docs LIMIT 0")
            for table in ("pages", "outline", "pages_fts", "records", "symbols", "examples"):
                con.execute(f"SELECT * FROM {table} LIMIT 0")
            tools = self._build_tool_registry(con)
            assert_core_tools(tools)
            cleanup.pop_all()
            return con, tools

    def _refresh(self) -> None:
        if self.con is None:
            raise ValueError("Server is closed")
        if self._directory is None:
            return
        try:
            path = resolve_index_path(self._directory)
            if path != self.index_path:
                con, tools = self._open(path)
                old = self.con
                self._list_changed |= tools.keys() != self._tools.keys()
                self.con, self._tools, self.index_path = con, tools, path
                old.close()
            self._reload_failed = False
        except (OSError, ValueError, sqlite3.Error):
            if not self._reload_failed:
                print("Cannot reload CURRENT. Serving previous index.", file=sys.stderr)
            self._reload_failed = True

    def close(self) -> None:
        if self.con is not None:
            self.con.close()
            self.con = None

    def __enter__(self) -> DatabookServer:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def list_tool_specs(self) -> list[dict[str, Any]]:
        self._refresh()
        return [entry.to_mcp_spec() for entry in self._tools.values()]

    def list_tool_names(self) -> list[str]:
        self._refresh()
        return list(self._tools.keys())

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._refresh()
        return self._call_tool(name, arguments)

    def _call_tool(self, name: str, arguments: Mapping[str, Any] | None) -> dict[str, Any]:
        if name not in self._tools:
            raise KeyError(f"Unknown tool: {name}")
        args = validate_tool_arguments(
            arguments, self._tools[name].input_schema["properties"].keys()
        )
        return self._tools[name].handler(args)

    def _build_tool_registry(self, con: sqlite3.Connection) -> dict[str, ToolEntry]:
        ro = {"readOnlyHint": True}
        registry: dict[str, ToolEntry] = {
            "docs": ToolEntry(
                name="docs",
                description=(
                    "List indexed documents with page counts, extractor metadata, "
                    "and page quality flag summaries."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "role": {
                            "type": "string",
                            "description": "Optional document role filter.",
                        },
                    },
                    "additionalProperties": False,
                },
                annotations=ro,
                handler=self._tool_docs,
            ),
            "outline": ToolEntry(
                name="outline",
                description="Browse section/chapter outline entries from the index.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "doc_id": {
                            "type": "string",
                            "description": "Optional document identifier filter.",
                        },
                        "max_level": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional maximum outline depth level.",
                        },
                        "query": {
                            "type": "string",
                            "description": "Optional case-insensitive substring filter on title/number/tag.",
                        },
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 500,
                            "default": 100,
                            "description": "Maximum number of outline rows to return.",
                        },
                    },
                    "additionalProperties": False,
                },
                annotations=ro,
                handler=self._tool_outline,
            ),
            "search": ToolEntry(
                name="search",
                description=(
                    "Search across all indexed documents by default using exact symbol lookup "
                    "and FTS5 BM25 ranking (preserving '_' and '.' inside identifiers)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query or exact hardware identifier (e.g. CTRL0.EN_BIT).",
                        },
                        "doc_id": {
                            "type": "string",
                            "description": "Optional document filter. Omit to search all documents.",
                        },
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "default": 20,
                            "description": "Maximum number of hits to return.",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                annotations=ro,
                handler=self._tool_search,
            ),
            "page": ToolEntry(
                name="page",
                description=(
                    "Retrieve page text and metadata by physical 1-based pdf_page or by "
                    "document printed_page, explicitly preserving page coordinates and quality_flags."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "doc_id": {
                            "type": "string",
                            "description": "Document identifier.",
                        },
                        "pdf_page": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Physical 1-based PDF page number (mutually exclusive with printed_page).",
                        },
                        "printed_page": {
                            "type": "string",
                            "description": "Document-printed page label (mutually exclusive with pdf_page).",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "default": 0,
                            "description": "Character offset across matches in physical page order.",
                        },
                        "max_chars": {
                            "type": "integer",
                            "minimum": 200,
                            "maximum": 100000,
                            "default": 16000,
                        },
                        "raw": {
                            "type": "boolean",
                            "default": False,
                            "description": "Return raw unnormalized page text instead of cleaned body.",
                        },
                    },
                    "required": ["doc_id"],
                    "additionalProperties": False,
                },
                annotations=ro,
                handler=self._tool_page,
            ),
        }

        if has_lookup_rows(con):
            registry["lookup"] = ToolEntry(
                name="lookup",
                description="Query structured records and extracted symbol definitions.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Key or symbol name to look up.",
                        },
                        "kind": {
                            "type": "string",
                            "description": "Optional record/symbol kind filter.",
                        },
                        "doc_id": {
                            "type": "string",
                            "description": "Optional document filter.",
                        },
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "default": 20,
                        },
                    },
                    "required": ["key"],
                    "additionalProperties": False,
                },
                annotations=ro,
                handler=self._tool_lookup,
            )

        if has_examples(con):
            registry["examples"] = ToolEntry(
                name="examples",
                description="List, search, or read indexed reference examples.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "include_body": {"type": "boolean", "default": False},
                        "id": {
                            "type": "string",
                            "description": "Exact example identifier to fetch full body.",
                        },
                        "query": {
                            "type": "string",
                            "description": "Optional case-insensitive filter on title/summary/body.",
                        },
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "default": 20,
                        },
                    },
                    "additionalProperties": False,
                },
                annotations=ro,
                handler=self._tool_examples,
            )

        return registry

    # --- Tool handler delegates ---------------------------------------------

    def _tool_docs(self, args: dict[str, Any]) -> dict[str, Any]:
        return query_docs(self.con, args)

    def _tool_outline(self, args: dict[str, Any]) -> dict[str, Any]:
        return query_outline(self.con, args)

    def _tool_search(self, args: dict[str, Any]) -> dict[str, Any]:
        return query_search(self.con, args)

    def _tool_page(self, args: dict[str, Any]) -> dict[str, Any]:
        return query_page(self.con, args)

    def _tool_lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        return query_lookup(self.con, args)

    def _tool_examples(self, args: dict[str, Any]) -> dict[str, Any]:
        return query_examples(self.con, args)

    # --- JSON-RPC 2.0 protocol dispatcher -----------------------------------

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._jsonrpc_error(None, -32600, "Invalid Request")

        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")

        if isinstance(req_id, bool) or not isinstance(req_id, (str, int, float, type(None))):
            return self._jsonrpc_error(None, -32600, "Invalid request id")
        if not isinstance(method, str):
            return self._jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        # Notifications have no id and produce no response
        if not has_id:
            return None

        self._refresh()
        if method == "initialize":
            client_ver = params.get("protocolVersion") if isinstance(params, dict) else None
            negotiated = (
                client_ver
                if isinstance(client_ver, str) and client_ver in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return self._jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": True}},
                    "instructions": (
                        "Start with docs and outline. Use search or lookup to locate terms, "
                        "then read page. Cite pdf_page and printed_page when present and "
                        "report quality_flags."
                    ),
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                },
            )

        if method == "ping":
            return self._jsonrpc_result(req_id, {})

        if method == "tools/list":
            return self._jsonrpc_result(req_id, {"tools": [t.to_mcp_spec() for t in self._tools.values()]})

        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return self._jsonrpc_error(req_id, -32602, "Invalid params: 'name' string required")
            tool_name = params["name"]
            tool_args = params.get("arguments", {})
            if not isinstance(tool_args, dict):
                return self._jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object")
            if tool_name not in self._tools:
                return self._jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")
            try:
                result_obj = self._call_tool(tool_name, tool_args)
            except ValueError as exc:
                return self._jsonrpc_result(
                    req_id,
                    {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                )
            except Exception as exc:
                return self._jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

            return self._jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result_obj, ensure_ascii=False, separators=(",", ":")),
                        }
                    ],
                    "isError": False,
                },
            )

        return self._jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    # --- Dual-framing stdio loop --------------------------------------------

    def serve_streams(
        self,
        in_stream: BinaryIO,
        out_stream: BinaryIO,
        err_stream: TextIO | None = None,
    ) -> None:
        """Serve JSON-RPC 2.0 over binary streams with dual framing.

        Supports newline-delimited JSON by default and automatically switches
        to Content-Length framing for any message delivered with headers.
        """
        err = err_stream if err_stream is not None else sys.stderr
        while True:
            try:
                payload, use_content_length = read_framed_message(in_stream)
            except FrameError as exc:
                resp = self._jsonrpc_error(None, -32700, f"Parse error: {exc}")
                write_framed_message(out_stream, resp, use_content_length=exc.framed)
                # Never interpret bytes inside a rejected frame as a new call.
                break
            if payload is None:
                break
            try:
                msg = decode_json_payload(payload)
            except (ValueError, RecursionError) as exc:
                print(f"[databook-mcp] parse error: {exc}", file=err, flush=True)
                resp = self._jsonrpc_error(None, -32700, f"Parse error: {exc}")
                write_framed_message(out_stream, resp, use_content_length=use_content_length)
                continue

            resp = self.handle_message(msg)
            if self._list_changed:
                write_framed_message(
                    out_stream,
                    {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"},
                    use_content_length=use_content_length,
                )
                self._list_changed = False
            if resp is not None:
                write_framed_message(out_stream, resp, use_content_length=use_content_length)

    def serve_stdio(self) -> int:
        try:
            # Own the buffer, not the descriptor. A failed flush on the global
            # stdout buffer would be retried at shutdown, changing exit to 120.
            fd = sys.stdout.fileno()
            with open(fd, "wb", closefd=False) as output:
                self.serve_streams(sys.stdin.buffer, output, sys.stderr)
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        except OSError as exc:
            # The Windows CRT maps a disconnected pipe to EINVAL.
            if not (
                os.name == "nt"
                and exc.errno == errno.EINVAL
                and stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
            ):
                raise
        return 0


__all__ = [
    "CORE_TOOL_NAMES",
    "DEFAULT_PROTOCOL_VERSION",
    "DatabookServer",
    "FrameError",
    "MAX_FRAME_BYTES",
    "MAX_HEADER_BYTES",
    "SERVER_NAME",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "ToolEntry",
    "_FTS_TOKEN_RE",
    "_FrameError",
    "_MAX_FRAME",
    "_MAX_HEADERS",
    "_build_fts_match_expr",
    "_coerce",
    "_escape_like",
    "_extract_excerpt",
    "_finite",
    "_parse_quality_flags",
    "_read_framed_message",
    "_write_framed_message",
    "assert_core_tools",
    "decode_json_payload",
    "query_docs",
    "query_examples",
    "query_lookup",
    "query_outline",
    "query_page",
    "query_search",
    "read_framed_message",
    "validate_tool_arguments",
    "write_framed_message",
]
