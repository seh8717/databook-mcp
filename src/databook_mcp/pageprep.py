"""Pure-stdlib page cleaning, quality flags, outline normalization, and symbol/caption extraction."""

from __future__ import annotations

import heapq
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Sequence

PAGEPREP_VERSION = "2"
_PROTECTED_RE = re.compile(r"\d|[|/\t]")
_TABULAR_RE = re.compile(r"\t| {2,}")

# Patterns for quality checks and page cleanup
_NON_WS_RE = re.compile(r"\s+")
_DOT_LEADER_CHECK_RE = re.compile(r"(?:\.{3,}|(?:\.\s){3,})")
_LONG_DOT_LEADER_RE = re.compile(r"\s*(?:\.{5,}|(?:\.\s){4,}\.?)\s*")
_WIDE_GAP_SPLIT_RE = re.compile(r"(?: {6,}|\t+)")
_MULTI_BLANK_LINES_RE = re.compile(r"\n{3,}")

# Printed page number patterns (conservative)
_EXPLICIT_PAGE_RE = re.compile(
    r"^(?:page|p\.)\s+([A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)(?:\s*(?:/|of)\s*[A-Za-z0-9-]+)?$",
    re.IGNORECASE,
)
_TRAILING_PAGE_RE = re.compile(
    r"(?:\s{2,}|\s*\|\s*|\s+[-–—]\s+)(?:page|p\.)\s+([A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)(?:\s*(?:/|of)\s*[A-Za-z0-9-]+)?$",
    re.IGNORECASE,
)
_DASHED_PAGE_RE = re.compile(
    r"^[-–—]\s*([A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)\s*[-–—]$"
)
_BARE_INT_RE = re.compile(r"^(\d{1,5})$")
_BARE_ROMAN_RE = re.compile(r"^([ivxlcdm]+)$", re.IGNORECASE)

# Outline heading parsing
_OUTLINE_NUM_RE = re.compile(r"^(\d+(?:\.\d+)*|[A-Z]\.\d+(?:\.\d+)*)\.?\s+(.+)$")
_OUTLINE_TAG_RE = re.compile(r"^(\[[A-Za-z0-9_.\-]+\])\s+(.+)$")

# Conservative uppercase technical identifier extraction
_SYMBOL_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Z][A-Z0-9_]{0,63}(?:\.[A-Z0-9_]{1,63})?)(?![A-Za-z0-9_]|\.[A-Za-z0-9_.])"
)

# Table / Figure captions
_CAPTION_RE = re.compile(
    r"^(Table|Figure)\s+([A-Za-z0-9]+(?:[.\-][A-Za-z0-9]+)*)(?:\s*[:\-–—.]\s*|\s+)(.+)$",
    re.IGNORECASE,
)
_CONTINUATION_RE = re.compile(
    r"(?:\(\s*cont(?:['\u2019\u2018]d|d|inued)?\.?\s*\)|\bcontinued\b)",
    re.IGNORECASE,
)
_TRAILING_SENTENCE_DOT_RE = re.compile(r"(?<=\w)\.(?!\w)")


def normalize_for_fts(text: str) -> str:
    """Strip trailing sentence-ending dots while preserving internal identifier dots.

    Because FTS5 configures `tokenchars '_.'`, a sentence-final period such as
    `GPIOA_MODER.` or `sequence.` would otherwise be glued onto the token.
    """
    if not text:
        return ""
    return _TRAILING_SENTENCE_DOT_RE.sub("", text)


@dataclass(frozen=True)
class PreparedPage:
    pdf_page: int
    printed_page: str | None
    body: str
    raw: str
    header: str
    quality_flags: str
    heading: str
    outline_ord: int | None = None


@dataclass(frozen=True)
class NormalizedOutlineEntry:
    ord: int
    level: int
    number: str
    tag: str | None
    title: str
    page_start: int
    page_end: int
    end_exact: int
    parent_ord: int | None
    root_ord: int | None


def _normalize_line_key(line: str) -> str:
    return _NON_WS_RE.sub(" ", line).strip()


def _roman_to_int(value: str) -> int | None:
    s = value.lower()
    if not s or not _BARE_ROMAN_RE.fullmatch(s):
        return None
    vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total = 0
    prev = 0
    for ch in reversed(s):
        cur = vals[ch]
        if cur < prev:
            total -= cur
        else:
            total += cur
            prev = cur
    # Validate canonical Roman form to avoid false positives like "dim" or "mix"
    if total <= 0 or total > 500:
        return None
    if _int_to_roman(total) != s:
        return None
    return total


