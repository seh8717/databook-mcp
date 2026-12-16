"""Build-time PDF text and outline extraction adapters (pypdfium2 / pypdf).

This module is strictly build-time only and must never be imported by the
read-only runtime serving modules (`server.py`, `db.py`, `schema.py`).
"""

from __future__ import annotations

import importlib.metadata
from importlib import import_module
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SUPPORTED_BACKENDS = ("auto", "pypdfium2", "pypdf")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")


class ExtractionError(ValueError):
    """Raised when a PDF is encrypted, corrupted, empty, or unreadable."""


@dataclass(frozen=True)
class ExtractedPage:
    pdf_page: int
    raw_text: str
    rotation: int


@dataclass(frozen=True)
class OutlineEntry:
    level: int
    title: str
    pdf_page: int


@dataclass(frozen=True)
class ExtractedDocument:
    page_count: int
    pages: list[ExtractedPage]
    outline: list[OutlineEntry]
    extractor: str
    extractor_version: str
    pdf_title: str | None


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _clean_single_line(text: Any) -> str:
    if text is None:
        return ""
    cleaned = _CTRL_CHARS_RE.sub(" ", str(text))
    return _WS_RE.sub(" ", cleaned).strip()


def _package_version(dist_name: str, fallback: str = "unknown") -> str:
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return fallback


def resolve_extractor(backend: str) -> tuple[str, str]:
    """Resolve the preferred available backend before considering cached pages."""
    if backend not in SUPPORTED_BACKENDS:
        raise ValueError(f"Unsupported extractor backend: {backend}")
    choices = ("pypdfium2", "pypdf") if backend == "auto" else (backend,)
    for name in choices:
        try:
            module = import_module(name)
        except ImportError:
            if name == choices[-1]:
                raise
            continue
        if name == "pypdfium2":
            version = getattr(getattr(module, "version", None), "PYPDFIUM_INFO", None)
        else:
            version = getattr(module, "__version__", None)
        return name, str(version or _package_version(name))
    raise ImportError("No PDF extractor backend is installed")


def _restore_pdfium_column_gaps(textpage: Any, raw_text: str) -> str:
    """Restore wide horizontal whitespace gaps collapsed by PDFium text extraction.

    PDFium's `get_text_bounded()` collapses wide horizontal gaps between
    separate text blocks on the same baseline into a single space. When a page
    has multiple bounding rectangles sharing a baseline with a wide horizontal
    gap (>= 36 pt), expand the corresponding single-space joiner in `raw_text`
    into proportional spaces without altering reading order or dropping text.
    """
    if not raw_text:
        return raw_text
    try:
        rect_count = int(textpage.count_rects())
    except Exception:
        return raw_text
    if rect_count < 2 or rect_count > 4000:
        return raw_text

    rects: list[tuple[float, float, float, float]] = []
    for idx in range(rect_count):
        try:
            left, bottom, right, top = textpage.get_rect(idx)
            rects.append((float(left), float(bottom), float(right), float(top)))
        except Exception:
            return raw_text

    # Detect adjacent rects in PDFium order that lie on the same y-band with a wide x-gap.
    wide_pairs: list[tuple[tuple[float, float, float, float], tuple[float, float, float, float], float]] = []
    for i in range(len(rects) - 1):
        l1, b1, r1, t1 = rects[i]
        l2, b2, r2, t2 = rects[i + 1]
        h1 = max(t1 - b1, 1.0)
        h2 = max(t2 - b2, 1.0)
        y_overlap = min(t1, t2) - max(b1, b2)
        gap = l2 - r1
        if y_overlap >= 0.4 * min(h1, h2) and gap >= 36.0:
            wide_pairs.append((rects[i], rects[i + 1], gap))

    if not wide_pairs:
        return raw_text

    replacements: list[tuple[str, str, int]] = []
    for rect_a, rect_b, gap in wide_pairs:
        try:
            la, ba, ra, ta = rect_a
            lb, bb, rb, tb = rect_b
            left_txt = _clean_single_line(
                textpage.get_text_bounded(la - 0.5, ba - 0.5, ra + 0.5, ta + 0.5)
            )
            right_txt = _clean_single_line(
                textpage.get_text_bounded(lb - 0.5, bb - 0.5, rb + 0.5, tb + 0.5)
            )
        except Exception:
            continue
        if left_txt and right_txt:
            n_spaces = max(8, min(24, int(round(gap / 6.0))))
            replacements.append((left_txt, right_txt, n_spaces))

    if not replacements:
        return raw_text

    # A failed rectangle pair must not consume text or block later pairs.
    # Resume at the right cell so A B and B C can share the middle cell.
    parts = []
    cursor = 0
    for left, right, spaces in replacements:
        pos = raw_text.find(f"{left} {right}", cursor)
        if pos < 0:
            continue
        gap = pos + len(left)
        parts.extend((raw_text[cursor:gap], " " * spaces))
        cursor = gap + 1
    parts.append(raw_text[cursor:])
    return "".join(parts)


