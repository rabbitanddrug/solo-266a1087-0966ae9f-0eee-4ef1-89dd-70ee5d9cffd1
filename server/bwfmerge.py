#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BWF / RIFF PCM dual-track alignment merger.

Given two 16-bit mono BWF files recorded on the same day and clock at the
same sample rate, place each track's original samples at the position implied
by its ``bext.TimeReference`` (samples since the common day origin), start the
output timeline at the earlier TimeReference, and extend until the later track
ends.  Missing samples on either channel are zero-filled.

The engine is streaming: headers are parsed with small reads, and PCM is
interleaved in fixed-size blocks, so resident memory stays bounded regardless
of recording length.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from array import array
from dataclasses import dataclass, field
from typing import Dict, List, Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RIFF_MAGIC = b"RIFF"
WAVE_MAGIC = b"WAVE"
FMT_ID = b"fmt "
DATA_ID = b"data"
BEXT_ID = b"bext"

RIFF_SIZE_MAX = 0xFFFFFFFF  # 32-bit RIFF chunk size field limit

# Layout of the BWF ``bext`` chunk (EBU Tech 3285), on-disk packed offsets.
BEXT_TIME_REFERENCE_OFFSET = 338  # uint64 LE, samples
BEXT_DATE_OFFSET = 320            # char[10] yyyy:mm:dd
BEXT_TIME_OFFSET = 330           # char[8]  hh:mm:ss
BEXT_FIXED_SIZE = 602            # fixed part through Reserved[180]

# Output interleaving block: 4096 stereo frames = 16 KiB of PCM.
BLOCK_FRAMES = 4096

PCM_SAMPLE_BYTES = 2  # 16-bit
OUTPUT_CHANNELS = 2
OUTPUT_BYTES_PER_FRAME = OUTPUT_CHANNELS * PCM_SAMPLE_BYTES  # 4


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BwfError(Exception):
    """A validation / processing error that must be reported to the caller.

    ``file`` is the user-visible file name (never a server temp path) and
    ``offset`` is a byte offset inside that file when the problem is located
    at a specific position.
    """

    def __init__(self, code: str, message: str, file: Optional[str] = None,
                 offset: Optional[int] = None, **extra: object) -> None:
        super().__init__(message)
        self.code = code
        self.file = file
        self.offset = offset
        self.extra: Dict[str, object] = extra

    def to_dict(self) -> Dict[str, object]:
        out: Dict[str, object] = {
            "ok": False,
            "error": {
                "code": self.code,
                "message": str(self),
            },
        }
        err = out["error"]  # type: ignore[assignment]
        assert isinstance(err, dict)
        if self.file is not None:
            err["file"] = self.file
        if self.offset is not None:
            err["offset"] = self.offset
            err["offset_hex"] = "0x%x" % self.offset
        for key, value in self.extra.items():
            err[key] = value
        return out


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _pread_all(fd: int, offset: int, length: int) -> bytes:
    """Read exactly ``length`` bytes at ``offset`` (short reads are retried)."""
    chunks: List[bytes] = []
    remaining = length
    cur = offset
    while remaining > 0:
        part = os.pread(fd, remaining, cur)
        if not part:
            break
        chunks.append(part)
        got = len(part)
        cur += got
        remaining -= got
    return b"".join(chunks)


def _decode_chunk_id(cid: bytes) -> str:
    try:
        return cid.decode("ascii")
    except UnicodeDecodeError:
        return "0x" + cid.hex()


# ---------------------------------------------------------------------------
# Track inspection
# ---------------------------------------------------------------------------

@dataclass
class DataExtent:
    """A contiguous ``data`` chunk payload belonging to this track's PCM."""

    offset: int  # physical byte offset of the payload start
    size: int    # payload byte length


@dataclass
class TrackInfo:
    path: str
    name: str
    size: int
    sample_rate: Optional[int] = None
    channels: Optional[int] = None
    bits_per_sample: Optional[int] = None
    audio_format: Optional[int] = None
    block_align: Optional[int] = None
    byte_rate: Optional[int] = None
    data_extents: List[DataExtent] = field(default_factory=list)
    data_bytes: int = 0
    frames: int = 0  # mono PCM sample count
    time_reference: Optional[int] = None
    bext_date: bytes = b""
    bext_time: bytes = b""
    riff_size_field: Optional[int] = None