def _int_to_roman(num: int) -> str:
    table = (
        (1000, "m"),
        (900, "cm"),
        (500, "d"),
        (400, "cd"),
        (100, "c"),
        (90, "xc"),
        (50, "l"),
        (40, "xl"),
        (10, "x"),
        (9, "ix"),
        (5, "v"),
        (4, "iv"),
        (1, "i"),
    )
    out: list[str] = []
    rem = num
    for val, sym in table:
        while rem >= val:
            out.append(sym)
            rem -= val
    return "".join(out)


def _is_two_column_line(line: str) -> bool:
    stripped = line.strip()
    if ("      " not in stripped and "\t" not in stripped) or _DOT_LEADER_CHECK_RE.search(stripped):
        return False
    for match in _WIDE_GAP_SPLIT_RE.finditer(stripped):
        left = stripped[: match.start()].strip()
        right = stripped[match.end() :].strip()
        if len(left) >= 15 and len(right) >= 15:
            return True
    return False


def compute_quality_flags(raw_text: str, rotation: int = 0) -> str:
    """Compute sorted comma-separated quality flags for a single page."""
    flags: list[str] = []
    # Only the first 40 non-space characters affect the classification.
    compact_len = 0
    for char in raw_text:
        if not char.isspace():
            compact_len += 1
            if compact_len == 40:
                break
    if compact_len == 0:
        flags.append("empty")
    elif compact_len < 40:
        flags.append("low_chars")

    if int(rotation) % 360 != 0:
        flags.append("rotated")

    if "      " in raw_text or "\t" in raw_text:
        non_empty = [ln for ln in raw_text.splitlines() if ln.strip()]
        suspect = sum(1 for ln in non_empty if _is_two_column_line(ln))
        if suspect >= 6 and (suspect / len(non_empty)) >= 0.35:
            flags.append("two_column_suspect")

    return ",".join(sorted(flags))


def _parse_outline_title(raw_title: str) -> tuple[str, str | None, str]:
    text = _normalize_line_key(raw_title)
    number = ""
    tag: str | None = None

    m_num = _OUTLINE_NUM_RE.match(text)
    if m_num:
        number = m_num.group(1).strip()
        text = m_num.group(2).strip()

    m_tag = _OUTLINE_TAG_RE.match(text)
    if m_tag:
        tag = m_tag.group(1).strip()
        text = m_tag.group(2).strip()

    if not text:
        text = _normalize_line_key(raw_title)
    return number, tag, text


def compute_outline(
    outline_entries: Sequence[Any],
    page_count: int,
    pages_text: dict[int, str],
) -> list[NormalizedOutlineEntry]:
    """Normalize bookmark entries with hierarchy, page ranges, and end_exact checks."""
    if not outline_entries or page_count <= 0:
        return []

    parsed: list[dict[str, Any]] = []
    stack: list[tuple[int, int]] = []

    for ord_idx, item in enumerate(outline_entries):
        level = max(1, int(item.level))
        raw_title = str(item.title)
        number, tag, title = _parse_outline_title(raw_title)
        page_start = max(1, min(page_count, int(item.pdf_page)))

        while stack and stack[-1][0] >= level:
            _, closed = stack.pop()
            parsed[closed]["boundary"] = ord_idx
            if stack:
                parent = parsed[stack[-1][1]]
                parent["latest"] = max(parent["latest"], parsed[closed]["latest"])

        parent_ord = stack[-1][1] if stack else None
        root_ord = stack[0][1] if stack else ord_idx
        stack.append((level, ord_idx))

        parsed.append(
            {
                "ord": ord_idx,
                "level": level,
                "number": number,
                "tag": tag,
                "title": title,
                "raw_title": _normalize_line_key(raw_title),
                "page_start": page_start,
                "latest": page_start,
                "boundary": None,
                "page_end": page_count,
                "end_exact": 0,
                "parent_ord": parent_ord,
                "root_ord": root_ord,
            }
        )

    # Ignore a confirmed running title when locating the first body line.
    first_lines = Counter(
        next((_normalize_line_key(line) for line in text.splitlines() if line.strip()), "")
        for text in pages_text.values()
    )
    protected = {p["raw_title"].lower() for p in parsed}

    # Each popped entry closes at its next sibling or ancestor boundary.
    # Index lines only once even when many entries close on the same page.
    positions = {}
    n = len(parsed)
    for own in parsed:
        if own["boundary"] is None:
            continue
        nxt = parsed[own["boundary"]]
        start = nxt["page_start"]
        if start <= own["page_start"] or own["latest"] > start:
            own["page_end"] = own["page_start"]
            continue
        own["page_end"] = start
        if start not in positions:
            lines = [_normalize_line_key(line) for line in pages_text.get(start, "").splitlines()
                     if line.strip()]
            if (lines and page_count >= 4 and first_lines[lines[0]] >= page_count * 0.60
                    and not _is_protected_line(lines[0], protected)):
                lines.pop(0)
            index = positions[start] = {}
            for i, line in enumerate(lines):
                number, tag, title = _parse_outline_title(line)
                index.setdefault((number, title.casefold(), tag), i)
        key = (nxt["number"], nxt["title"].casefold())
        index = positions[start]
        matches = [index[(*key, tag)] for tag in (None, nxt["tag"]) if (*key, tag) in index]
        if matches:
            own["end_exact"] = 1
            if min(matches) == 0:
                own["page_end"] -= 1

    # Expand parent page_end if any child extends past it
    for i in range(n - 1, -1, -1):
        parent_ord = parsed[i]["parent_ord"]
        if parent_ord is not None:
            if parsed[i]["page_end"] > parsed[parent_ord]["page_end"]:
                parsed[parent_ord]["page_end"] = parsed[i]["page_end"]
                parsed[parent_ord]["end_exact"] = 0

    result: list[NormalizedOutlineEntry] = []
    for item in parsed:
        p_start = max(1, min(page_count, item["page_start"]))
        p_end = max(p_start, min(page_count, item["page_end"]))
        result.append(
            NormalizedOutlineEntry(
                ord=item["ord"],
                level=item["level"],
                number=item["number"],
                tag=item["tag"],
                title=item["title"],
                page_start=p_start,
                page_end=p_end,
                end_exact=item["end_exact"],
                parent_ord=item["parent_ord"],
                root_ord=item["root_ord"],
            )
        )
    return result