def _extract_pdfium_outline(doc: Any, page_count: int) -> list[OutlineEntry]:
    entries: list[OutlineEntry] = []
    try:
        toc_iter = doc.get_toc()
    except Exception:
        return entries

    for item in toc_iter:
        # Support both pypdfium2 v5 (`get_title()`, `get_dest().get_index()`)
        # and pypdfium2 v4 (`title`, `page_index`).
        raw_level = getattr(item, "level", 0)
        level = max(1, int(raw_level) + 1)

        title_raw: Any = None
        if hasattr(item, "get_title") and callable(item.get_title):
            try:
                title_raw = item.get_title()
            except Exception:
                title_raw = None
        else:
            title_raw = getattr(item, "title", None)

        title = _clean_single_line(title_raw)
        if not title:
            continue

        page_index: Any = None
        if hasattr(item, "get_dest") and callable(item.get_dest):
            try:
                dest = item.get_dest()
                if dest is not None and hasattr(dest, "get_index"):
                    page_index = dest.get_index()
            except Exception:
                page_index = None
        else:
            page_index = getattr(item, "page_index", None)

        if isinstance(page_index, int) and not isinstance(page_index, bool):
            if 0 <= page_index < page_count:
                entries.append(OutlineEntry(level=level, title=title, pdf_page=page_index + 1))

    return entries


def _extract_with_pypdfium2(pdf_path: Path) -> ExtractedDocument:
    try:
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Requested backend 'pypdfium2' is not installed. "
            "Install build extras (`pip install 'databook-mcp[build]'`) or use `--extractor pypdf`."
        ) from exc

    _, extractor_version = resolve_extractor("pypdfium2")

    try:
        doc = pdfium.PdfDocument(str(pdf_path))
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "password" in low or "encrypt" in low:
            raise ExtractionError(
                f"Encrypted PDF cannot be indexed: {pdf_path.name} ({msg})"
            ) from exc
        raise ExtractionError(
            f"Failed to open PDF with pypdfium2: {pdf_path.name} ({msg})"
        ) from exc

    try:
        page_count = len(doc)
        if page_count <= 0:
            raise ExtractionError(f"PDF contains 0 pages: {pdf_path.name}")

        pdf_title: str | None = None
        try:
            raw_title = doc.get_metadata_value("Title")
            cleaned_title = _clean_single_line(raw_title)
            pdf_title = cleaned_title or None
        except Exception:
            pdf_title = None

        outline = _extract_pdfium_outline(doc, page_count)
        pages: list[ExtractedPage] = []

        for idx in range(page_count):
            page = doc[idx]
            try:
                rotation = int(page.get_rotation() or 0) % 360
                textpage = page.get_textpage()
                try:
                    try:
                        text = textpage.get_text_bounded()
                    except Exception:
                        text = textpage.get_text_range()
                    raw_text = _normalize_newlines(text or "")
                    raw_text = _restore_pdfium_column_gaps(textpage, raw_text)
                finally:
                    textpage.close()
            finally:
                page.close()
            pages.append(ExtractedPage(pdf_page=idx + 1, raw_text=raw_text, rotation=rotation))

        return ExtractedDocument(
            page_count=page_count,
            pages=pages,
            outline=outline,
            extractor="pypdfium2",
            extractor_version=extractor_version,
            pdf_title=pdf_title,
        )
    except ExtractionError:
        raise
    except Exception as exc:
        raise ExtractionError(
            f"Failed to extract PDF with pypdfium2: {pdf_path.name} ({exc})"
        ) from exc
    finally:
        doc.close()


