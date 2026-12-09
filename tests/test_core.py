#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Core pipeline tests: alignment math, byte-preservation, error offsets,
RIFF size guard, bounded memory, and the CLI."""

import json
import os
import subprocess
import sys
import tempfile
import tracemalloc

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "server")
sys.path.insert(0, SERVER)
sys.path.insert(0, HERE)

import bwfmerge  # noqa: E402
from bwf_fixtures import (  # noqa: E402
    find_chunk, patch_bytes, read_output_stereo, truncate_file, write_bwf,
)

PASS = 0
FAIL = 0


def check(cond, label, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  %s" % label)
    else:
        FAIL += 1
        print("  FAIL  %s  %s" % (label, detail))


def expect_error(label, fn, code, file_name=None, offset=None):
    try:
        fn()
    except bwfmerge.BwfError as exc:
        ok_code = exc.code == code
        ok_file = file_name is None or exc.file == file_name
        ok_off = offset is None or exc.offset == offset
        check(ok_code and ok_file and ok_off, label,
              "got code=%s file=%s offset=%s msg=%s"
              % (exc.code, exc.file, exc.offset, exc))
        d = exc.to_dict()
        check(d["error"]["code"] == code and "message" in d["error"],
              label + " (JSON shape)")
        if offset is not None:
            check(d["error"].get("offset_hex") == "0x%x" % offset,
                  label + " (offset_hex)", str(d["error"]))
        return exc
    except Exception as exc:  # noqa: BLE001
        check(False, label, "raised %r instead of BwfError" % exc)
        return None
    else:
        check(False, label, "no error raised")
        return None


def merge_pair(tmp, l_samples, r_samples, tr_l, tr_r, rate=48000,
               l_name="main.wav", r_name="ambient.wav", **kw):
    lp = os.path.join(tmp, l_name)
    rp = os.path.join(tmp, r_name)
    out = os.path.join(tmp, "out.wav")
    write_bwf(lp, l_samples, time_reference=tr_l, rate=rate, **kw)
    write_bwf(rp, r_samples, time_reference=tr_r, rate=rate, **kw)
    result = bwfmerge.process_files(lp, l_name, rp, r_name, out)
    return out, result


def test_basic_overlap(tmp):
    print("test_basic_overlap")
    l = [1000 + i for i in range(1000)]
    r = [2000 + i for i in range(500)]
    out, res = merge_pair(tmp, l, r, 100000, 100500)
    info = read_output_stereo(out)
    check(info["frames"] == 1000, "output frames = 1000", str(info["frames"]))
    check(info["bext_tr"] == 100000, "output TimeReference = earlier TR 100000",
          str(info["bext_tr"]))
    check(res["time_reference"] == 100000 and res["earlier_side"] == "left",
          "plan reports earlier=left")
    check(info["left"] == l, "left samples byte-preserved at frames 0..999",
          "first diff at %s" % next((i for i, (a, b) in enumerate(zip(info["left"], l)) if a != b), None))
    expected_right = [0] * 500 + r
    check(info["right"] == expected_right,
          "right zeros for first 500 frames then original R samples at offset 500",
          "len=%d" % len(info["right"]))
    check(info["riff_size"] + 8 == info["file_size"],
          "RIFF size field matches file size",
          "%d vs %d" % (info["riff_size"], info["file_size"]))
    check(info["riff_size"] == res["riff_size"], "header riff size matches plan")


def test_asymmetric_sparse(tmp):
    print("test_asymmetric_sparse")
    l = [100 + i for i in range(10)]
    r = [900 + i for i in range(3)]
    out, res = merge_pair(tmp, l, r, 0, 100)
    info = read_output_stereo(out)
    check(info["frames"] == 103, "frames = max(10,103)-0 = 103",
          str(info["frames"]))
    check(info["bext_tr"] == 0, "TR = 0")
    check(info["left"] == l + [0] * 93, "L at 0..9 then zeros")
    check(info["right"] == [0] * 100 + r, "R at frames 100..102, zeros before")
    check(res["left_offset_samples"] == 0 and res["right_offset_samples"] == 100,
          "offsets reported")


def test_right_earlier(tmp):
    print("test_right_earlier")
    l = [50 + i for i in range(20)]
    r = [70 + i for i in range(5)]
    out, res = merge_pair(tmp, l, r, 500, 100)
    info = read_output_stereo(out)
    check(info["frames"] == 420, "frames = max(520,105)-100 = 420",
          str(info["frames"]))
    check(info["bext_tr"] == 100, "TR = min = right's 100")
    check(info["right"] == r + [0] * 415, "R starts at frame 0")
    check(info["left"] == [0] * 400 + l, "L starts at frame 400")
    check(res["earlier_side"] == "right", "earlier side = right")


def test_equal_tr(tmp):
    print("test_equal_tr")
    l = [1, 2, 3]
    r = [4, 5, 6, 7]
    out, _ = merge_pair(tmp, l, r, 12345, 12345)
    info = read_output_stereo(out)
    check(info["frames"] == 4, "equal TR -> max length 4")
    check(info["left"] == l + [0], "L padded to 4")
    check(info["right"] == r, "R full")
    check(info["bext_tr"] == 12345, "TR preserved")


def test_no_bext_defaults_aligned(tmp):
    print("test_no_bext_defaults_at_zero")
    l = [11, 22]
    r = [33, 44, 55]
    out, res = merge_pair(tmp, l, r, 0, 0, bext=False)
    info = read_output_stereo(out)
    check(info["frames"] == 3, "no bext -> TR defaults 0 for both")
    check(info["left"] == l + [0] and info["right"] == r,
          "start-aligned merge works for plain WAV")
    check(info["bext_tr"] == 0, "output still carries bext with TR 0")


def test_errors(tmp):
    print("test_error_cases")
    good_l = os.path.join(tmp, "good-l.wav")
    good_r = os.path.join(tmp, "good-r.wav")
    write_bwf(good_l, [1, 2, 3, 4], time_reference=0)
    write_bwf(good_r, [5, 6, 7, 8], time_reference=0)

    # bad RIFF signature
    p = os.path.join(tmp, "bad-riff.wav")
    write_bwf(p, [1, 2, 3], time_reference=0)
    patch_bytes(p, 0, b"XXXX")
    expect_error("bad RIFF -> code+file+offset 0",
                 lambda: bwfmerge.inspect_file(p, "bad-riff.wav"),
                 "BAD_RIFF_SIGNATURE", "bad-riff.wav", 0)

    # bad WAVE signature
    p = os.path.join(tmp, "bad-wave.wav")
    write_bwf(p, [1, 2, 3], time_reference=0)
    patch_bytes(p, 8, b"XXXX")
    expect_error("bad WAVE -> offset 8",
                 lambda: bwfmerge.inspect_file(p, "bad-wave.wav"),
                 "BAD_WAVE_SIGNATURE", "bad-wave.wav", 8)

    # chunk declared out of bounds (data size inflated)
    p = os.path.join(tmp, "chunk-oob.wav")
    write_bwf(p, [1, 2, 3], time_reference=0)
    data_hdr = find_chunk(p, b"data")
    patch_bytes(p, data_hdr + 4, (0x00100000).to_bytes(4, "little"))
    expect_error("chunk out of bounds -> offset = chunk header",
                 lambda: bwfmerge.inspect_file(p, "chunk-oob.wav"),
                 "CHUNK_OUT_OF_BOUNDS", "chunk-oob.wav", data_hdr)

    # truncated file mid-data
    p = os.path.join(tmp, "truncated.wav")
    write_bwf(p, list(range(200)), time_reference=0)
    size = os.path.getsize(p)
    truncate_file(p, int(size * 0.55))
    exc = expect_error("truncated file rejected",
                       lambda: bwfmerge.inspect_file(p, "truncated.wav"),
                       "CHUNK_OUT_OF_BOUNDS", "truncated.wav")
    check(exc is not None and isinstance(exc.offset, int) and exc.offset >= 12,
          "truncation reports a concrete offset", str(getattr(exc, "offset", None)))

    # truncated chunk header (file ends with 3 bytes at chunk boundary)
    p = os.path.join(tmp, "chunk-hdr-trunc.wav")
    write_bwf(p, list(range(50)), time_reference=0)
    # Cut right after the fmt chunk, leaving a partial next chunk header.
    fmt_hdr = find_chunk(p, b"fmt ")
    import struct as _s
    fmt_size = _s.unpack_from("<I", open(p, "rb").read(), fmt_hdr + 4)[0]
    cut = fmt_hdr + 8 + fmt_size + (fmt_size & 1) + 3
    truncate_file(p, cut)
    expect_error("partial chunk header -> CHUNK_HEADER_TRUNCATED",
                 lambda: bwfmerge.inspect_file(p, "chunk-hdr-trunc.wav"),
                 "CHUNK_HEADER_TRUNCATED", "chunk-hdr-trunc.wav", cut - 3)

    # odd data payload -> incomplete final PCM frame
    p = os.path.join(tmp, "odd-data.wav")
    write_bwf(p, [1, 2, 3], time_reference=0, odd_data=True)
    data_hdr = find_chunk(p, b"data")
    data_size = _s.unpack_from("<I", open(p, "rb").read(), data_hdr + 4)[0]
    orphan = data_hdr + 8 + data_size - 1
    expect_error("odd data -> INCOMPLETE_PCM_FRAME at orphan byte",
                 lambda: bwfmerge.inspect_file(p, "odd-data.wav"),
                 "INCOMPLETE_PCM_FRAME", "odd-data.wav", orphan)

    # rate mismatch via full pipeline
    r44 = os.path.join(tmp, "r44.wav")
    write_bwf(r44, [1, 2], time_reference=0, rate=44100)
    expect_error("sample rate mismatch",
                 lambda: bwfmerge.process_files(good_l, "good-l.wav",
                                                r44, "r44.wav",
                                                os.path.join(tmp, "x.wav")),
                 "SAMPLE_RATE_MISMATCH")

    # non-mono / non-16bit rejected at plan
    stereo = os.path.join(tmp, "stereo.wav")
    # writer only supports mono16; craft a fmt with channels=2 by hand patch
    write_bwf(stereo, [1, 2, 3, 4], time_reference=0)
    fmt_hdr = find_chunk(stereo, b"fmt ")
    patch_bytes(stereo, fmt_hdr + 8 + 2, (2).to_bytes(2, "little"))  # channels
    expect_error("stereo input rejected",
                 lambda: bwfmerge.process_files(stereo, "stereo.wav",
                                                good_r, "good-r.wav",
                                                os.path.join(tmp, "y.wav")),
                 "UNSUPPORTED_FORMAT")


def test_riff_limit(tmp):
    print("test_riff_size_limit")
    lp = os.path.join(tmp, "huge-l.wav")
    rp = os.path.join(tmp, "huge-r.wav")
    out = os.path.join(tmp, "must-not-exist.wav")
    write_bwf(lp, [1, 2], time_reference=0)
    write_bwf(rp, [3, 4], time_reference=3_000_000_000)
    try:
        bwfmerge.process_files(lp, "huge-l.wav", rp, "huge-r.wav", out)
        check(False, "huge time gap must raise")
    except bwfmerge.BwfError as exc:
        check(exc.code == "RIFF_SIZE_LIMIT_EXCEEDED", "code RIFF_SIZE_LIMIT_EXCEEDED",
              exc.code)
        d = exc.to_dict()["error"]
        check(d["riff_size"] > bwfmerge.RIFF_SIZE_MAX, "reported riff size over limit",
              str(d.get("riff_size")))
    check(not os.path.exists(out), "no output file created when limit exceeded")


def test_memory_bounded(tmp):
    print("test_memory_bounded")
    n = 2_000_000  # 2M mono frames per track (~4 MiB each input)
    l_samples = [(i % 30000) - 15000 for i in range(n)]
    r_samples = [(i % 20000) - 10000 for i in range(n)]
    lp = os.path.join(tmp, "big-l.wav")
    rp = os.path.join(tmp, "big-r.wav")
    out = os.path.join(tmp, "big-out.wav")
    write_bwf(lp, l_samples, time_reference=0)
    write_bwf(rp, r_samples, time_reference=12345)
    del l_samples, r_samples
    tracemalloc.start()
    cur0, _ = tracemalloc.get_traced_memory()
    res = bwfmerge.process_files(lp, "big-l.wav", rp, "big-r.wav", out)
    cur1, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    check(res["frames"] == n + 12345, "large merge frame count", str(res["frames"]))
    check(peak < 64 * 1024 * 1024,
          "Python-tracked peak memory < 64 MiB for 2M-frame tracks (peak=%.1f MiB)"
          % (peak / 1048576), "peak=%d" % peak)
    info = read_output_stereo(out)
    # spot-check alignment at a few positions
    check(info["right"][0] == 0 and info["right"][12345] == (0 % 20000) - 10000,
          "large file alignment spot check R offset")
    check(info["left"][0] == (0 % 30000) - 15000, "large file L first sample")


def test_reuse(tmp):
    print("test_reuse_two_groups")
    out1, r1 = merge_pair(tmp, [1, 2], [3], 0, 10)
    info1 = read_output_stereo(out1)
    out2, r2 = merge_pair(tmp, [100, 200, 300], [400, 500], 5, 0)
    info2 = read_output_stereo(out2)
    check(info1["frames"] == 11 and info1["bext_tr"] == 0, "group1 ok")
    # group2: L tr=5 n=3 -> end 8; R tr=0 n=2 -> end 2; t0=0; N=8.
    check(info2["frames"] == 8 and info2["bext_tr"] == 0,
          "group2 ok (different files, no state leakage)", str(info2["frames"]))
    check(info2["right"][0:2] == [400, 500] and info2["left"][5:8] == [100, 200, 300],
          "group2 alignment correct",
          "L=%s R=%s" % (info2["left"], info2["right"]))


def test_cli(tmp):
    print("test_cli")
    lp = os.path.join(tmp, "cli-l.wav")
    rp = os.path.join(tmp, "cli-r.wav")
    out = os.path.join(tmp, "cli-out.wav")
    write_bwf(lp, [10, 20], time_reference=0)
    write_bwf(rp, [30], time_reference=5)
    proc = subprocess.run(
        [sys.executable, os.path.join(SERVER, "bwfmerge.py"),
         "--left", lp, "--right", rp, "--out", out],
        capture_output=True, text=True, timeout=60)
    check(proc.returncode == 0, "CLI success exit 0", proc.stderr[-500:])
    check(os.path.exists(out), "CLI output exists")
    payload = json.loads(proc.stdout)
    check(payload["ok"] is True and payload["result"]["frames"] == 6,
          "CLI JSON result frames=6", proc.stdout[:300])

    bad = os.path.join(tmp, "cli-bad.wav")
    write_bwf(bad, [1], time_reference=0)
    patch_bytes(bad, 0, b"NOPE")
    proc = subprocess.run(
        [sys.executable, os.path.join(SERVER, "bwfmerge.py"),
         "--left", bad, "--right", rp, "--out", os.path.join(tmp, "nope.wav")],
        capture_output=True, text=True, timeout=60)
    check(proc.returncode == 1, "CLI error exit 1")
    err_payload = json.loads(proc.stderr)
    e = err_payload["error"]
    check(e["file"] == "cli-bad.wav" and e["offset"] == 0,
          "CLI error JSON carries file and offset", proc.stderr[-300:])
    check(not os.path.exists(os.path.join(tmp, "nope.wav")), "CLI wrote no output on error")


def main():
    tmp = tempfile.mkdtemp(prefix="bwf-test-core-")
    print("fixture dir:", tmp)
    test_basic_overlap(tmp)
    test_asymmetric_sparse(tmp)
    test_right_earlier(tmp)
    test_equal_tr(tmp)
    test_no_bext_defaults_aligned(tmp)
    test_errors(tmp)
    test_riff_limit(tmp)
    test_memory_bounded(tmp)
    test_reuse(tmp)
    test_cli(tmp)
    print("\n==== core tests: %d passed, %d failed ====" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