def compute_page_headings(
    outline: Sequence[NormalizedOutlineEntry],
    page_count: int,
    *, ordinals: dict[int, int] | None = None,
) -> dict[int, str]:
    """Map each 1-based pdf_page to its most specific outline heading."""
    headings: dict[int, str] = {p: "" for p in range(1, page_count + 1)}
    if not outline:
        return headings

    # Normal bookmarks are in physical page order. Push and pop each once.
    # A section ending on a shared boundary still competes on that page.
    ordered = all(a.page_start <= b.page_start for a, b in zip(outline, outline[1:]))
    if ordered:
        winners = _sweep_headings(outline, page_count)
    else:
        winners = _out_of_order_headings(outline, page_count)
    for page, entry in winners:
        headings[page] = f"{entry.number} {entry.title}".strip()
        if ordinals is not None:
            ordinals[page] = entry.ord
    return headings


def _sweep_headings(outline, page_count):
    stack = []
    i = 0
    for page in range(1, page_count + 1):
        while stack and stack[-1].page_end < page:
            stack.pop()
        best = stack[-1] if stack else None
        while i < len(outline) and outline[i].page_start <= page:
            entry = outline[i]
            i += 1
            while stack and stack[-1].level >= entry.level:
                stack.pop()
            stack.append(entry)
            if best is None or entry.level >= best.level:
                best = entry
        if best is not None:
            yield page, best


def _out_of_order_headings(outline, page_count):
    # Non-monotone PDF destinations may produce crossing intervals. Keep
    # (level, ord) precedence even when the document jumps backward.
    starts = {}
    for entry in outline:
        starts.setdefault(entry.page_start, []).append(entry)
    active = []
    for page in range(1, page_count + 1):
        for entry in starts.get(page, ()):
            heapq.heappush(active, (-entry.level, -entry.ord, entry))
        while active and active[0][2].page_end < page:
            heapq.heappop(active)
        if active:
            yield page, active[0][2]


def _extract_explicit_printed_page(line: str) -> tuple[str | None, bool]:
    """Extract a clearly formatted printed page label from an edge line.

    Returns (label_or_none, line_is_pure_page_number).
    """
    stripped = line.strip()
    if not stripped:
        return None, False

    for regex in (_EXPLICIT_PAGE_RE, _DASHED_PAGE_RE):
        m = regex.match(stripped)
        if m:
            label = m.group(1).strip()
            if label and any(ch.isdigit() for ch in label) or _roman_to_int(label) is not None:
                return label, True

    m_trail = _TRAILING_PAGE_RE.search(stripped)
    if m_trail:
        label = m_trail.group(1).strip()
        if label and (any(ch.isdigit() for ch in label) or _roman_to_int(label) is not None):
            return label, False

    return None, False


