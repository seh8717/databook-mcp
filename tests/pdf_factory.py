"""Synthetic PDF generator for tests using pypdf + standard PDF 1.4 Type1 fonts.

Requires only `pypdf` (no reportlab, no external fonts). Every generated PDF
can be read by both `pypdfium2` and `pypdf`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import pypdf
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject


@dataclass(frozen=True)
class TwoColumnRow:
    left: str
    right: str


@dataclass(frozen=True)
class SyntheticPageSpec:
    lines: Sequence[str] = ()
    header: str | None = None
    footer: str | None = None
    rotation: int = 0
    two_column_rows: Sequence[TwoColumnRow] = ()
    font_size: int = 10


@dataclass(frozen=True)
class SyntheticBookmark:
    level: int  # 1-based depth
    title: str
    page_index: int  # 0-based page index


@dataclass(frozen=True)
class SyntheticPdfSpec:
    pages: Sequence[SyntheticPageSpec]
    bookmarks: Sequence[SyntheticBookmark] = field(default_factory=tuple)
    title: str | None = None
    password: str | None = None


def _pdf_escape(text: str) -> str:
    safe = text.encode("ascii", errors="replace").decode("ascii")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_content_stream(spec: SyntheticPageSpec) -> bytes:
    cmds: list[str] = []
    fs = int(spec.font_size)

    if spec.header:
        cmds.append(f"BT /F1 {fs} Tf 50 756 Td ({_pdf_escape(spec.header)}) Tj ET")

    y = 716
    line_step = max(14, fs + 5)

    for line in spec.lines:
        if line:
            cmds.append(f"BT /F1 {fs} Tf 50 {y} Td ({_pdf_escape(line)}) Tj ET")
        y -= line_step

    for row in spec.two_column_rows:
        cmds.append(f"BT /F1 {fs} Tf 48 {y} Td ({_pdf_escape(row.left)}) Tj ET")
        cmds.append(f"BT /F1 {fs} Tf 336 {y} Td ({_pdf_escape(row.right)}) Tj ET")
        y -= line_step

    if spec.footer:
        cmds.append(f"BT /F1 {fs} Tf 50 54 Td ({_pdf_escape(spec.footer)}) Tj ET")

    return "\n".join(cmds).encode("ascii")


def write_synthetic_pdf(dest_path: Path | str, spec: SyntheticPdfSpec) -> Path:
    """Create a valid PDF 1.4 file at `dest_path` matching `spec`."""
    path = Path(dest_path)
    path.parent.mkdir(parents=True, exist_ok=True)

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
                {
                    NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
                }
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

    if spec.password:
        writer.encrypt(spec.password)

    with path.open("wb") as fh:
        writer.write(fh)

    return path
