"""Command-line interface for databook-mcp."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .db import get_index_status
from .server import DatabookServer


def _resolve_cli_index(index_arg: str | None) -> Path:
    raw = index_arg or os.environ.get("DATABOOK_INDEX")
    if not raw:
        raise ValueError("Index path is required via --index PATH or DATABOOK_INDEX")
    return Path(raw)


def _parse_call_args(items: list[str]) -> dict[str, Any]:
    if not items:
        return {}
    if len(items) == 1 and items[0].lstrip().startswith("{"):
        parsed = json.loads(items[0])
        if not isinstance(parsed, dict):
            raise ValueError("JSON tool arguments must decode to an object")
        return parsed

    result: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Expected key=value pair or JSON object, got: {item!r}")
        key, raw_val = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Empty key in argument: {item!r}")
        stripped = raw_val.strip()
        if stripped.startswith(("{", "[", '"')):
            try:
                val: Any = json.loads(stripped)
            except json.JSONDecodeError:
                val = raw_val
        else:
            val = raw_val
        result[key] = val
    return result


def _cmd_serve(args: argparse.Namespace) -> int:
    index_path = _resolve_cli_index(args.index)
    with DatabookServer(index_path) as server:
        return server.serve_stdio()


def _cmd_status(args: argparse.Namespace) -> int:
    index_path = _resolve_cli_index(args.index)
    status = get_index_status(index_path)
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def _cmd_tools(args: argparse.Namespace) -> int:
    index_path = _resolve_cli_index(args.index)
    with DatabookServer(index_path) as server:
        print(json.dumps(server.list_tool_specs(), ensure_ascii=False, indent=2))
    return 0


def _cmd_call(args: argparse.Namespace) -> int:
    index_path = _resolve_cli_index(args.index)
    tool_args = _parse_call_args(args.args)
    with DatabookServer(index_path) as server:
        result = server.call_tool(args.tool, tool_args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    # Lazy import build pipeline so serving commands stay strictly stdlib-only.
    from .builder import ShrinkGuardError, build_index
    from .extractors import ExtractionError

    try:
        summary = build_index(
            source=args.source,
            out=args.out,
            extractor=args.extractor,
            manifest=args.manifest,
            doc_id=args.doc_id,
            title=args.title,
            role=args.role,
            revision=args.revision,
            no_incremental=args.no_incremental,
            allow_shrink=args.allow_shrink,
            keep=args.keep,
            force_unlock=args.force_unlock,
        )
    except ShrinkGuardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ExtractionError, ImportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="databook",
        description="Page-pinned full-text & outline MCP server for technical manuals.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the stdio JSON-RPC 2.0 MCP server.")
    p_serve.add_argument("--index", help="Path to index directory (with CURRENT) or SQLite file.")
    p_serve.set_defaults(func=_cmd_serve)

    p_status = sub.add_parser("status", help="Inspect index metadata, table counts, and active tools.")
    p_status.add_argument("--index", help="Path to index directory (with CURRENT) or SQLite file.")
    p_status.set_defaults(func=_cmd_status)

    p_tools = sub.add_parser("tools", help="Print active MCP tool schemas for the index.")
    p_tools.add_argument("--index", help="Path to index directory (with CURRENT) or SQLite file.")
    p_tools.set_defaults(func=_cmd_tools)

    p_call = sub.add_parser("call", help="Invoke a single MCP tool locally and print JSON output.")
    p_call.add_argument("tool", help="Tool name (docs, outline, search, page, lookup, examples).")
    p_call.add_argument("args", nargs="*", help="Tool arguments as key=value pairs or a single JSON object.")
    p_call.add_argument("--index", help="Path to index directory (with CURRENT) or SQLite file.")
    p_call.set_defaults(func=_cmd_call)

    p_build = sub.add_parser("build", help="Build or update a databook SQLite/FTS5 index from PDFs.")
    p_build.add_argument("--source", required=True, help="Input PDF file or directory.")
    p_build.add_argument("--out", required=True, help="Output index directory.")
    p_build.add_argument(
        "--extractor",
        choices=("auto", "pypdfium2", "pypdf"),
        default="auto",
        help="PDF text extractor backend.",
    )
    p_build.add_argument(
        "--manifest",
        help="Optional JSON manifest with per-doc metadata, records, and examples.",
    )
    p_build.add_argument("--doc-id", help="Optional explicit document identifier (single PDF).")
    p_build.add_argument("--title", help="Optional document title override (single PDF).")
    p_build.add_argument("--role", help="Optional document role tag (single PDF).")
    p_build.add_argument("--revision", help="Optional document revision string (single PDF).")
    p_build.add_argument(
        "--no-incremental",
        action="store_true",
        help="Disable SHA-256 incremental reuse and re-parse all PDFs.",
    )
    p_build.add_argument(
        "--allow-shrink",
        action="store_true",
        help="Allow total page count to drop by more than 5%% vs CURRENT.",
    )
    p_build.add_argument(
        "--keep",
        type=int,
        default=2,
        help="Number of recent SQLite index files to retain (default: 2).",
    )
    p_build.add_argument(
        "--force-unlock", action="store_true",
        help="Replace an existing build lock even if its owner is active or unknown.",
    )
    p_build.set_defaults(func=_cmd_build)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