def inspect_file(path: str, name: Optional[str] = None) -> TrackInfo:
    """Validate a BWF file and extract everything needed for alignment.

    Raises :class:`BwfError` (with file name and offset) on any structural
    problem: bad signatures, chunk declared beyond EOF, truncated chunk
    headers/padding, or an odd-length PCM ``data`` payload (incomplete final
    16-bit frame).
    """
    name = name or os.path.basename(path)
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise BwfError("FILE_UNREADABLE",
                       "文件 %s 无法读取：%s" % (name, exc), name, 0) from exc

    track = TrackInfo(path=path, name=name, size=size)
    fd = os.open(path, os.O_RDONLY)
    try:
        head = _pread_all(fd, 0, 12)
        n = len(head)

        # --- RIFF / WAVE signatures -------------------------------------
        if n < 4 or head[:4] != RIFF_MAGIC:
            got = head[:4] if n >= 4 else head
            raise BwfError(
                "BAD_RIFF_SIGNATURE",
                "文件 %s 在偏移 0 (0x0) 处缺少 RIFF 签名（文件头实际为 %r），"
                "不是 RIFF/WAV 容器。" % (name, got),
                name, 0, expected="RIFF", actual=got.hex())

        if n < 8:
            raise BwfError(
                "TRUNCATED_RIFF_HEADER",
                "文件 %s 在偏移 %d (0x%x) 处截断：RIFF 大小字段需要 4 字节，"
                "文件从偏移 4 起只剩 %d 字节。" % (name, n, n, n - 4),
                name, n)

        riff_size = struct.unpack_from("<I", head, 4)[0]
        track.riff_size_field = riff_size

        if n < 12:
            raise BwfError(
                "TRUNCATED_WAVE_SIGNATURE",
                "文件 %s 在偏移 8 (0x8) 处截断：缺少 WAVE 签名（文件总共只有 %d 字节）。"
                % (name, n), name, 8)

        if head[8:12] != WAVE_MAGIC:
            actual = head[8:12]
            raise BwfError(
                "BAD_WAVE_SIGNATURE",
                "文件 %s 在偏移 8 (0x8) 处缺少 WAVE 签名（实际为 %r），"
                "RIFF 容器不是 WAVE 音频。" % (name, actual),
                name, 8, expected="WAVE", actual=actual.hex())

        # --- chunk walk ---------------------------------------------------
        pos = 12
        while pos < size:
            remaining = size - pos
            if remaining < 8:
                raise BwfError(
                    "CHUNK_HEADER_TRUNCATED",
                    "文件 %s 偏移 %d (0x%x) 处的块头残缺：此处仅剩 %d 字节，"
                    "而 RIFF 块头需要 8 字节。" % (name, pos, pos, remaining),
                    name, pos, file_size=size)

            ch = _pread_all(fd, pos, 8)
            cid = ch[:4]
            csize = struct.unpack_from("<I", ch, 4)[0]
            cid_text = _decode_chunk_id(cid)
            data_off = pos + 8
            data_end = data_off + csize  # exclusive

            if data_end > size:
                raise BwfError(
                    "CHUNK_OUT_OF_BOUNDS",
                    "文件 %s 偏移 %d (0x%x) 处的块 %r 声明数据大小为 %d 字节，"
                    "数据区范围 [%d, %d) 超出文件末尾 %d (0x%x)；"
                    "块头位于偏移 %d (0x%x)。"
                    % (name, pos, pos, cid_text, csize,
                       data_off, data_end, size, size, pos, pos),
                    name, pos,
                    chunk_id=cid_text, chunk_offset=pos,
                    data_offset=data_off, declared_size=csize,
                    declared_end=data_end, file_size=size)

            # RIFF chunks are word-aligned: odd-sized payloads have one pad
            # byte at data_end.  A missing pad on a non-PCM chunk is truncation.
            if (csize & 1) and (data_end + 1) > size and cid != DATA_ID:
                raise BwfError(
                    "CHUNK_PADDING_TRUNCATED",
                    "文件 %s 块 %r（块头偏移 %d / 0x%x）大小为奇数 %d，"
                    "但偏移 %d (0x%x) 处缺少 1 字节对齐填充。"
                    % (name, cid_text, pos, pos, csize, data_end, data_end),
                    name, data_end, chunk_id=cid_text, chunk_offset=pos)

            if cid == FMT_ID:
                if csize < 16:
                    raise BwfError(
                        "FMT_CHUNK_TOO_SHORT",
                        "文件 %s 的 fmt 块（数据偏移 %d / 0x%x）只有 %d 字节，"
                        "PCM fmt 至少需要 16 字节。"
                        % (name, data_off, data_off, csize),
                        name, data_off, chunk_id="fmt ", declared_size=csize)
                fmt = _pread_all(fd, data_off, min(csize, 40))
                track.audio_format = struct.unpack_from("<H", fmt, 0)[0]
                track.channels = struct.unpack_from("<H", fmt, 2)[0]
                track.sample_rate = struct.unpack_from("<I", fmt, 4)[0]
                track.byte_rate = struct.unpack_from("<I", fmt, 8)[0]
                track.block_align = struct.unpack_from("<H", fmt, 12)[0]
                track.bits_per_sample = struct.unpack_from("<H", fmt, 14)[0]

                if track.audio_format == 0xFFFE and csize >= 40:
                    # WAVE_FORMAT_EXTENSIBLE: PCM subformat GUID starts at
                    # offset 24; its first two bytes are the underlying format.
                    sub_format = struct.unpack_from("<H", fmt, 24)[0]
                    if sub_format != 1:
                        raise BwfError(
                            "UNSUPPORTED_FORMAT",
                            "文件 %s 是 Extensible 格式，子格式代码 %d 不是 PCM(1)。"
                            % (name, sub_format), name, data_off + 24)
                    track.audio_format = 1
                elif track.audio_format != 1:
                    raise BwfError(
                        "UNSUPPORTED_FORMAT",
                        "文件 %s 的 fmt 音频格式代码为 %d，仅支持未压缩 PCM(1)。"
                        % (name, track.audio_format), name, data_off)

            elif cid == DATA_ID:
                if csize & 1:
                    # 16-bit mono frame is 2 bytes; an odd payload leaves one
                    # byte of the final frame.  Point at the orphan byte.
                    orphan = data_off + csize - 1
                    raise BwfError(
                        "INCOMPLETE_PCM_FRAME",
                        "文件 %s 的 data 块（块头偏移 %d / 0x%x，数据偏移 %d / 0x%x）"
                        "声明 %d 字节，为奇数长度；16 位单声道每采样 2 字节，"
                        "偏移 %d (0x%x) 处的最后一个 PCM 帧残缺（只剩 1 字节）。"
                        % (name, pos, pos, data_off, data_off, csize,
                           orphan, orphan),
                        name, orphan,
                        chunk_id="data", chunk_offset=pos,
                        data_offset=data_off, data_size=csize,
                        frame_bytes=PCM_SAMPLE_BYTES)
                track.data_extents.append(DataExtent(data_off, csize))
                track.data_bytes += csize

            elif cid == BEXT_ID:
                need = BEXT_TIME_REFERENCE_OFFSET + 8
                if csize < need:
                    raise BwfError(
                        "BEXT_TOO_SHORT",
                        "文件 %s 的 bext 块（块头偏移 %d）只有 %d 字节，"
                        "不足以容纳偏移 %d 处的 TimeReference（需 %d 字节）。"
                        % (name, pos, csize, BEXT_TIME_REFERENCE_OFFSET, need),
                        name, data_off + BEXT_TIME_REFERENCE_OFFSET,
                        chunk_id="bext", chunk_offset=pos, declared_size=csize)
                bext = _pread_all(fd, data_off, need)
                track.time_reference = struct.unpack_from(
                    "<Q", bext, BEXT_TIME_REFERENCE_OFFSET)[0]
                track.bext_date = _pread_all(fd, data_off + BEXT_DATE_OFFSET, 10)
                track.bext_time = _pread_all(fd, data_off + BEXT_TIME_OFFSET, 8)

            # Advance to the next chunk (skip the odd pad byte when present).
            pos = data_end + (csize & 1)

        if track.sample_rate is None:
            raise BwfError(
                "MISSING_FMT_CHUNK",
                "文件 %s 中找不到有效的 fmt 块，无法确定采样格式。" % name,
                name, 12)
        if not track.data_extents:
            raise BwfError(
                "MISSING_DATA_CHUNK",
                "文件 %s 中找不到 data 块，没有可合成的 PCM 音频。" % name,
                name, size)

        track.frames = track.data_bytes // PCM_SAMPLE_BYTES
        return track
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

