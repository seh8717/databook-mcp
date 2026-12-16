"""Pure-stdlib page cleaning, quality flags, outline normalization, and symbol/caption extraction."""

from __future__ import annotations

import heapq
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Sequence

PAGEPREP_VERSION = "3"
_PROTECTED_RE = re.compile(r"\d|[|/\t]")
_TABULAR_RE = re.compile(r"\t| {2,}")

# Stage B document-level edge printed-page inference
_STAGE_B_BOT_WINDOW = 4
_STAGE_B_TOP_WINDOW = 3
_STAGE_B_MAX_RAW_LEN = 400
_STAGE_B_MIN_PAGES = 16
_STAGE_B_MIN_RUN = 8

_POSITIVE_INT_RE = re.compile(r"^[1-9]\d{0,4}$")
_END_INT_RE = re.compile(r"[1-9]\d{0,4}$")
_START_INT_RE = re.compile(r"^[1-9]\d{0,4}")
_INLINE_PAGE_RE = re.compile(
    r"(?:^|\s{2,}|\t|[-–—|/]\s*)(?:page|p\.)\s+([1-9]\d{0,4})(?=$|\s{2,}|\t|\s*[-–—|/])",
    re.IGNORECASE,
)
_HEX_LITERAL_RE = re.compile(r"\b(?:0x[0-9a-fA-F]+|[0-9][0-9a-fA-F]*h)\b")
_CODE_SYMBOL_RE = re.compile(r"\b[A-Z][A-Z0-9_]*(?:_[A-Z0-9_]+|\.[A-Z0-9_]+)\b")
_PURE_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:[.,:/-]\d+)*$")
_DELIM_CHARS = frozenset("|•·–—-")
_REG_ACCESS_WORDS = frozenset("rw ro wo r/w w1c w0c w1s w0s rc rs r/w1c".split())
_CAPTION_PREFIX_WORDS = frozenset(
    "figure fig table section chapter appendix equation example step note rev revision offset number".split()
)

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

    low = stripped.lower()
    if "page" in low or "p." in low:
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


def _split_edge_int(line: str, from_end: bool) -> tuple[str, str, int] | None:
    """Linear-time split of `(shell, sep_kind, int_value)` from either end of a bounded line."""
    m = _END_INT_RE.search(line) if from_end else _START_INT_RE.match(line)
    if not m or (from_end and m.start() == 0) or (not from_end and m.end() == len(line)):
        return None
    val = int(m.group(0))
    rest = line[: m.start()] if from_end else line[m.end() :]
    stripped = rest.rstrip() if from_end else rest.lstrip()
    ws_len = len(rest) - len(stripped)
    sep = rest[len(stripped) :] if from_end else rest[:ws_len]
    if stripped and (stripped[-1] if from_end else stripped[0]) in _DELIM_CHARS:
        delim = stripped[-1] if from_end else stripped[0]
        inner = stripped[:-1] if from_end else stripped[1:]
        trimmed = inner.rstrip() if from_end else inner.lstrip()
        if delim == "|" or (ws_len > 0 and len(trimmed) < len(inner)):
            return (trimmed, "delim", val) if trimmed else None
    if ws_len == 0 or not stripped:
        return None
    return stripped, ("wide" if ("\t" in sep or ws_len >= 2) else "single"), val


def _is_plausible_footer_shell(shell: str, from_end: bool, sep_kind: str) -> bool:
    """Reject register/table rows, caption/heading prefixes, and prose `... page N` references."""
    if not shell or not any(ch.isalpha() for ch in shell):
        return False
    if _HEX_LITERAL_RE.search(shell) or _CODE_SYMBOL_RE.search(shell) or len(_TABULAR_RE.findall(shell)) >= 2:
        return False
    if "|" in shell and any(_PURE_NUMERIC_RE.fullmatch(c.strip()) for c in shell.split("|") if c.strip()):
        return False
    words = shell.split()
    if any(w.rstrip(".:,;)").lstrip("([").lower() in _REG_ACCESS_WORDS for w in words):
        return False
    if from_end:
        last_low = words[-1].rstrip(".:,;)").lower()
        if last_low in _CAPTION_PREFIX_WORDS:
            return False
        if sep_kind == "single" and (last_low in {"page", "p"} or _PURE_NUMERIC_RE.fullmatch(last_low)):
            return False
    return True


def _longest_consecutive_run(sorted_pages: list[int]) -> int:
    if not sorted_pages:
        return 0
    best = cur = 1
    for prev, nxt in zip(sorted_pages, sorted_pages[1:]):
        if nxt == prev + 1:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 1
    return best


def _select_offset_winner(
    cand_by_offset: dict[int, set[int]],
    stage_a_offsets: dict[int, int],
    text_pages: int,
) -> int | None:
    """Pick a unique winning offset passing run, two-thirds coverage, and ambiguity checks."""
    stage_a_by_offset: dict[int, set[int]] = {}
    for p, d in stage_a_offsets.items():
        stage_a_by_offset.setdefault(d, set()).add(p)
    total_a = len(stage_a_offsets)
    empty: set[int] = set()

    passing: list[tuple[int, int, int]] = []
    for delta, cand_pages in cand_by_offset.items():
        if not cand_pages:
            continue
        same_a = stage_a_by_offset.get(delta, empty)
        support_len = len(cand_pages) + len(same_a)
        net_coverage = support_len - (total_a - len(same_a))
        if net_coverage * 3 < text_pages * 2:
            continue
        support = sorted(cand_pages | same_a)
        if _longest_consecutive_run(support) < _STAGE_B_MIN_RUN:
            continue
        passing.append((net_coverage, support_len, delta))
    if not passing:
        return None
    passing.sort(reverse=True)
    if len(passing) >= 2 and passing[0][0] == passing[1][0]:
        return None
    return passing[0][2]