def _walk_pypdf_outline(
    reader: Any,
    items: list[Any],
    level: int,
    page_count: int,
    out: list[OutlineEntry],
) -> None:
    for item in items:
        if isinstance(item, list):
            _walk_pypdf_outline(reader, item, level + 1, page_count, out)
            continue
        title_raw = getattr(item, "title", None)
        if title_raw is None and hasattr(item, "get"):
            try:
                title_raw = item.get("/Title")
            except Exception:
                title_raw = None
        title = _clean_single_line(title_raw)
        if not title:
            continue
        try:
            page_index = reader.get_destination_page_number(item)
        except Exception:
            continue
        if isinstance(page_index, int) and not isinstance(page_index, bool):
            if 0 <= page_index < page_count:
                out.append(OutlineEntry(level=max(1, level), title=title, pdf_page=page_index + 1))


def _extract_with_pypdf(pdf_path: Path) -> ExtractedDocument:
    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Requested backend 'pypdf' is not installed. "
            "Install build extras (`pip install 'databook-mcp[pdf-fallback]'`)."
        ) from exc

    _, extractor_version = resolve_extractor("pypdf")

    try:
        with pdf_path.open("rb") as fh:
            reader = pypdf.PdfReader(fh)

            if reader.is_encrypted:
                try:
                    decrypted = reader.decrypt("")
                except Exception as exc:
                    raise ExtractionError(
                        f"Encrypted PDF cannot be indexed: {pdf_path.name} ({exc})"
                    ) from exc
                if not decrypted:
                    raise ExtractionError(f"Encrypted PDF cannot be indexed: {pdf_path.name}")

            page_count = len(reader.pages)
            if page_count <= 0:
                raise ExtractionError(f"PDF contains 0 pages: {pdf_path.name}")

            pdf_title: str | None = None
            try:
                meta = reader.metadata
                if meta is not None:
                    cleaned_title = _clean_single_line(getattr(meta, "title", None))
                    pdf_title = cleaned_title or None
            except Exception:
                pdf_title = None

            outline: list[OutlineEntry] = []
            try:
                raw_outline = reader.outline
                if isinstance(raw_outline, list):
                    _walk_pypdf_outline(reader, raw_outline, 1, page_count, outline)
            except Exception:
                outline = []

            pages: list[ExtractedPage] = []
            for idx, page in enumerate(reader.pages, start=1):
                rot_val: Any = page.get("/Rotate", 0)
                if hasattr(rot_val, "get_object"):
                    rot_val = rot_val.get_object()
                try:
                    rotation = int(rot_val or 0) % 360
                except (TypeError, ValueError):
                    rotation = 0

                try:
                    text = page.extract_text(extraction_mode="layout", layout_mode_strip_rotated=False)
                except (TypeError, ValueError, KeyError, IndexError, ZeroDivisionError):
                    # Older layout APIs can reject the keyword. Plain extraction
                    # keeps rotated text, unlike the default layout mode.
                    try:
                        text = page.extract_text()
                    except Exception as exc:
                        raise ExtractionError(
                            f"Failed to extract text from page {idx} of {pdf_path.name}: {exc}"
                        ) from exc

                raw_text = _normalize_newlines(text or "")
                pages.append(ExtractedPage(pdf_page=idx, raw_text=raw_text, rotation=rotation))

            return ExtractedDocument(
                page_count=page_count,
                pages=pages,
                outline=outline,
                extractor="pypdf",
                extractor_version=extractor_version,
                pdf_title=pdf_title,
            )
    except ExtractionError:
        raise
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "encrypt" in low or "password" in low or "decrypt" in low:
            raise ExtractionError(
                f"Encrypted PDF cannot be indexed: {pdf_path.name} ({msg})"
            ) from exc
        raise ExtractionError(
            f"Failed to extract PDF with pypdf: {pdf_path.name} ({msg})"
        ) from exc


def extract_pdf(pdf_path: Path | str, backend: str = "auto") -> ExtractedDocument:
    """Extract pages, rotations, and outline from a PDF using the selected backend."""
    path = Path(pdf_path)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"PDF file not found: {path}")
    if backend not in SUPPORTED_BACKENDS:
        raise ValueError(
            f"Unsupported extractor backend {backend!r}; expected one of {SUPPORTED_BACKENDS}"
        )

    if backend == "pypdfium2":
        return _extract_with_pypdfium2(path)
    if backend == "pypdf":
        return _extract_with_pypdf(path)

    # backend == "auto": prefer pypdfium2, fall back to pypdf only on ImportError.
    try:
        return _extract_with_pypdfium2(path)
    except ImportError:
        try:
            return _extract_with_pypdf(path)
        except ImportError as exc:
            raise ImportError(
                "No PDF extractor backend is installed. "
                "Install build extras: `pip install 'databook-mcp[build]'`."
            ) from exc