@dataclass
class MergePlan:
    rate: int
    t0: int                 # output timeline origin = earlier TimeReference
    out_frames: int         # total stereo frames in the output
    left_offset: int        # output frame where left track's sample 0 lands
    right_offset: int       # output frame where right track's sample 0 lands
    riff_size: int          # value written in the output RIFF size field
    data_size: int          # output data chunk payload bytes
    bext_payload: bytes
    earlier_side: str       # "left" | "right" | "equal"


def _put_fixed(field: bytearray, offset: int, length: int,
               value: bytes | str) -> None:
    if isinstance(value, str):
        value = value.encode("ascii", "replace")
    value = value[:length]
    field[offset:offset + len(value)] = value


def build_bext(time_reference: int, date: bytes = b"", time: bytes = b"",
               description: str = "Merged stereo BWF (main + ambient tracks)") -> bytes:
    """Build a standards-shaped 602-byte BWF ``bext`` payload."""
    bext = bytearray(BEXT_FIXED_SIZE)
    _put_fixed(bext, 0, 256, description)
    _put_fixed(bext, 256, 32, "GSB-BWF-MERGE")
    _put_fixed(bext, 288, 32, "gsb-bwf-merge-0001")
    if date:
        _put_fixed(bext, BEXT_DATE_OFFSET, 10, date)
    if time:
        _put_fixed(bext, BEXT_TIME_OFFSET, 8, time)
    struct.pack_into("<Q", bext, BEXT_TIME_REFERENCE_OFFSET,
                     int(time_reference) & 0xFFFFFFFFFFFFFFFF)
    struct.pack_into("<H", bext, 346, 1)  # BWF version
    return bytes(bext)


