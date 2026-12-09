#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal streaming ``multipart/form-data`` parser.

File parts are copied straight to files in ``dest_dir`` in fixed-size chunks;
only tiny form fields are retained in memory.  The parser never buffers a
whole upload, so request memory stays independent of recording length.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from typing import BinaryIO, Dict, List, Optional


class MultipartError(Exception):
    pass


class PushReader:
    """Small buffered reader over a binary file-like object.

    Adds a reusable ``bytearray`` push-back buffer so a boundary scanner can
    hand back bytes it already consumed from the underlying stream.
    """

    def __init__(self, rfile: BinaryIO, limit: Optional[int] = None) -> None:
        self.rfile = rfile
        self.buf = bytearray()
        self.remaining = limit  # max request-body bytes still readable

    def _raw_read(self, n: int) -> bytes:
        if self.remaining is not None:
            if self.remaining <= 0:
                return b""
            n = min(n, self.remaining)
        chunk = self.rfile.read(n)
        if chunk is None:
            chunk = b""
        if self.remaining is not None and chunk:
            self.remaining -= len(chunk)
        return chunk

    def read(self, n: int) -> bytes:
        """Return up to ``n`` bytes; fills exactly ``n`` unless EOF."""
        out = bytearray()
        while len(out) < n:
            if self.buf:
                take = min(n - len(out), len(self.buf))
                out.extend(self.buf[:take])
                del self.buf[:take]
            else:
                chunk = self._raw_read(min(65536, n - len(out)))
                if not chunk:
                    break
                out.extend(chunk)
        return bytes(out)

    def readline(self) -> bytes:
        while b"\n" not in self.buf:
            chunk = self._raw_read(65536)
            if not chunk:
                break
            self.buf.extend(chunk)
        idx = self.buf.find(b"\n")
        if idx < 0:
            line = bytes(self.buf)
            self.buf.clear()
            return line
        line = bytes(self.buf[:idx + 1])
        del self.buf[:idx + 1]
        return line


