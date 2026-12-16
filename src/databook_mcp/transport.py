"""Stdlib-only dual-framing JSON-RPC 2.0 stdio transport for databook-mcp."""

from __future__ import annotations

import json
import math
import re
from typing import Any, BinaryIO

MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024

_MAX_FRAME = MAX_FRAME_BYTES
_MAX_HEADERS = MAX_HEADER_BYTES
_CONTENT_LENGTH_RE = re.compile(rb"^content-length\s*:\s*(\d+)\s*$", re.IGNORECASE)
_HEADER_LINE_RE = re.compile(rb"^[A-Za-z0-9-]+\s*:\s*.*$")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


class FrameError(ValueError):
    """Raised when an incoming stdio JSON-RPC frame violates framing bounds or syntax."""

    def __init__(self, reason: str, framed: bool = True) -> None:
        super().__init__(reason)
        self.framed = framed


_FrameError = FrameError


def parse_finite_float(value: str) -> float:
    """Parse a JSON float while rejecting NaN and +/-Infinity."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


_finite = parse_finite_float


def decode_json_payload(payload: bytes) -> Any:
    """Decode a UTF-8 JSON frame payload with strict finite-number parsing."""
    return json.loads(
        payload.decode("utf-8"),
        parse_constant=parse_finite_float,
        parse_float=parse_finite_float,
    )


def read_framed_message(in_stream: BinaryIO) -> tuple[bytes | None, bool]:
    """Read one newline-delimited or Content-Length-framed JSON payload.

    Bounds headers and payload sizes separately before allocating a body.
    Returns ``(payload_bytes, use_content_length)``, or ``(None, False)`` on EOF.
    """
    while True:
        line = in_stream.readline(MAX_FRAME_BYTES + 2)
        if not line:
            return None, False
        stripped = line.strip()
        if len(line.rstrip(b"\r\n")) > MAX_FRAME_BYTES:
            raise FrameError("JSON line too long", False)
        if stripped:
            break
    if not _HEADER_LINE_RE.fullmatch(stripped):
        return stripped, False

    length: int | None = None
    remaining = MAX_HEADER_BYTES
    while stripped:
        remaining -= len(line)
        if remaining <= 0 or not _HEADER_LINE_RE.fullmatch(stripped):
            raise FrameError("Invalid headers")
        if stripped.partition(b":")[0].strip().lower() == b"content-length":
            match = _CONTENT_LENGTH_RE.fullmatch(stripped)
            if not match or length is not None or len(match[1]) > 8:
                raise FrameError("Invalid Content-Length")
            length = int(match[1])
            if length > MAX_FRAME_BYTES:
                raise FrameError("Content-Length exceeds 16 MiB")
        line = in_stream.readline(remaining + 1)
        if not line or len(line) > remaining:
            raise FrameError("Truncated or oversized headers")
        stripped = line.strip()
    if length is None:
        raise FrameError("Missing Content-Length")
    body = in_stream.read(length)
    if len(body) != length:
        raise FrameError("Truncated body")
    return body, True


def write_framed_message(
    out_stream: BinaryIO,
    payload_obj: dict[str, Any],
    *,
    use_content_length: bool,
) -> None:
    """Serialize a JSON-RPC object with surrogate-safe UTF-8 framing and flush."""
    text = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
    encoded = _SURROGATE_RE.sub("\ufffd", text).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        out_stream.write(header)
        out_stream.write(encoded)
    else:
        out_stream.write(encoded)
        out_stream.write(b"\n")
    out_stream.flush()


_read_framed_message = read_framed_message
_write_framed_message = write_framed_message