def _parse_bare_edge_token(line: str) -> tuple[str, str, int] | None:
    """Parse a standalone integer or Roman numeral edge line as (label, kind, numeric_value)."""
    stripped = line.strip()
    if not stripped:
        return None
    m_int = _BARE_INT_RE.match(stripped)
    if m_int:
        num = int(m_int.group(1))
        if 1 <= num <= 99999:
            return stripped, "arabic", num
    m_rom = _BARE_ROMAN_RE.match(stripped)
    if m_rom:
        val = _roman_to_int(stripped)
        if val is not None:
            return stripped.lower(), "roman", val
    return None


def _is_protected_line(norm_line: str, protected_headings: set[str]) -> bool:
    if not norm_line:
        return False
    low = norm_line.lower()
    if extract_page_symbols(norm_line) or _PROTECTED_RE.search(norm_line):
        return True
    return low in protected_headings


def prepare_pages(
    extracted_pages: Sequence[Any],
    outline: Sequence[NormalizedOutlineEntry] = (),
) -> list[PreparedPage]:
    """Clean pages conservatively, strip repeated running headers/footers, and extract printed_page."""
    total_pages = len(extracted_pages)
    if total_pages == 0:
        return []

    protected_headings: set[str] = set()
    for entry in outline:
        for variant in (
            entry.title,
            f"{entry.number} {entry.title}".strip(),
            f"{entry.number} {entry.tag or ''} {entry.title}".strip(),
        ):
            norm = _normalize_line_key(variant).lower()
            if norm:
                protected_headings.add(norm)

    ordinals = {}
    page_headings = compute_page_headings(outline, total_pages, ordinals=ordinals)

    # First pass: inspect edge lines for running headers/footers and page numbers
    page_lines_list: list[list[str]] = []
    first_line_keys: list[str] = []
    last_line_keys: list[str] = []
    explicit_printed: list[tuple[str | None, str | None]] = []  # (label, 'top'|'bottom'|None)
    bare_bottom: list[tuple[str, str, int] | None] = []
    bare_top: list[tuple[str, str, int] | None] = []

    edge_indices = []
    for ep in extracted_pages:
        lines = ep.raw_text.split("\n")
        page_lines_list.append(lines)
        non_empty_indices = [idx for idx, ln in enumerate(lines) if ln.strip()]
        edge_indices.append(non_empty_indices)
        if not non_empty_indices:
            first_line_keys.append("")
            last_line_keys.append("")
            explicit_printed.append((None, None))
            bare_bottom.append(None)
            bare_top.append(None)
            continue

        top_line = lines[non_empty_indices[0]]
        bot_line = lines[non_empty_indices[-1]]
        first_line_keys.append(_normalize_line_key(top_line))
        last_line_keys.append(_normalize_line_key(bot_line))

        bot_label, bot_pure = _extract_explicit_printed_page(bot_line)
        if bot_label is not None:
            explicit_printed.append((bot_label, "bottom" if bot_pure else None))
        else:
            top_label, top_pure = _extract_explicit_printed_page(top_line)
            if top_label is not None:
                explicit_printed.append((top_label, "top" if top_pure else None))
            else:
                explicit_printed.append((None, None))

        bare_bottom.append(_parse_bare_edge_token(bot_line))
        bare_top.append(_parse_bare_edge_token(top_line))

    # Require a run of four consecutive edge labels on the same side.
    bare_confirmed: list[tuple[str | None, str | None]] = [(None, None)] * total_pages
    for side, candidates in (("bottom", bare_bottom), ("top", bare_top)):
        for start in range(total_pages - 3):
            run = candidates[start:start + 4]
            first = run[0]
            if first and all(token and token[1] == first[1] and token[2] == first[2] + offset
                             for offset, token in enumerate(run)):
                for i, token in enumerate(run, start):
                    if explicit_printed[i][0] is None and bare_confirmed[i][0] is None:
                        bare_confirmed[i] = (token[0], side)

    # Running header/footer detection when document has >= 4 pages
    repeated_headers: set[str] = set()
    repeated_footers: set[str] = set()
    if total_pages >= 4:
        threshold = total_pages * 0.60
        top_counts = Counter(k for k in first_line_keys if k)
        bot_counts = Counter(k for k in last_line_keys if k)
        # Test original spacing only on repeated edges, before stripping them.
        candidates = {key for counts in (top_counts, bot_counts)
                      for key, count in counts.items() if count >= threshold}
        for i, indices in enumerate(edge_indices):
            if not indices:
                continue
            for key, pos in ((first_line_keys[i], indices[0]), (last_line_keys[i], indices[-1])):
                if key in candidates and _TABULAR_RE.search(page_lines_list[i][pos].strip()):
                    protected_headings.add(key.lower())
                    candidates.remove(key)
        for text_key, cnt in top_counts.items():
            if cnt >= threshold and not _is_protected_line(text_key, protected_headings):
                repeated_headers.add(text_key)
        for text_key, cnt in bot_counts.items():
            if cnt >= threshold and not _is_protected_line(text_key, protected_headings):
                repeated_footers.add(text_key)

    prepared: list[PreparedPage] = []
    for idx, ep in enumerate(extracted_pages):
        raw = ep.raw_text
        flags = compute_quality_flags(raw, ep.rotation)
        lines = page_lines_list[idx]
        non_empty_indices = edge_indices[idx]

        header_text = ""
        printed_label = explicit_printed[idx][0] or bare_confirmed[idx][0]
        pure_page_pos = explicit_printed[idx][1] or bare_confirmed[idx][1]

        removed_indices: set[int] = set()

        if non_empty_indices:
            top_idx = non_empty_indices[0]
            bot_idx = non_empty_indices[-1]
            top_key = first_line_keys[idx]
            bot_key = last_line_keys[idx]

            if top_key in repeated_headers and len(non_empty_indices) > 1:
                header_text = top_key
                removed_indices.add(top_idx)

            if bot_idx != top_idx and bot_key in repeated_footers and len(non_empty_indices) - len(removed_indices) > 1:
                removed_indices.add(bot_idx)

            # Remove standalone printed-page edge line from body if other body lines exist
            if pure_page_pos == "bottom" and bot_idx not in removed_indices:
                if len(non_empty_indices) - len(removed_indices) > 1:
                    removed_indices.add(bot_idx)
            elif pure_page_pos == "top" and top_idx not in removed_indices:
                if len(non_empty_indices) - len(removed_indices) > 1:
                    removed_indices.add(top_idx)

        kept_lines: list[str] = []
        for i, ln in enumerate(lines):
            if i in removed_indices:
                continue
            if ln.count(".") >= 4:
                ln = _LONG_DOT_LEADER_RE.sub(" ... ", ln)
            cleaned_ln = ln.rstrip()
            kept_lines.append(cleaned_ln)

        body = _MULTI_BLANK_LINES_RE.sub("\n\n", "\n".join(kept_lines)).strip()
        heading = page_headings.get(ep.pdf_page, "") or header_text

        prepared.append(
            PreparedPage(
                pdf_page=ep.pdf_page,
                printed_page=printed_label,
                body=body,
                raw=raw,
                header=header_text,
                quality_flags=flags,
                heading=heading,
                outline_ord=ordinals.get(ep.pdf_page),
            )
        )

    return prepared


