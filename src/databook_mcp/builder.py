"""Incremental, atomic SQLite/FTS5 index builder for databook-mcp."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import get_meta, open_readonly, resolve_index_path
from .extractors import extract_pdf, resolve_extractor
from .pageprep import (
    PAGEPREP_VERSION,
    NormalizedOutlineEntry,
    compute_outline,
    compute_page_headings,
    extract_page_captions,
    extract_page_symbols,
    normalize_for_fts,
    prepare_pages,
)
from .schema import SCHEMA_VERSION, init_schema

_DUP_DOWNLOAD_RE = re.compile(r"\s\(\d+\)$")
_DOC_ID_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class ShrinkGuardError(RuntimeError):
    """Raised when a new index shrinks by more than 5% vs CURRENT without --allow-shrink."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_duplicate_download_copy(path: Path) -> bool:
    return _DUP_DOWNLOAD_RE.search(path.stem) is not None


def _discover_pdfs(source: Path) -> tuple[list[Path], Path]:
    if not source.exists():
        raise FileNotFoundError(f"Source path does not exist: {source}")
    if source.is_file():
        if source.suffix.lower() != ".pdf":
            raise ValueError(f"Source file is not a PDF: {source}")
        return [source.resolve()], source.resolve().parent

    if not source.is_dir():
        raise ValueError(f"Source path is neither a file nor a directory: {source}")

    root = source.resolve()
    pdfs: list[Path] = []
    for item in root.rglob("*"):
        if not item.is_file():
            continue
        if item.suffix.lower() != ".pdf":
            continue
        if _is_duplicate_download_copy(item):
            continue
        pdfs.append(item.resolve())

    pdfs.sort(key=lambda p: p.relative_to(root).as_posix().lower())
    if not pdfs:
        raise FileNotFoundError(f"No PDF files found under directory: {source}")
    return pdfs, root


def _infer_role_from_filename(filename: str) -> tuple[str | None, str | None]:
    low = filename.lower()
    if "errata" in low:
        return "errata", "filename-guess"
    if "datasheet" in low or "data_sheet" in low or "data-sheet" in low:
        return "datasheet", "filename-guess"
    if "manual" in low or "reference" in low:
        return "manual", "filename-guess"
    return None, None


def _make_doc_id(relative: Path) -> str:
    # Keep ordinary root-level IDs. Nested paths always use their own slug
    # and digest, even when another same-named PDF has not been added yet.
    raw = relative.with_suffix("").as_posix()
    slug = _DOC_ID_SANITIZE_RE.sub("_", raw).strip("_") or "doc"
    if slug == raw:
        return slug
    digest = hashlib.sha256(raw.encode()).hexdigest()[:12]
    return f"{slug}_{digest}"