def plan_merge(left: TrackInfo, right: TrackInfo) -> MergePlan:
    """Compute alignment and output geometry; raise before writing anything."""
    if left.sample_rate != right.sample_rate:
        raise BwfError(
            "SAMPLE_RATE_MISMATCH",
            "两份文件采样率不一致：左轨 %s 为 %s Hz，右轨 %s 为 %s Hz；"
            "题目要求同采样率，无法按同一时钟对齐。"
            % (left.name, left.sample_rate, right.name, right.sample_rate),
            file=left.name, other_file=right.name,
            left_rate=left.sample_rate, right_rate=right.sample_rate)

    for side, track in (("左轨", left), ("右轨", right)):
        if track.channels != 1 or track.bits_per_sample != 16:
            raise BwfError(
                "UNSUPPORTED_FORMAT",
                "%s文件 %s 不是 16 位单声道 PCM（声道=%s，位深=%s）。"
                % (side, track.name, track.channels, track.bits_per_sample),
                track.name,
                channels=track.channels, bits_per_sample=track.bits_per_sample)

    tr_l = left.time_reference if left.time_reference is not None else 0
    tr_r = right.time_reference if right.time_reference is not None else 0

    if tr_l < tr_r:
        t0, earlier = tr_l, "left"
        earlier_track = left
    elif tr_r < tr_l:
        t0, earlier = tr_r, "right"
        earlier_track = right
    else:
        t0, earlier = tr_l, "equal"
        earlier_track = left

    left_offset = tr_l - t0
    right_offset = tr_r - t0
    end_l = tr_l + left.frames
    end_r = tr_r + right.frames
    out_frames = max(end_l, end_r) - t0
    if out_frames <= 0:
        raise BwfError("EMPTY_OUTPUT", "合成结果长度为 0：两路都没有有效采样。")

    data_size = out_frames * OUTPUT_BYTES_PER_FRAME
    bext_payload = build_bext(
        t0, date=earlier_track.bext_date, time=earlier_track.bext_time)

    # RIFF size field = 4 ("WAVE") + every chunk's (8 header + payload[+pad]).
    bext_total = 8 + len(bext_payload)          # 602 is even
    fmt_total = 8 + 16                         # standard 16-byte PCM fmt
    data_total = 8 + data_size                 # always multiple of 4
    riff_size = 4 + bext_total + fmt_total + data_total

    if data_size > RIFF_SIZE_MAX or riff_size > RIFF_SIZE_MAX:
        raise BwfError(
            "RIFF_SIZE_LIMIT_EXCEEDED",
            "成片将超过 RIFF 32 位大小上限：输出需 %d 帧立体声（data 块 %d 字节），"
            "RIFF 大小字段为 %d 字节（约 %.2f GiB），上限为 %d 字节（4 GiB-1）。"
            "请减小两路开录时间差或录音时长后再制作；本次不生成成片。"
            % (out_frames, data_size, riff_size, riff_size / (1 << 30),
               RIFF_SIZE_MAX),
            offset=None,
            output_frames=out_frames, data_size=data_size,
            riff_size=riff_size, riff_limit=RIFF_SIZE_MAX)

    return MergePlan(
        rate=left.sample_rate or 48000,
        t0=t0,
        out_frames=out_frames,
        left_offset=left_offset,
        right_offset=right_offset,
        riff_size=riff_size,
        data_size=data_size,
        bext_payload=bext_payload,
        earlier_side=earlier)