def extract_page_symbols(text: str) -> list[tuple[str, str]]:
    """Conservatively extract uppercase technical identifiers from page text.

    Matches `[A-Z][A-Z0-9_]*(?:\\.[A-Z0-9_]+)?` of length 4..64 containing at
    least one underscore, dot, or digit (excluding plain uppercase prose words).
    """
    if not text:
        return []

    seen: set[str] = set()
    results: list[tuple[str, str]] = []
    for match in _SYMBOL_CANDIDATE_RE.finditer(text):
        sym = match.group(1)
        if not (4 <= len(sym) <= 64):
            continue
        if sym.endswith("_") or sym.endswith(".") or ".." in sym:
            continue
        if not any(ch in "_." or ch.isdigit() for ch in sym):
            continue
        if sum(1 for ch in sym if ch.isalnum()) < 2:
            continue
        if sym in seen:
            continue
        seen.add(sym)
        kind = "bitfield" if "." in sym else "ident"
        results.append((sym, kind))
    return results


def extract_page_captions(text: str, pdf_page: int) -> list[tuple[str, str, dict[str, Any]]]:
    """Extract Table/Figure caption lines into structured record tuples."""
    if not text:
        return []

    seen: set[tuple[str, str]] = set()
    records: list[tuple[str, str, dict[str, Any]]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _CAPTION_RE.match(stripped)
        if not m:
            continue
        label_raw, number, title_raw = m.group(1), m.group(2), m.group(3)
        if not any(ch.isdigit() for ch in number):
            continue
        if _CONTINUATION_RE.search(stripped):
            continue
        kind = label_raw.lower()
        key = f"{label_raw.capitalize()} {number}"
        title = _normalize_line_key(title_raw)
        if not title:
            continue
        dedup_key = (kind, key.lower())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        payload = {
            "number": number,
            "title": title,
            "pdf_page": int(pdf_page),
        }
        records.append((kind, key, payload))
    return records