class ChunkedReader:
    """Decode an HTTP/1.1 chunked request body into a plain ``read(n)``."""

    def __init__(self, rfile: BinaryIO) -> None:
        self.rfile = rfile
        self.buf = bytearray()
        self.chunk_remaining = 0
        self.eof = False

    def read(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n and not self.eof:
            if not self.buf:
                self._load_chunk()
            if self.buf:
                take = min(n - len(out), len(self.buf))
                out.extend(self.buf[:take])
                del self.buf[:take]
        return bytes(out)

    def _load_chunk(self) -> None:
        if self.chunk_remaining == 0:
            line = self.rfile.readline()
            if not line:
                self.eof = True
                return
            size_part = line.split(b";", 1)[0].strip()
            try:
                self.chunk_remaining = int(size_part, 16)
            except ValueError as exc:
                raise MultipartError("invalid chunked encoding header") from exc
            if self.chunk_remaining == 0:
                while True:  # consume trailing headers
                    trailer = self.rfile.readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                self.eof = True
                return
        data = self.rfile.read(self.chunk_remaining)
        if not data:
            self.eof = True
            return
        self.chunk_remaining -= len(data)
        self.buf.extend(data)
        if self.chunk_remaining == 0:
            self.rfile.readline()  # trailing CRLF after chunk data


@dataclass
class Part:
    name: str
    filename: Optional[str]
    headers: Dict[str, str]
    file_path: Optional[str] = None
    size: int = 0
    value: Optional[bytes] = None


_BOUNDARY_RE = re.compile(r'boundary=(?:"([^"]+)"|([^;]+))', re.IGNORECASE)
_DISPOSITION_NAME_RE = re.compile(r'name="([^"]*)"', re.IGNORECASE)
_FILENAME_RE = re.compile(r'filename\*?=(?:"([^"]*)"|([^;]+))', re.IGNORECASE)
_SAFE_SUFFIX_RE = re.compile(r"[^A-Za-z0-9._-]+")


def parse_content_type_boundary(content_type: Optional[str]) -> bytes:
    if not content_type:
        raise MultipartError("缺少 Content-Type: multipart/form-data")
    match = _BOUNDARY_RE.search(content_type)
    if not match:
        raise MultipartError("Content-Type 中缺少 boundary 参数")
    boundary = (match.group(1) or match.group(2) or "").strip().strip('"')
    if not boundary:
        raise MultipartError("boundary 参数为空")
    return boundary.encode("ascii")


def _parse_headers(reader: PushReader) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    while True:
        line = reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        if b":" not in line:
            continue
        key, value = line.split(b":", 1)
        headers[key.decode("ascii", "replace").strip().lower()] = (
            value.decode("utf-8", "replace").strip())
    return headers


def _disposition(headers: Dict[str, str]) -> tuple[str, Optional[str]]:
    cd = headers.get("content-disposition", "")
    name_match = _DISPOSITION_NAME_RE.search(cd)
    name = name_match.group(1) if name_match else ""
    filename: Optional[str] = None
    fn_match = _FILENAME_RE.search(cd)
    if fn_match:
        filename = fn_match.group(1) or fn_match.group(2) or ""
        # RFC 5987 filename*=UTF-8''... is uncommon from browsers/curl here;
        # handle the simple quoted form and fall back to the raw token.
        if filename.startswith("UTF-8''") or filename.startswith("utf-8''"):
            from urllib.parse import unquote
            filename = unquote(filename[7:])
        filename = os.path.basename(filename.replace("\\", "/"))
        filename = re.sub(r"[\x00-\x1f]", "_", filename).strip() or "upload.bin"
    return name, filename


def _stream_until_marker(reader: PushReader, marker: bytes,
                         sink: BinaryIO) -> int:
    """Copy part payload to ``sink`` until ``\\r\\n--boundary``.

    Returns payload byte count.  Any bytes after the marker that were already
    pulled from the socket are pushed back into ``reader.buf``.
    """
    keep = len(marker) - 1
    carry = bytearray()
    total = 0
    while True:
        chunk = reader.read(65536)
        if not chunk:
            raise MultipartError("读取 multipart 部件时遇到意外 EOF")
        data = carry
        data.extend(chunk)
        idx = data.find(marker)
        if idx >= 0:
            if idx:
                sink.write(bytes(data[:idx]))
                total += idx
            tail = bytes(data[idx + len(marker):])
            reader.buf = bytearray(tail) + reader.buf
            sink.flush()
            return total
        if len(data) > keep:
            emit = bytes(data[:-keep])
            carry = bytearray(data[-keep:])
        else:
            emit = b""
            carry = bytearray(data)
        if emit:
            sink.write(emit)
            total += len(emit)


def _drain_field(reader: PushReader, marker: bytes,
                 max_bytes: int = 1 << 20) -> bytes:
    buf = bytearray()

    class _Sink:
        def write(self, data: bytes) -> int:
            if len(buf) + len(data) > max_bytes:
                raise MultipartError("multipart 文本字段超过大小限制")
            buf.extend(data)
            return len(data)

        def flush(self) -> None:
            return None

    _stream_until_marker(reader, marker, _Sink())  # type: ignore[arg-type]
    return bytes(buf)


def parse_multipart(rfile: BinaryIO, content_type: Optional[str],
                    dest_dir: str,
                    content_length: Optional[int] = None,
                    chunked: bool = False) -> List[Part]:
    """Parse a multipart request body, streaming file parts into ``dest_dir``.

    ``rfile`` is the request's binary input stream.  When ``chunked`` is true
    the body uses Transfer-Encoding: chunked and ``content_length`` is ignored.
    """
    boundary = parse_content_type_boundary(content_type)
    delim = b"--" + boundary
    marker = b"\r\n" + delim

    if chunked:
        underlying: BinaryIO = ChunkedReader(rfile)  # type: ignore[assignment]
        reader = PushReader(underlying, limit=None)
    else:
        reader = PushReader(rfile, limit=content_length)

    # Locate the first boundary line (skip any preamble).
    line = reader.readline()
    while line and not line.startswith(delim):
        line = reader.readline()
    if not line:
        raise MultipartError("multipart 正文缺少起始 boundary")

    parts: List[Part] = []
    while True:
        if line[len(delim):].startswith(b"--"):
            # Closing boundary with no preceding part (empty body).
            break

        headers = _parse_headers(reader)
        name, filename = _disposition(headers)

        if filename is not None:
            safe_suffix = _SAFE_SUFFIX_RE.sub("_", filename)[:60]
            fd, path = tempfile.mkstemp(prefix="part-",
                                        suffix="-" + safe_suffix,
                                        dir=dest_dir)
            os.close(fd)
            with open(path, "wb") as sink:
                size = _stream_until_marker(reader, marker, sink)
            parts.append(Part(name=name, filename=filename, headers=headers,
                              file_path=path, size=size))
        else:
            value = _drain_field(reader, marker)
            parts.append(Part(name=name, filename=None, headers=headers,
                              value=value))

        # Consume the remainder of the boundary line: either CRLF (another
        # part follows) or "--CRLF" (end of multipart).
        tail_line = reader.readline()
        if not tail_line:
            raise MultipartError("boundary 之后遇到意外 EOF")
        if tail_line.startswith(b"--"):
            break
        if tail_line not in (b"\r\n", b"\n"):
            # Tolerate stray whitespace but nothing else.
            stripped = tail_line.strip()
            if stripped:
                raise MultipartError(
                    "boundary 行格式错误：%r" % tail_line[:80])

    return parts