def _load_manifest(
    manifest_path: Path | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    if manifest_path is None:
        return [], [], []
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest file not found: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in manifest {manifest_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Manifest root must be a JSON object: {manifest_path}")

    docs = data.get("docs", [])
    records = data.get("records", [])
    examples = data.get("examples", [])
    if not isinstance(docs, list):
        raise ValueError("Manifest 'docs' field must be a list")
    if not isinstance(records, list):
        raise ValueError("Manifest 'records' field must be a list")
    if not isinstance(examples, list):
        raise ValueError("Manifest 'examples' field must be a list")
    return docs, records, examples


def _manifest_by_path(
    pdfs: list[Path], entries: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    names = Counter(pdf.name.casefold() for pdf in pdfs)
    by_path = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            raise ValueError("Manifest document requires a file path")
        key = entry["file"].strip().replace("\\", "/").casefold()
        if not key or key in by_path:
            raise ValueError(f"Empty or duplicate manifest path: {key!r}")
        if names[key] > 1:
            raise ValueError(f"Ambiguous manifest filename: {key}. Use source-relative paths.")
        by_path[key] = entry
    return by_path


def _open_previous_index(out_dir: Path) -> tuple[sqlite3.Connection | None, int | None]:
    pointer = out_dir / "CURRENT"
    try:
        pointer.lstat()
    except FileNotFoundError:
        if any(p.suffix.lower() in {".sqlite", ".sqlite3", ".db"} for p in out_dir.iterdir()):
            raise ValueError("Missing CURRENT with existing database")
        return None, None
    path = resolve_index_path(out_dir)
    if not re.fullmatch(r"databook_index\.[\w.-]+\.sqlite", path.name):
        raise ValueError("Invalid CURRENT filename")
    with ExitStack() as cleanup:
        prev = cleanup.enter_context(closing(open_readonly(path)))
        if get_meta(prev).get("schema_version") != SCHEMA_VERSION:
            raise ValueError("Incompatible CURRENT schema")
        if prev.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Damaged CURRENT database")
        prev.execute("SELECT origin FROM records LIMIT 0")
        prev.execute("SELECT pdf_title FROM docs LIMIT 0")
        for table in ("outline", "symbols", "pages", "pages_fts", "examples"):
            prev.execute(f"SELECT * FROM {table} LIMIT 0")
        total, minimum = prev.execute("SELECT SUM(page_count), MIN(page_count) FROM docs").fetchone()
        if not isinstance(minimum, int) or minimum < 1 or not isinstance(total, int):
            raise ValueError("Invalid CURRENT page counts")
        cleanup.pop_all()
        return prev, total


def _can_reuse_doc(
    prev_con: sqlite3.Connection,
    *,
    doc_id: str,
    sha256: str,
    filename: str,
    extractor: tuple[str, str],
    title_override: str | None,
    desired_role: str | None,
    desired_role_source: str | None,
    desired_revision: str | None,
) -> sqlite3.Row | None:
    row = prev_con.execute("SELECT * FROM docs WHERE doc_id = ?", (doc_id,)).fetchone()
    if row is None or extractor[1] == "unknown":
        return None
    # The PDF title comes from the same bytes and extractor, independently
    # of any CLI/manifest title that was supplied on the previous build.
    title = title_override or row["pdf_title"] or Path(filename).stem
    expected = (sha256, filename, title, desired_role, desired_role_source, desired_revision, *extractor)
    fields = ("sha256", "filename", "title", "role", "role_source", "revision", "extractor", "extractor_version")
    if tuple(row[field] for field in fields) != expected:
        return None
    if row["pageprep_version"] != PAGEPREP_VERSION:
        return None
    # Builder assigns the same rowid to a page and its FTS entry. Check
    # completeness by point probes, never by filtering an UNINDEXED column.
    count = prev_con.execute(
        """SELECT COUNT(*) FROM pages p CROSS JOIN pages_fts f
           WHERE p.doc_id = ? AND f.rowid = p.id AND f.doc_id = p.doc_id
             AND f.pdf_page = p.pdf_page""", (doc_id,)
    ).fetchone()[0]
    if count != row["page_count"]:
        return None
    return row


def _copy_doc_from_previous(
    prev_con: sqlite3.Connection,
    new_con: sqlite3.Connection,
    doc_id: str,
) -> None:
    # Both connections have the same validated schema. Generate fresh page
    # ids because earlier documents may have grown or moved in this build.
    new_con.executemany(
        "INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        prev_con.execute("SELECT * FROM docs WHERE doc_id=?", (doc_id,)),
    )
    new_con.executemany(
        "INSERT INTO pages(doc_id,pdf_page,printed_page,body,raw,header,quality_flags,outline_ord) "
        "VALUES (?,?,?,?,?,?,?,?)",
        prev_con.execute(
            "SELECT doc_id,pdf_page,printed_page,body,raw,header,quality_flags,outline_ord "
            "FROM pages WHERE doc_id=? ORDER BY pdf_page", (doc_id,)),
    )
    new_con.executemany(
        "INSERT INTO outline VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        prev_con.execute("SELECT * FROM outline WHERE doc_id=? ORDER BY ord", (doc_id,)),
    )
    new_con.executemany(
        "INSERT INTO symbols(symbol,doc_id,pdf_page,kind) VALUES (?,?,?,?)",
        prev_con.execute("SELECT symbol,doc_id,pdf_page,kind FROM symbols WHERE doc_id=?", (doc_id,)),
    )
    new_con.executemany(
        "INSERT INTO records(kind,key,doc_id,pdf_page,payload_json,origin) VALUES (?,?,?,?,?,?)",
        prev_con.execute(
            "SELECT kind,key,doc_id,pdf_page,payload_json,origin FROM records "
            "WHERE doc_id=? AND origin='caption' AND kind IN ('table','figure')", (doc_id,)),
    )
    outline = [NormalizedOutlineEntry(*r) for r in new_con.execute(
        "SELECT ord,level,number,tag,title,page_start,page_end,end_exact,parent_ord,root_ord "
        "FROM outline WHERE doc_id=? ORDER BY ord", (doc_id,))]
    count = new_con.execute("SELECT page_count FROM docs WHERE doc_id=?", (doc_id,)).fetchone()[0]
    headings = compute_page_headings(outline, count)
    _index_text(new_con, doc_id, headings)


def _index_text(con: sqlite3.Connection, doc_id: str, headings: dict[int, str]) -> None:
    starts = {r[0] for r in con.execute("SELECT page_start FROM outline WHERE doc_id=?", (doc_id,))}
    rows = con.execute(
        "SELECT id,pdf_page,header,body FROM pages WHERE doc_id=? ORDER BY pdf_page", (doc_id,))
    con.executemany(
        "INSERT INTO pages_fts(rowid,doc_id,pdf_page,heading,body,section_start) VALUES (?,?,?,?,?,?)",
        ((rowid, doc_id, page, normalize_for_fts(headings.get(page) or header),
          normalize_for_fts(body), page in starts) for rowid, page, header, body in rows),
    )


def _prune_old_indices(out_dir: Path, active_name: str, keep: int) -> list[str]:
    candidates = [p for p in out_dir.glob("databook_index.*.sqlite")
                  if p.name != active_name and p.is_file()]
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    skipped = []
    for path in candidates[keep - 1:]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            skipped.append(path.name)
    return skipped


def _pid_exited(pid: int) -> bool:
    """Unknown or inaccessible processes must never trigger automatic eviction."""
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER (no such pid)
    try:
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value != 259
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _lock_transition(lock: Path):
    # Serialize read/check/unlink/create across competing reclaimers. Keep this
    # empty file stable so all processes lock the same inode, even after a crash.
    with lock.with_suffix(".guard").open("a+b") as guard:
        if os.name == "nt":
            import msvcrt
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(guard, fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the advisory lock.


def _owns_lock(lock: Path, token: bytes) -> bool:
    try:
        return lock.read_bytes() == token
    except FileNotFoundError:
        return False


@contextmanager
def _build_lock(lock: Path, build_id: str, force: bool):
    token = json.dumps({"pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat(),
                        "build_id": build_id}).encode()
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with _lock_transition(lock):
        try:
            fd = os.open(lock, flags, 0o600)
        except FileExistsError:
            if not force:
                try:
                    owner = json.loads(lock.read_bytes())
                except (ValueError, UnicodeError):
                    owner = None
                if not isinstance(owner, dict) or not _pid_exited(owner.get("pid")):
                    raise ValueError("Build lock owner is active or unknown. Check before using --force-unlock.") from None
            lock.unlink(missing_ok=True)
            fd = os.open(lock, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(token)
        except OSError:
            lock.unlink(missing_ok=True)
            raise
    try:
        yield token
    finally:
        with _lock_transition(lock):
            if _owns_lock(lock, token):
                lock.unlink(missing_ok=True)


def _replace_current(source: Path, target: Path) -> None:
    for delay in (0.02, 0.04, 0.08, 0.15, 0.25, 0.4):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(source, target)


def build_index(
    *,
    source: str | Path,
    out: str | Path,
    extractor: str = "auto",
    manifest: str | Path | None = None,
    doc_id: str | None = None,
    title: str | None = None,
    role: str | None = None,
    revision: str | None = None,
    no_incremental: bool = False,
    allow_shrink: bool = False,
    keep: int = 2,
    force_unlock: bool = False,
) -> dict[str, Any]:
    """Build or incrementally update a databook SQLite/FTS5 index atomically."""
    if keep < 1:
        raise ValueError("--keep must be >= 1")

    source_path = Path(source)
    out_dir = Path(out)
    pdfs, source_root = _discover_pdfs(source_path)

    single_pdf_flags = [
        flag
        for flag, val in (
            ("--doc-id", doc_id),
            ("--title", title),
            ("--role", role),
            ("--revision", revision),
        )
        if val is not None
    ]
    if len(pdfs) > 1 and single_pdf_flags:
        joined = ", ".join(single_pdf_flags)
        raise ValueError(
            f"{joined} can only be specified when indexing a single PDF; "
            "use --manifest for multi-PDF directory builds"
        )

    manifest_docs, manifest_records, manifest_examples = _load_manifest(
        Path(manifest) if manifest is not None else None
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    by_path = _manifest_by_path(pdfs, manifest_docs)
    preferred = resolve_extractor(extractor)
    lock = out_dir / ".build.lock"
    with ExitStack() as cleanup:
        short_rand = secrets.token_hex(4)
        build_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + short_rand
        token = cleanup.enter_context(_build_lock(lock, build_id, force_unlock))
        previous = cleanup.enter_context(ExitStack())
        prev_con = old_total_pages = None
        if not (no_incremental and allow_shrink):
            try:
                prev_con, old_total_pages = _open_previous_index(out_dir)
            except (ValueError, OSError, sqlite3.Error) as exc:
                raise ValueError(
                    f"Cannot validate CURRENT: {exc}. To replace it explicitly, "
                    "use --no-incremental together with --allow-shrink."
                ) from exc
            if prev_con is not None:
                previous.callback(prev_con.close)

        final_name = f"databook_index.{build_id}.sqlite"
        final_path = out_dir / final_name
        tmp_path = out_dir / f"{final_name}.tmp"

        reused_docs = 0
        parsed_docs = 0
        extractor_counts: dict[str, int] = {}
        used_ids: set[str] = set()

        current_tmp = out_dir / f"CURRENT.{short_rand}.tmp"
        cleanup.callback(tmp_path.unlink, missing_ok=True)
        cleanup.callback(current_tmp.unlink, missing_ok=True)
        with closing(sqlite3.connect(str(tmp_path))) as new_con:
            init_schema(new_con, build_id=build_id)

            for pdf_path in pdfs:
                relative = pdf_path.relative_to(source_root)
                m_entry = by_path.get(relative.as_posix().casefold())
                if m_entry is None:
                    m_entry = by_path.get(pdf_path.name.casefold())

                # Resolve doc_id
                if doc_id is not None:
                    resolved_doc_id = doc_id.strip()
                    if not resolved_doc_id:
                        raise ValueError("--doc-id must not be empty")
                elif m_entry and m_entry.get("doc_id"):
                    resolved_doc_id = str(m_entry["doc_id"]).strip()
                else:
                    resolved_doc_id = _make_doc_id(relative)
                if not resolved_doc_id or resolved_doc_id in used_ids:
                    raise ValueError(f"Empty or duplicate doc_id: {resolved_doc_id!r}")
                used_ids.add(resolved_doc_id)

                # Resolve title override (None means allow PDF metadata / stem fallback)
                title_override: str | None = None
                if title is not None:
                    title_override = title.strip() or None
                elif m_entry and m_entry.get("title"):
                    title_override = str(m_entry["title"]).strip() or None

                # Resolve role & role_source honestly
                if role is not None and role.strip():
                    desired_role: str | None = role.strip()
                    desired_role_source: str | None = "cli"
                elif m_entry and m_entry.get("role"):
                    desired_role = str(m_entry["role"]).strip() or None
                    desired_role_source = "manifest" if desired_role else None
                else:
                    desired_role, desired_role_source = _infer_role_from_filename(pdf_path.name)

                # Resolve revision
                if revision is not None and revision.strip():
                    desired_revision: str | None = revision.strip()
                elif m_entry and m_entry.get("revision"):
                    desired_revision = str(m_entry["revision"]).strip() or None
                else:
                    desired_revision = None

                sha256 = _sha256_file(pdf_path)

                reused_row: sqlite3.Row | None = None
                if not no_incremental and prev_con is not None:
                    reused_row = _can_reuse_doc(
                        prev_con,
                        doc_id=resolved_doc_id,
                        sha256=sha256,
                        filename=pdf_path.name,
                        extractor=preferred,
                        title_override=title_override,
                        desired_role=desired_role,
                        desired_role_source=desired_role_source,
                        desired_revision=desired_revision,
                    )

                if reused_row is not None and prev_con is not None:
                    _copy_doc_from_previous(prev_con, new_con, resolved_doc_id)
                    reused_docs += 1
                    prev_ext = str(reused_row["extractor"])
                    extractor_counts[prev_ext] = extractor_counts.get(prev_ext, 0) + 1
                    continue

                extracted = extract_pdf(pdf_path, backend=preferred[0])
                pages_text_map = {p.pdf_page: p.raw_text for p in extracted.pages}
                norm_outline = compute_outline(extracted.outline, extracted.page_count, pages_text_map)
                prepared_pages = prepare_pages(extracted.pages, norm_outline)

                counts = Counter(flag for page in prepared_pages
                                 for flag in page.quality_flags.split(",") if flag)
                quality = {"indexed_pages": len(prepared_pages),
                           "flagged_pages": sum(bool(p.quality_flags) for p in prepared_pages),
                           "quality_flag_counts": counts}
                final_title = title_override or extracted.pdf_title or pdf_path.stem

                new_con.execute(
                    """
                    INSERT INTO docs(
                        doc_id, title, filename, sha256, page_count,
                        role, role_source, revision, extractor, extractor_version, has_outline, pdf_title,
                        quality_counts_json, pageprep_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_doc_id,
                        final_title,
                        pdf_path.name,
                        sha256,
                        extracted.page_count,
                        desired_role,
                        desired_role_source,
                        desired_revision,
                        extracted.extractor,
                        extracted.extractor_version,
                        1 if norm_outline else 0,
                        extracted.pdf_title,
                        json.dumps(quality),
                        PAGEPREP_VERSION,
                    ),
                )

                new_con.executemany(
                    "INSERT INTO outline(doc_id,ord,level,number,tag,title,page_start,page_end,"
                    "end_exact,parent_ord,root_ord) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    ((resolved_doc_id, e.ord, e.level, e.number, e.tag, e.title,
                      e.page_start, e.page_end, e.end_exact, e.parent_ord, e.root_ord)
                     for e in norm_outline),
                )
                new_con.executemany(
                    "INSERT INTO pages(doc_id,pdf_page,printed_page,body,raw,header,quality_flags,outline_ord) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    ((resolved_doc_id, p.pdf_page, p.printed_page, p.body, p.raw, p.header,
                      p.quality_flags, p.outline_ord) for p in prepared_pages),
                )
                _index_text(new_con, resolved_doc_id, {p.pdf_page: p.heading for p in prepared_pages})
                new_con.executemany(
                    "INSERT OR IGNORE INTO symbols(symbol,doc_id,pdf_page,kind) VALUES (?,?,?,?)",
                    ((sym, resolved_doc_id, p.pdf_page, kind)
                     for p in prepared_pages for sym, kind in extract_page_symbols(p.body)),
                )
                new_con.executemany(
                    "INSERT INTO records(kind,key,doc_id,pdf_page,payload_json,origin) "
                    "VALUES (?,?,?,?,?,'caption')",
                    ((kind, key, resolved_doc_id, p.pdf_page, json.dumps(payload, ensure_ascii=False))
                     for p in prepared_pages
                     for kind, key, payload in extract_page_captions(p.body, p.pdf_page)),
                )

                parsed_docs += 1
                extractor_counts[extracted.extractor] = extractor_counts.get(extracted.extractor, 0) + 1

            # Insert optional manifest records (deduplicating against already copied records)
            if manifest_records:
                existing_recs = {
                    (r[0], r[1], r[2], r[3], r[4])
                    for r in new_con.execute(
                        "SELECT kind, key, doc_id, pdf_page, payload_json FROM records"
                    ).fetchall()
                }
                page_counts = dict(new_con.execute("SELECT doc_id, page_count FROM docs"))
                for item in manifest_records:
                    if not isinstance(item, dict):
                        raise ValueError("Manifest record must be an object")
                    rec_kind = str(item.get("kind", "")).strip()
                    rec_key = str(item.get("key", "")).strip()
                    if not rec_kind or not rec_key:
                        raise ValueError("Manifest record requires non-empty 'kind' and 'key'")
                    rec_doc_id = item.get("doc_id")
                    rec_pdf_page = item.get("pdf_page")
                    if not isinstance(rec_doc_id, str) or rec_doc_id not in page_counts:
                        raise ValueError(f"Unknown manifest record doc_id: {rec_doc_id!r}")
                    if type(rec_pdf_page) is not int or not 1 <= rec_pdf_page <= page_counts[rec_doc_id]:
                        raise ValueError(f"Invalid manifest record pdf_page for {rec_doc_id}")
                    if "payload_json" in item and isinstance(item["payload_json"], str):
                        payload_json = item["payload_json"]
                    else:
                        payload_json = json.dumps(item.get("payload", {}), ensure_ascii=False)
                    sig = (rec_kind, rec_key, rec_doc_id, rec_pdf_page, payload_json)
                    if sig not in existing_recs:
                        new_con.execute(
                            "INSERT INTO records(kind, key, doc_id, pdf_page, payload_json) VALUES (?, ?, ?, ?, ?)",
                            sig,
                        )
                        existing_recs.add(sig)

            if manifest_examples:
                seen_example_ids: set[str] = set()
                for item in manifest_examples:
                    if not isinstance(item, dict):
                        raise ValueError("Manifest example must be an object")
                    raw_id = item.get("id")
                    raw_title = item.get("title")
                    if not isinstance(raw_id, str) or not raw_id.strip():
                        raise ValueError("Manifest example requires non-empty string 'id'")
                    if not isinstance(raw_title, str) or not raw_title.strip():
                        raise ValueError("Manifest example requires non-empty string 'title'")
                    ex_id = raw_id.strip()
                    ex_title = raw_title.strip()
                    if ex_id in seen_example_ids:
                        raise ValueError(f"Duplicate manifest example id: {ex_id!r}")
                    seen_example_ids.add(ex_id)

                    raw_summary = item.get("summary", "")
                    if raw_summary is None:
                        ex_summary = ""
                    elif isinstance(raw_summary, str):
                        ex_summary = raw_summary
                    else:
                        raise ValueError(f"Manifest example 'summary' must be a string for {ex_id!r}")

                    raw_path = item.get("path")
                    if raw_path is None:
                        ex_path: str | None = None
                    elif isinstance(raw_path, str):
                        ex_path = raw_path.strip() or None
                        if ex_path and (ex_path.startswith(("/", "\\")) or ":" in ex_path):
                            raise ValueError("Manifest example path must be relative")
                    else:
                        raise ValueError(f"Manifest example 'path' must be a string for {ex_id!r}")

                    raw_body = item.get("body", "")
                    if raw_body is None:
                        ex_body = ""
                    elif isinstance(raw_body, str):
                        ex_body = raw_body
                    else:
                        raise ValueError(f"Manifest example 'body' must be a string for {ex_id!r}")

                    new_con.execute(
                        "INSERT INTO examples(id, title, summary, path, body) VALUES (?, ?, ?, ?, ?)",
                        (ex_id, ex_title, ex_summary, ex_path, ex_body),
                    )

            new_con.execute("INSERT INTO pages_fts(pages_fts) VALUES ('optimize')")
            new_con.commit()

            doc_count = int(new_con.execute("SELECT COUNT(*) FROM docs").fetchone()[0])
            new_total_pages = int(
                new_con.execute("SELECT COALESCE(SUM(page_count), 0) FROM docs").fetchone()[0]
            )
            symbol_count = int(new_con.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
            record_count = int(new_con.execute("SELECT COUNT(*) FROM records").fetchone()[0])
            example_count = int(new_con.execute("SELECT COUNT(*) FROM examples").fetchone()[0])

            # Shrink guard check before promoting temporary DB
            if (
                old_total_pages is not None
                and old_total_pages > 0
                and not allow_shrink
                and new_total_pages < old_total_pages * 0.95
            ):
                raise ShrinkGuardError(
                    f"Shrink guard blocked index activation: new total pages ({new_total_pages}) "
                    f"< 95% of current index ({old_total_pages}). Re-run with --allow-shrink to override."
                )

        # Prepare both files before promoting either. Keep the old pointer on failure.
        with current_tmp.open("w", encoding="utf-8") as pointer:
            pointer.write(f"{final_name}\n")
            pointer.flush()
            os.fsync(pointer.fileno())
        with _lock_transition(lock):
            if not _owns_lock(lock, token):
                raise ValueError("Build lock replaced during build")
            os.replace(tmp_path, final_path)
            try:
                _replace_current(current_tmp, out_dir / "CURRENT")
            except OSError:
                final_path.unlink(missing_ok=True)
                raise
            previous.close()
            skipped = _prune_old_indices(out_dir, final_name, keep)

        return {
            "build_id": build_id,
            "index_file": str(final_path),
            "prune_skipped": skipped,
            "docs": doc_count,
            "pages": new_total_pages,
            "reused_docs": reused_docs,
            "parsed_docs": parsed_docs,
            "symbols": symbol_count,
            "records": record_count,
            "examples": example_count,
            "extractor_counts": extractor_counts,
        }