def _infer_stage_b_printed_pages(
    page_lines_list: Sequence[list[str]],
    edge_indices: Sequence[list[int]],
    stage_a_labels: Sequence[str | None],
) -> list[str | None]:
    """Stage B: fill only pages Stage A left null using document-level offset consensus."""
    total_pages = len(page_lines_list)
    result: list[str | None] = [None] * total_pages
    text_pages = sum(1 for idxs in edge_indices if idxs)
    if total_pages < _STAGE_B_MIN_PAGES or text_pages == 0 or all(lbl is not None for lbl in stage_a_labels):
        return result

    # Collect bounded edge lines and identify static repeated lines.
    page_edges: list[tuple[list[tuple[str, str]], list[tuple[str, str]]]] = []
    line_pages: dict[str, list[int]] = {}
    for page_idx, (lines, non_empty) in enumerate(zip(page_lines_list, edge_indices)):
        if not non_empty:
            page_edges.append(([], []))
            continue
        n = len(non_empty)
        seen: set[str] = set()
        bot: list[tuple[str, str]] = []
        top: list[tuple[str, str]] = []
        for bucket, idxs in (
            (bot, [non_empty[-1 - d] for d in range(min(_STAGE_B_BOT_WINDOW, n))]),
            (top, [non_empty[d] for d in range(min(_STAGE_B_TOP_WINDOW, n))]),
        ):
            for line_idx in idxs:
                stripped = lines[line_idx].strip()
                if not stripped or len(stripped) > _STAGE_B_MAX_RAW_LEN:
                    bucket.append(("", ""))
                    continue
                norm = _normalize_line_key(stripped)
                bucket.append((stripped, norm))
                if norm not in seen:
                    seen.add(norm)
                    line_pages.setdefault(norm, []).append(page_idx)
        page_edges.append((bot, top))

    constant_lines = {
        ln for ln, ps in line_pages.items()
        if len(ps) >= 3 or any(b - a == 1 for a, b in zip(ps, ps[1:]))
    }
    static_footers = {
        ln for ln, ps in line_pages.items()
        if len(ps) >= 2 and len(ln.split()) >= 2 and _is_plausible_footer_shell(ln, False, "wide")
    }
    stage_a_offsets = {
        i: int(lbl) - (i + 1)
        for i, lbl in enumerate(stage_a_labels)
        if lbl is not None and _POSITIVE_INT_RE.fullmatch(lbl)
    }

    cand_by_offset: dict[int, set[int]] = {}
    for page_idx, (bot, top) in enumerate(page_edges):
        if stage_a_labels[page_idx] is not None:
            continue
        for rows in (bot, top):
            outer_has_footer = False
            for depth, (stripped, norm) in enumerate(rows):
                has_footer = outer_has_footer
                if norm in static_footers:
                    outer_has_footer = True
                if not stripped or norm in constant_lines or _DOT_LEADER_CHECK_RE.search(stripped):
                    continue
                if _POSITIVE_INT_RE.fullmatch(stripped):
                    if depth > 0 and has_footer:
                        cand_by_offset.setdefault(int(stripped) - (page_idx + 1), set()).add(page_idx)
                    continue
                exp_lbl, is_pure = _extract_explicit_printed_page(stripped)
                if is_pure and exp_lbl is not None and _POSITIVE_INT_RE.fullmatch(exp_lbl):
                    cand_by_offset.setdefault(int(exp_lbl) - (page_idx + 1), set()).add(page_idx)
                    continue
                low = stripped.lower()
                if "page" in low or "p." in low:
                    m_in = _INLINE_PAGE_RE.search(stripped)
                    if m_in:
                        cand_by_offset.setdefault(int(m_in.group(1)) - (page_idx + 1), set()).add(page_idx)
                for from_end in (True, False):
                    split = _split_edge_int(stripped, from_end)
                    if split is not None and _is_plausible_footer_shell(split[0], from_end, split[1]):
                        cand_by_offset.setdefault(split[2] - (page_idx + 1), set()).add(page_idx)

    winner = _select_offset_winner(cand_by_offset, stage_a_offsets, text_pages)
    if winner is not None:
        for p in cand_by_offset[winner]:
            result[p] = str(p + 1 + winner)
    return result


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

    # Stage B fills only pages Stage A left null and never alters body text.
    stage_a_labels = [explicit_printed[i][0] or bare_confirmed[i][0] for i in range(total_pages)]
    stage_b_labels = _infer_stage_b_printed_pages(page_lines_list, edge_indices, stage_a_labels)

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
        printed_label = stage_a_labels[idx] or stage_b_labels[idx]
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