# ---------------------------------------------------------------------------
# Streaming interleaving
# ---------------------------------------------------------------------------

def _read_pcm_segment(fd: int, extents: List[DataExtent], logical_byte: int,
                      nbytes: int, track_name: str) -> bytes:
    """Read ``nbytes`` of concatenated mono PCM starting at logical byte
    ``logical_byte``, crossing ``data`` extents when necessary."""
    chunks: List[bytes] = []
    cum = 0
    remaining = nbytes
    src_byte = logical_byte
    for extent in extents:
        ex_start = cum
        ex_end = cum + extent.size
        if src_byte < ex_end and src_byte + remaining > ex_start:
            copy_start = max(src_byte, ex_start)
            copy_end = min(src_byte + remaining, ex_end)
            nb = copy_end - copy_start
            phys = extent.offset + (copy_start - ex_start)
            data = _pread_all(fd, phys, nb)
            if len(data) != nb:
                raise BwfError(
                    "PCM_READ_TRUNCATED",
                    "文件 %s 读取 PCM 时在物理偏移 %d (0x%x) 遇到截断：需要 %d 字节，"
                    "实际读到 %d 字节。"
                    % (track_name, phys, phys, nb, len(data)),
                    track_name, phys)
            chunks.append(data)
            remaining -= nb
            src_byte += nb
        cum = ex_end
        if remaining == 0:
            break
    if remaining:
        raise BwfError(
            "PCM_RANGE_INVALID",
            "文件 %s 的 PCM 逻辑偏移 %d 超出 data 范围（共 %d 字节）。"
            % (track_name, logical_byte,
               sum(e.size for e in extents)),
            track_name, logical_byte)
    return b"".join(chunks)


def _fill_channel(block_arr: "array", fd: int, track: TrackInfo,
                  channel_offset: int, block_start: int, block_end: int,
                  channel: int) -> None:
    """Scatter the channel's original samples for output frames
    [block_start, block_end) into the interleaved ``array('h')`` block.

    ``block_arr`` holds ``2 * (block_end-block_start)`` native-order signed
    16-bit slots in L,R,L,R order; untouched slots stay zero.  Source samples
    are copied verbatim (only the slot stride changes from 2 bytes mono to
    4 bytes stereo), so sample values are preserved exactly.
    """
    lo = max(block_start, channel_offset)
    hi = min(block_end, channel_offset + track.frames)
    if hi <= lo:
        return
    src_frame = lo - channel_offset
    count = hi - lo
    raw = _read_pcm_segment(fd, track.data_extents,
                             src_frame * PCM_SAMPLE_BYTES,
                             count * PCM_SAMPLE_BYTES, track.name)
    src = array("h")
    src.frombytes(raw)
    if sys.byteorder != "little":
        # WAV/RIFF PCM is little-endian; keep the in-memory array native and
        # byteswap the source so values are correct on big-endian hosts.
        src.byteswap()
    base_slot = 2 * (lo - block_start) + channel
    # Extended-slice assignment with step 2 places one mono sample into every
    # other interleaved slot (this channel's positions).  The stop may run
    # one slot past the array; Python clamps the slice and the item count
    # still equals ``count``.
    block_arr[base_slot:base_slot + 2 * count:2] = src


