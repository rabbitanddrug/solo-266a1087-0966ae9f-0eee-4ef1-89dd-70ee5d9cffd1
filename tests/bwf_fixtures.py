#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Helpers that generate BWF/RIFF PCM fixtures (and deliberately broken ones).

The writer produces a standards-shaped file: optional ``bext`` (602-byte
fixed layout with TimeReference at offset 338), a 16-byte ``fmt `` chunk and
a ``data`` chunk of little-endian signed 16-bit mono samples.
"""

from __future__ import annotations

import os
import struct
from typing import Iterable, List, Optional

BEXT_TR_OFFSET = 338
BEXT_FIXED_SIZE = 602


def build_bext(time_reference: int,
               date: bytes = b"2026:12:09",
               time: bytes = b"10:00:00",
               description: bytes = b"test fixture",
               size: int = BEXT_FIXED_SIZE) -> bytes:
    bext = bytearray(size)
    desc = description[:256]
    bext[0:len(desc)] = desc
    if date:
        bext[320:320 + min(10, len(date))] = date[:10]
    if time:
        bext[330:330 + min(8, len(time))] = time[:8]
    if size >= BEXT_TR_OFFSET + 8:
        struct.pack_into("<Q", bext, BEXT_TR_OFFSET,
                          int(time_reference) & 0xFFFFFFFFFFFFFFFF)
    if size >= 348:
        struct.pack_into("<H", bext, 346, 1)
    return bytes(bext)


def pcm_bytes(samples: Iterable[int]) -> bytes:
    return struct.pack("<%dh" % len(list(samples)), *samples)


def write_bwf(path: str,
              samples: Iterable[int],
              time_reference: int = 0,
              rate: int = 48000,
              channels: int = 1,
              bits: int = 16,
              audio_format: int = 1,
              bext: bool = True,
              bext_size: int = BEXT_FIXED_SIZE,
              odd_data: bool = False,
              extra_data_byte: Optional[bytes] = None) -> str:
    """Write a valid (or odd-data) BWF. Returns the path."""
    samples = list(samples)
    if channels == 1 and bits == 16:
        data = pcm_bytes(samples)
    else:
        # Generic raw payload supplied by caller via samples as raw ints is
        # not supported for non-16-bit; tests only need mono16 here.
        raise ValueError("fixture writer only supports 16-bit PCM payloads")
    if odd_data:
        data = data + (extra_data_byte or b"\x00")

    chunks = b""
    if bext:
        be = build_bext(time_reference, size=bext_size)
        chunks += b"bext" + struct.pack("<I", len(be)) + be
        if len(be) & 1:
            chunks += b"\x00"

    block_align = channels * bits // 8
    byte_rate = rate * block_align
    fmt = struct.pack("<HHIIHH", audio_format, channels, rate,
                      byte_rate, block_align, bits)
    chunks += b"fmt " + struct.pack("<I", len(fmt)) + fmt
    chunks += b"data" + struct.pack("<I", len(data)) + data
    if len(data) & 1:  # RIFF pad for odd data payload
        chunks += b"\x00"

    riff_size = 4 + len(chunks)
    with open(path, "wb") as fh:
        fh.write(b"RIFF")
        fh.write(struct.pack("<I", riff_size))
        fh.write(b"WAVE")
        fh.write(chunks)
    return path


def patch_bytes(path: str, offset: int, payload: bytes) -> None:
    with open(path, "r+b") as fh:
        fh.seek(offset)
        fh.write(payload)


def truncate_file(path: str, new_size: int) -> None:
    with open(path, "r+b") as fh:
        fh.truncate(new_size)


def find_chunk(path: str, chunk_id: bytes) -> int:
    """Return the offset of a chunk header (the 4-byte id) by walking."""
    with open(path, "rb") as fh:
        data = fh.read()
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    pos = 12
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        if cid == chunk_id:
            return pos
        pos = pos + 8 + size + (size & 1)
    raise KeyError(chunk_id)


def read_output_stereo(path: str, rate: int = 48000):
    """Read an output WAV with the stdlib wave module and return (frames, L, R, bext_tr)."""
    import array
    import wave
    with wave.open(path, "rb") as w:
        assert w.getnchannels() == 2, w.getnchannels()
        assert w.getsampwidth() == 2
        assert w.getframerate() == rate, w.getframerate()
        n = w.getnframes()
        raw = w.readframes(n)
    interleaved = array.array("h")
    interleaved.frombytes(raw)
    left = [interleaved[i] for i in range(0, len(interleaved), 2)]
    right = [interleaved[i] for i in range(1, len(interleaved), 2)]

    bext_tr = None
    with open(path, "rb") as fh:
        blob = fh.read()
    pos = 12
    while pos + 8 <= len(blob):
        cid = blob[pos:pos + 4]
        size = struct.unpack_from("<I", blob, pos + 4)[0]
        if cid == b"bext" and size >= BEXT_TR_OFFSET + 8:
            bext_tr = struct.unpack_from("<Q", blob, pos + 8 + BEXT_TR_OFFSET)[0]
            break
        pos = pos + 8 + size + (size & 1)
    riff_size = struct.unpack_from("<I", blob, 4)[0]
    return {
        "frames": n, "left": left, "right": right,
        "bext_tr": bext_tr, "riff_size": riff_size,
        "file_size": len(blob),
    }