def merge_tracks(left: TrackInfo, right: TrackInfo, out_path: str,
                 plan: MergePlan) -> Dict[str, object]:
    """Write the stereo BWF to ``out_path`` using fixed-size blocks."""
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)

    fd_l = os.open(left.path, os.O_RDONLY)
    fd_r = os.open(right.path, os.O_RDONLY)
    out = open(out_path, "wb", buffering=1 << 20)
    try:
        # ---- output header (sizes known from the plan) -------------------
        header = bytearray()
        header += RIFF_MAGIC
        header += struct.pack("<I", plan.riff_size)
        header += WAVE_MAGIC
        header += BEXT_ID
        header += struct.pack("<I", len(plan.bext_payload))
        header += plan.bext_payload
        header += FMT_ID
        header += struct.pack("<I", 16)
        header += struct.pack("<HHIIHH",
                              1,                       # PCM
                              OUTPUT_CHANNELS,         # stereo
                              plan.rate,               # sample rate
                              plan.rate * OUTPUT_BYTES_PER_FRAME,  # byte rate
                              OUTPUT_BYTES_PER_FRAME,  # block align
                              16)                      # bits per sample
        header += DATA_ID
        header += struct.pack("<I", plan.data_size)
        out.write(header)

        # ---- block-wise interleaving, bounded memory --------------------
        # Each block is at most BLOCK_FRAMES stereo frames = 16 KiB of PCM;
        # all working buffers are fixed-size and reused per iteration.
        n = plan.out_frames
        for k0 in range(0, n, BLOCK_FRAMES):
            k1 = min(n, k0 + BLOCK_FRAMES)
            frames_in_block = k1 - k0
            block_arr = array("h", [0]) * (frames_in_block * OUTPUT_CHANNELS)
            _fill_channel(block_arr, fd_l, left, plan.left_offset,
                          k0, k1, 0)
            _fill_channel(block_arr, fd_r, right, plan.right_offset,
                          k0, k1, 1)
            pcm = block_arr.tobytes()
            if sys.byteorder != "little":
                block_arr.byteswap()
                pcm = block_arr.tobytes()
            out.write(pcm)

        out.flush()
        actual_bytes = out.tell()
    finally:
        out.close()
        os.close(fd_l)
        os.close(fd_r)

    expected_bytes = (12
                      + (8 + len(plan.bext_payload))
                      + (8 + 16)
                      + (8 + plan.data_size))
    if actual_bytes != expected_bytes:
        raise BwfError(
            "OUTPUT_SIZE_MISMATCH",
            "成片写入大小异常：实际 %d 字节，预期 %d 字节。"
            % (actual_bytes, expected_bytes))

    return {
        "output_path": out_path,
        "output_bytes": actual_bytes,
        "frames": plan.out_frames,
        "sample_rate": plan.rate,
        "time_reference": plan.t0,
        "riff_size": plan.riff_size,
        "data_size": plan.data_size,
        "left_offset_samples": plan.left_offset,
        "right_offset_samples": plan.right_offset,
        "earlier_side": plan.earlier_side,
    }


def process_files(left_path: str, left_name: str,
                  right_path: str, right_name: str,
                  out_path: str) -> Dict[str, object]:
    """Full pipeline used by both the web server and the CLI."""
    left = inspect_file(left_path, left_name)
    right = inspect_file(right_path, right_name)
    plan = plan_merge(left, right)
    result = merge_tracks(left, right, out_path, plan)
    result["left"] = {
        "name": left.name, "sample_rate": left.sample_rate,
        "frames": left.frames, "time_reference": left.time_reference,
        "duration_seconds": (left.frames / left.sample_rate
                             if left.sample_rate else None),
    }
    result["right"] = {
        "name": right.name, "sample_rate": right.sample_rate,
        "frames": right.frames, "time_reference": right.time_reference,
        "duration_seconds": (right.frames / right.sample_rate
                             if right.sample_rate else None),
    }
    return result


# ---------------------------------------------------------------------------
# CLI (handy for scripting / smoke tests; the web app is the main interface)
# ---------------------------------------------------------------------------

def _cli(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Merge two 16-bit mono BWF tracks into one stereo BWF.")
    parser.add_argument("--left", required=True, help="left-track BWF path")
    parser.add_argument("--right", required=True, help="right-track BWF path")
    parser.add_argument("--out", required=True, help="output stereo BWF path")
    args = parser.parse_args(argv)
    try:
        result = process_files(args.left, os.path.basename(args.left),
                               args.right, os.path.basename(args.right),
                               args.out)
    except BwfError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2),
              file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "result": result}, ensure_ascii=False,
                     indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
