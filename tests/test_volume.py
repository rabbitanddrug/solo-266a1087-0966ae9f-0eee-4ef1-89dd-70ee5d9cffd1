#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the persistent master work volume feature.

Covers:
* v1 creation, single-track punch-in (left/right), timeline extension with
  zero fill and earliest-TimeReference master origin;
* strict upload validation (bad signature / out-of-bounds / truncation /
  incomplete final frame / rate mismatch) never mutating the current version;
* RIFF size guard on punch-in;
* rendered stereo BWF is player-readable and byte-identical for shared blobs;
* crash recovery (partial staging, torn manifest, repeated restarts);
* compaction space bound (master render + 1 MiB) and pin protection;
* bounded render memory;
* end-to-end HTTP flow including concurrent slow download + punch + compact.
"""

import http.client
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import tracemalloc
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "server")
sys.path.insert(0, SERVER)
sys.path.insert(0, HERE)

import bwfmerge  # noqa: E402
import server as srv  # noqa: E402
import volume as vol  # noqa: E402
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


def expect_error(label, fn, code, file_name=None, current_unchanged=None):
    before = (current_unchanged.status()["current_version"]
              if current_unchanged is not None else None)
    try:
        fn()
    except bwfmerge.BwfError as exc:
        ok = (exc.code == code and
              (file_name is None or exc.file == file_name))
        check(ok, label, "got %s file=%s msg=%s" % (exc.code, exc.file, exc))
        if current_unchanged is not None:
            st = current_unchanged.status()
            check(st["current_version"] == before,
                  label + " -> current version unchanged", str(st))
        return exc
    except Exception as exc:  # noqa: BLE001
        check(False, label, "raised %r" % exc)
        return None
    check(False, label + " (no error)")
    return None


def write(tmp, name, samples, tr, rate=48000, **kw):
    os.makedirs(tmp, exist_ok=True)
    path = os.path.join(tmp, name)
    write_bwf(path, samples, time_reference=tr, rate=rate, **kw)
    return path


def stereo_samples(path, rate=48000):
    info = read_output_stereo(path, rate=rate)
    return info


# ---------------------------------------------------------------------------
# Core lifecycle
# ---------------------------------------------------------------------------

def test_lifecycle(tmp, data_dir):
    print("test_lifecycle: create + left/right punches + geometry")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()

    lp = write(tmp, "l1.wav", [100 + i for i in range(100)], tr=1000)
    rp = write(tmp, "r1.wav", [200 + i for i in range(60)], tr=1040)
    volume, manifest = manager.create_volume(
        lp, "l1.wav", rp, "r1.wav")
    check(manifest["version"] == 1, "v1 created")

    st = volume.status()
    # L: 1000..1100 ; R: 1040..1100 ; t0=1000 ; frames=100
    check(st["current_version"] == 1 and st["frames"] == 100,
          "v1 frames=100", str(st["frames"]))
    check(st["time_reference"] == 1000, "v1 TimeReference = earliest 1000")
    check(st["sample_rate"] == 48000, "rate stored on volume")

    out = os.path.join(tmp, "v1.wav")
    volume.render_to_file(1, out)
    info = stereo_samples(out)
    check(info["frames"] == 100 and info["bext_tr"] == 1000,
          "v1 render frames + bext TR")
    check(info["left"] == [100 + i for i in range(100)],
          "v1 left byte-preserved")
    check(info["right"][:40] == [0] * 40 and
          info["right"][40:] == [200 + i for i in range(60)],
          "v1 right aligned at frame 40 with zero lead")

    # punch the LEFT track: longer, extends the timeline at both ends.
    lp2 = write(tmp, "l2.wav", [300 + i for i in range(200)], tr=900)
    staged = volume.stage_punch(lp2, "l2.wav", "left")
    check(staged["base_version"] == 1 and staged["planned_version"] == 2,
          "punch staged without changing current", str(staged))
    st = volume.status()
    check(st["current_version"] == 1, "current stays v1 while staged")
    manifest2 = volume.confirm_punch(staged["token"])
    check(manifest2["version"] == 2, "confirm returns incrementing v2")
    st = volume.status()
    # L: 900..1100 (200); R kept: 1040..1100; t0=900; frames=200
    check(st["current_version"] == 2 and st["frames"] == 200,
          "v2 frames=200 (timeline extended)", str(st["frames"]))
    check(st["time_reference"] == 900, "v2 TR = new earliest 900")

    out = os.path.join(tmp, "v2.wav")
    volume.render_to_file(2, out)
    info = stereo_samples(out)
    check(info["left"] == [300 + i for i in range(200)],
          "v2 left replaced verbatim")
    check(info["right"][:140] == [0] * 140 and
          info["right"][140:] == [200 + i for i in range(60)],
          "v2 right retained, shifted to frame 140")
    check(info["bext_tr"] == 900, "v2 rendered bext TR 900")

    # punch the RIGHT track: extends further at the end.
    rp2 = write(tmp, "r2.wav", [400 + i for i in range(80)], tr=1080)
    staged = volume.stage_punch(rp2, "r2.wav", "right")
    manifest3 = volume.confirm_punch(staged["token"])
    check(manifest3["version"] == 3, "second punch -> v3")
    st = volume.status()
    # L: 900..1100; R: 1080..1160; t0=900; frames=260
    check(st["frames"] == 260 and st["time_reference"] == 900,
          "v3 frames=260 (right extends end)", str(st))
    out = os.path.join(tmp, "v3.wav")
    volume.render_to_file(3, out)
    info = stereo_samples(out)
    check(info["left"] == [300 + i for i in range(200)] + [0] * 60,
          "v3 left retained with zero tail")
    check(info["right"][:180] == [0] * 180 and
          info["right"][180:] == [400 + i for i in range(80)],
          "v3 right replaced at frame 180")

    # historical versions still render before compaction.
    out = os.path.join(tmp, "v1-again.wav")
    volume.render_to_file(1, out)
    info_old = stereo_samples(out)
    check(info_old["left"] == [100 + i for i in range(100)],
          "v1 still downloadable after later confirms")
    return volume


def test_riff_limit_punch(tmp, volume):
    print("test_riff_limit_punch: oversized punch rejected, version intact")
    big = write(tmp, "huge.wav", [1, 2], tr=3_000_000_000)
    before = volume.status()["current_version"]

    def go():
        staged = volume.stage_punch(big, "huge.wav", "left")
        volume.confirm_punch(staged["token"])

    expect_error("RIFF limit on punch", go, "RIFF_SIZE_LIMIT_EXCEEDED",
                 current_unchanged=volume)
    check(volume.status()["current_version"] == before,
          "no new version after RIFF-limit rejection")
    check(not any(t.startswith("punch-")
                  for t in os.listdir(volume.staging_dir)),
          "failed punch left no staging entry")


def test_validation_errors(tmp, data_dir):
    print("test_validation_errors: bad uploads never change the volume")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    lp = write(tmp, "g-l.wav", [1, 2, 3, 4], tr=0)
    rp = write(tmp, "g-r.wav", [5, 6, 7, 8], tr=0)
    volume, _ = manager.create_volume(lp, "g-l.wav", rp, "g-r.wav")

    def stage(path, name, side="left"):
        volume.stage_punch(path, name, side)

    # bad RIFF signature
    p = write(tmp, "bad-riff.wav", [1, 2, 3], tr=0)
    patch_bytes(p, 0, b"XXXX")
    expect_error("bad RIFF signature", lambda: stage(p, "bad-riff.wav"),
                 "BAD_RIFF_SIGNATURE", "bad-riff.wav", volume)

    # bad WAVE signature -> offset 8
    p = write(tmp, "bad-wave.wav", [1, 2, 3], tr=0)
    patch_bytes(p, 8, b"XXXX")
    exc = expect_error("bad WAVE signature",
                       lambda: stage(p, "bad-wave.wav"),
                       "BAD_WAVE_SIGNATURE", "bad-wave.wav", volume)
    check(exc is not None and exc.offset == 8, "WAVE error offset 8")

    # chunk out of bounds -> offset = chunk header
    p = write(tmp, "oob.wav", [1, 2, 3], tr=0)
    data_hdr = find_chunk(p, b"data")
    patch_bytes(p, data_hdr + 4, (0x00100000).to_bytes(4, "little"))
    exc = expect_error("chunk OOB", lambda: stage(p, "oob.wav"),
                       "CHUNK_OUT_OF_BOUNDS", "oob.wav", volume)
    check(exc is not None and exc.offset == data_hdr,
          "OOB error points at chunk header")

    # truncated mid-data
    p = write(tmp, "trunc.wav", list(range(200)), tr=0)
    truncate_file(p, int(os.path.getsize(p) * 0.55))
    expect_error("truncated upload", lambda: stage(p, "trunc.wav"),
                 "CHUNK_OUT_OF_BOUNDS", "trunc.wav", volume)

    # incomplete final frame (odd data)
    p = write(tmp, "odd.wav", [1, 2, 3], tr=0, odd_data=True)
    expect_error("incomplete final frame", lambda: stage(p, "odd.wav"),
                 "INCOMPLETE_PCM_FRAME", "odd.wav", volume)

    # sample-rate mismatch
    p = write(tmp, "r44.wav", [1, 2], tr=0, rate=44100)
    expect_error("rate mismatch", lambda: stage(p, "r44.wav"),
                 "SAMPLE_RATE_MISMATCH", "r44.wav", volume)

    # invalid side
    expect_error("invalid side",
                 lambda: volume.stage_punch(lp, "g-l.wav", "middle"),
                 "INVALID_SIDE")

    check(volume.status()["current_version"] == 1,
          "volume still at v1 after every rejection")


def test_cancel_and_dedup(tmp, data_dir):
    print("test_cancel_and_dedup: cancel punch, shared blobs")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    lp = write(tmp, "d-l.wav", [10 + i for i in range(20)], tr=0)
    rp = write(tmp, "d-r.wav", [20 + i for i in range(10)], tr=5)
    volume, _ = manager.create_volume(lp, "d-l.wav", rp, "d-r.wav")

    punch = write(tmp, "p.wav", [99 + i for i in range(20)], tr=2)
    staged = volume.stage_punch(punch, "p.wav", "left")
    volume.cancel_punch(staged["token"])
    check(volume.status()["current_version"] == 1, "cancel keeps v1")
    check(not os.path.exists(volume.punch_path(staged["token"])),
          "staging entry removed on cancel")

    # re-stage identical content -> same content-addressed blob name.
    staged2 = volume.stage_punch(punch, "p.wav", "left")
    check(staged2["blob"] == staged["blob"],
          "identical uploads share one blob", staged2["blob"])
    volume.confirm_punch(staged2["token"])
    check(volume.status()["current_version"] == 2, "confirm after cancel works")

    # re-punching with the exact original left bytes reuses its blob.
    staged3 = volume.stage_punch(lp, "d-l.wav", "left")
    check(os.path.exists(volume.blob_path(staged3["blob"])),
          "historical v1 blob still present for re-punch dedup")


def test_crash_recovery(tmp, data_dir):
    print("test_crash_recovery: partial writes, torn manifest, repeated restart")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    lp = write(tmp, "c-l.wav", [i for i in range(50)], tr=100)
    rp = write(tmp, "c-r.wav", [i + 500 for i in range(20)], tr=120)
    volume, _ = manager.create_volume(lp, "c-l.wav", rp, "c-r.wav")
    punch = write(tmp, "c-p.wav", [i + 900 for i in range(30)], tr=80)
    staged = volume.stage_punch(punch, "c-p.wav", "right")
    v2_path = volume.manifest_path(2)
    volume.confirm_punch(staged["token"])
    check(os.path.exists(v2_path) and volume.status()["current_version"] == 2,
          "v2 confirmed before crash simulation")

    # --- crash 1: a new upload is mid-flight (staging + temp blob) --------
    punch2 = write(tmp, "c-p2.wav", [7 + i for i in range(10)], tr=0)
    staged_b = volume.stage_punch(punch2, "c-p2.wav", "left")
    # Simulate a torn third manifest and a half-written blob / json.
    torn_manifest = volume.manifest_path(3)
    with open(torn_manifest, "w") as fh:
        fh.write('{"version": 3, "tracks": {"left": {"blob": "missing')
    tmp_blob = os.path.join(volume.blobs_dir, ".tmp.blob." + uuid.uuid4().hex)
    with open(tmp_blob, "wb") as fh:
        fh.write(b"\x00" * 123)
    tmp_json = os.path.join(volume.staging_dir,
                            ".tmp.json." + uuid.uuid4().hex)
    with open(tmp_json, "wb") as fh:
        fh.write(b"{not json")

    # Restart on the same directory (simulates container restart).
    manager2 = vol.VolumeManager(data_dir)
    manager2.initialize_storage()
    volume2 = manager2.get(volume.id)
    st = volume2.status()
    check(st["current_version"] == 2,
          "after restart: torn v3 ignored, current remains v2", str(st))
    check(not os.path.exists(torn_manifest), "torn manifest purged")
    check(not os.path.exists(tmp_blob) and not os.path.exists(tmp_json),
          "temp fragments purged")
    check(not os.path.exists(volume2.punch_path(staged_b["token"])),
          "unconfirmed staging discarded")

    # confirmed v2 still renders correctly.
    out = os.path.join(tmp, "recovered-v2.wav")
    volume2.render_to_file(2, out)
    info = stereo_samples(out)
    # v2: L 100..150; R 80..110 (30); t0=80; frames=70; R at frame 0..29,
    # L at frame 20..69.
    check(info["frames"] == 70 and info["bext_tr"] == 80,
          "recovered v2 geometry intact")
    check(info["right"][:30] == [900 + i for i in range(30)],
          "recovered v2 right samples intact")
    check(info["left"][:20] == [0] * 20 and
          info["left"][20:] == [i for i in range(50)],
          "recovered v2 left samples intact")

    # A new confirm after recovery gets v3 (no collision with torn file).
    staged_c = volume2.stage_punch(punch2, "c-p2.wav", "left")
    m3 = volume2.confirm_punch(staged_c["token"])
    check(m3["version"] == 3, "post-recovery confirm allocates v3 cleanly")

    # --- crash 2: meta.json lost; manifests survive ------------------------
    os.unlink(os.path.join(volume2.dir, "meta.json"))
    manager3 = vol.VolumeManager(data_dir)
    manager3.initialize_storage()
    volume3 = manager3.get(volume.id)
    check(volume3.status()["current_version"] == 3,
          "meta.json rebuilt from manifests -> v3")

    # --- repeated restarts are idempotent and leave the volume readable ---
    for _ in range(3):
        vol.VolumeManager(data_dir).initialize_storage()
    volume4 = vol.VolumeManager(data_dir).get(volume.id)
    st = volume4.status()
    check(st["current_version"] == 3, "repeated restarts keep v3", str(st))
    out = os.path.join(tmp, "recovered-v3.wav")
    volume4.render_to_file(3, out)
    check(read_output_stereo(out)["frames"] == st["frames"],
          "v3 render after repeated restarts")


def test_compaction(tmp, data_dir):
    print("test_compaction: bound = master render + 1 MiB, pins protect old v")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    # Larger tracks so the 1 MiB allowance is meaningfully testable.
    n = 200_000
    lp = write(tmp, "k-l.wav", [(i % 1000) for i in range(n)], tr=0)
    rp = write(tmp, "k-r.wav", [(i % 777) for i in range(n)], tr=1000)
    volume, _ = manager.create_volume(lp, "k-l.wav", rp, "k-r.wav")
    for v in range(2, 5):
        p = write(tmp, "k-p%d.wav" % v,
                  [(i + v) % 2000 for i in range(n + v * 1234)], tr=v * 50)
        staged = volume.stage_punch(p, "k-p%d.wav" % v, "left")
        volume.confirm_punch(staged["token"])
    st = volume.status()
    check(st["current_version"] == 4 and st["versions_on_disk"] == 4,
          "four versions on disk before compact")

    result = volume.compact()
    st = volume.status()
    check(st["versions_on_disk"] == 1, "history manifests pruned")
    check(result["freed_bytes"] > 0, "compaction freed bytes",
          str(result))
    bound = st["render_bytes"] + vol.COMPACT_ALLOWANCE
    check(st["disk_bytes"] <= bound,
          "post-compact disk <= master render + 1 MiB",
          "disk=%d bound=%d" % (st["disk_bytes"], bound))

    # current version still renders identically.
    out = os.path.join(tmp, "k-v4.wav")
    volume.render_to_file(4, out)
    info = stereo_samples(out)
    check(info["frames"] == st["frames"] and info["bext_tr"] == st["time_reference"],
          "current master renders after compaction")

    # pruned version is reported as expired/not-found rather than crashing.
    try:
        volume.get_manifest(1)
        check(False, "v1 manifest pruned")
    except bwfmerge.BwfError as exc:
        check(exc.code in ("VERSION_EXPIRED", "VERSION_NOT_FOUND"),
              "pruned version error code", exc.code)

    # pin protection: build a fresh multi-version volume and hold v1.
    lp2 = write(tmp, "pin-l.wav",
                [(i % 30000) - 15000 for i in range(300_000)], tr=0)
    rp2 = write(tmp, "pin-r.wav",
                [(i % 20000) - 10000 for i in range(300_000)], tr=10)
    volume2, _ = manager.create_volume(lp2, "pin-l.wav", rp2, "pin-r.wav")
    p2 = write(tmp, "pin-p.wav",
               [(i % 30000) - 14999 for i in range(300_000)], tr=5)
    staged = volume2.stage_punch(p2, "pin-p.wav", "left")
    volume2.confirm_punch(staged["token"])
    volume2.register_pin(1)
    volume2.compact()
    check(os.path.exists(volume2.manifest_path(1)),
          "pinned v1 manifest retained during compact")
    out = os.path.join(tmp, "pin-v1.wav")
    volume2.render_to_file(1, out)
    check(read_output_stereo(out)["frames"] >= 300_000,
          "pinned v1 still renders during/after compact")
    volume2.unregister_pin(1)
    volume2.compact()
    check(not os.path.exists(volume2.manifest_path(1)),
          "v1 reclaimed once the pin is gone")


def test_pin_refcount(tmp, data_dir):
    print("test_pin_refcount: concurrent downloads of one version")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    lp = write(tmp, "pf-l.wav",
               [(i % 30000) - 15000 for i in range(100_000)], tr=0)
    rp = write(tmp, "pf-r.wav",
               [(i % 20000) - 10000 for i in range(100_000)], tr=10)
    volume, _ = manager.create_volume(lp, "pf-l.wav", rp, "pf-r.wav")
    # Two concurrent download sessions of v1.
    t1, p1, n1 = volume.begin_download(1)
    t2, p2, n2 = volume.begin_download(1)
    check(volume._pins.get(1) == 2, "two sessions -> pin count 2",
          str(volume._pins))
    check(os.path.exists(p1) and os.path.exists(p2),
          "two distinct download temp renders")
    # A punch makes v2 so v1 would otherwise be prunable.
    punch = write(tmp, "pf-p.wav",
                  [(i % 30000) - 14999 for i in range(100_000)], tr=5)
    staged = volume.stage_punch(punch, "pf-p.wav", "left")
    volume.confirm_punch(staged["token"])
    # First session ends; the second still protects v1.
    volume.finish_download(1, t1, p1)
    check(volume._pins.get(1) == 1, "one session remains -> count 1")
    result = volume.compact()
    check(1 in result["kept_versions"],
          "v1 retained while a download session is active")
    check(os.path.exists(volume.manifest_path(1)),
          "v1 manifest still present after compact")
    # Second session ends; now compaction can reclaim v1.
    volume.finish_download(1, t2, p2)
    check(1 not in volume._pins, "pin fully released")
    check(not os.path.exists(p1) and not os.path.exists(p2),
          "download temp files removed")
    volume.compact()
    check(not os.path.exists(volume.manifest_path(1)),
          "v1 reclaimed after every download finished")


def test_recovery_after_compact(tmp, data_dir):
    print("test_recovery_after_compact: pruned history then restart keeps "
          "current")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    lp = write(tmp, "rc-l.wav", [i for i in range(1000)], tr=1000)
    rp = write(tmp, "rc-r.wav", [i + 5 for i in range(800)], tr=1040)
    volume, _ = manager.create_volume(lp, "rc-l.wav", rp, "rc-r.wav")
    punch = write(tmp, "rc-p.wav", [i + 9 for i in range(1500)], tr=900)
    staged = volume.stage_punch(punch, "rc-p.wav", "left")
    volume.confirm_punch(staged["token"])
    check(volume.status()["current_version"] == 2, "v2 confirmed")
    # Prune all history; only the v2 manifest + its blobs remain.
    volume.compact()
    check(os.listdir(volume.versions_dir) == ["v000002.json"],
          "only v2 manifest left after compact")

    # Simulate a restart on the same directory (history no longer starts at 1).
    manager2 = vol.VolumeManager(data_dir)
    manager2.initialize_storage()
    volume2 = manager2.get(volume.id)
    st = volume2.status()
    check(st["current_version"] == 2 and st["versions_on_disk"] == 1,
          "restart after compaction recovers v2 as current", str(st))
    check(st["next_version"] == 3, "next version is v3 (no collision)")
    out = os.path.join(tmp, "rc-out.wav")
    volume2.render_to_file(2, out)
    info = stereo_samples(out)
    check(info["frames"] == 1500 and info["bext_tr"] == 900,
          "recovered current master renders correctly")

    # A subsequent confirm allocates v3 cleanly and survives another restart.
    punch2 = write(tmp, "rc-p2.wav", [i + 1 for i in range(600)], tr=2000)
    staged2 = volume2.stage_punch(punch2, "rc-p2.wav", "right")
    m3 = volume2.confirm_punch(staged2["token"])
    check(m3["version"] == 3, "post-compact-recovery confirm -> v3")
    vol.VolumeManager(data_dir).initialize_storage()
    st3 = vol.VolumeManager(data_dir).get(volume.id).status()
    check(st3["current_version"] == 3, "v3 survives another restart")


def test_render_memory(tmp, data_dir):
    print("test_render_memory: render memory stays bounded")
    manager = vol.VolumeManager(data_dir)
    manager.initialize_storage()
    n = 2_000_000
    lp = write(tmp, "m-l.wav", [(i % 30000) - 15000 for i in range(n)], tr=0)
    rp = write(tmp, "m-r.wav", [(i % 20000) - 10000 for i in range(n)],
               tr=12345)
    volume, _ = manager.create_volume(lp, "m-l.wav", rp, "m-r.wav")
    out = os.path.join(tmp, "m-out.wav")
    tracemalloc.start()
    volume.render_to_file(1, out)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    check(peak < 64 * 1024 * 1024,
          "render peak < 64 MiB for 2M-frame tracks (%.1f MiB)"
          % (peak / 1048576), "peak=%d" % peak)
    info = stereo_samples(out)
    check(info["right"][12345] == (0 % 20000) - 10000,
          "large render alignment spot check")


# A small driver run in a *separate process* so it can be SIGKILLed while it
# holds unconfirmed writes, proving the parent process's recovery contract
# under a real forced stop (not just an in-process simulation).
_KILL_DRIVER = r'''
import os, sys, time
sys.path.insert(0, %(server)r)
sys.path.insert(0, %(tests)r)
import volume as vol
from bwf_fixtures import write_bwf
data_dir, fdir, mode = sys.argv[1], sys.argv[2], sys.argv[3]
mgr = vol.VolumeManager(data_dir)
mgr.initialize_storage()
def w(name, n, tr):
    p = os.path.join(fdir, name)
    write_bwf(p, [(i %% 30000) - 15000 for i in range(n)], time_reference=tr)
    return p
lp, rp = w("k-l.wav", 1000, 0), w("k-r.wav", 1000, 5)
volume, _ = mgr.create_volume(lp, "k-l.wav", rp, "k-r.wav")
pp = w("k-p.wav", 500, 2000)
staged = volume.stage_punch(pp, "k-p.wav", "left")
# Leave an obvious partial write behind, like a force-kill mid-commit.
with open(os.path.join(volume.blobs_dir, ".tmp.blob.deadbeef"), "wb") as fh:
    fh.write(b"\x00" * 999)
with open(os.path.join(volume.versions_dir, "v000002.json"), "w") as fh:
    fh.write("{broken")
if mode == "stage":
    pass  # die while the punch is only staged
elif mode == "download":
    volume.begin_download(1)  # pin + temp render, then die without finishing
# Print the volume id, then block until killed.
print(volume.id, flush=True)
while True:
    time.sleep(1)
'''


def _run_kill_case(tmp, data_dir, mode):
    import subprocess
    fdir = os.path.join(tmp, "kill-fixtures")
    os.makedirs(fdir, exist_ok=True)
    script = os.path.join(tmp, "kill_driver.py")
    with open(script, "w") as fh:
        fh.write(_KILL_DRIVER % {"server": SERVER, "tests": HERE})
    root = os.path.join(data_dir, "kill-" + mode)
    os.makedirs(root, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-I", script, root, fdir, mode],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline()
    volume_id = line.strip()
    check(len(volume_id) == 32, "driver reported volume id (%s)" % mode)
    # Forced stop with no chance to run any cleanup / finally blocks.
    proc.kill()
    proc.wait(timeout=10)
    check(proc.returncode and proc.returncode < 0,
          "driver died from SIGKILL (%s)" % mode)

    # Restart on the same directory (and again, repeatedly).
    mgr = vol.VolumeManager(root)
    mgr.initialize_storage()
    mgr.initialize_storage()
    volume = mgr.get(volume_id)
    st = volume.status()
    check(st["current_version"] == 1,
          "after SIGKILL (%s): confirmed v1 intact, staged write not applied"
          % mode, str(st["current_version"]))
    check(not any(n.startswith(".tmp.") for n in
                  os.listdir(volume.blobs_dir)),
          "partial blob removed on recovery (%s)" % mode)
    check(not os.path.exists(volume.manifest_path(2)),
          "torn v2 manifest removed on recovery (%s)" % mode)
    check(not os.listdir(volume.staging_dir),
          "unconfirmed staging purged (%s)" % mode)
    check(not os.listdir(volume.downloads_dir()),
          "interrupted download temp purged (%s)" % mode)
    out = os.path.join(tmp, "kill-%s-v1.wav" % mode)
    volume.render_to_file(1, out)
    info = stereo_samples(out)
    check(info["frames"] == st["frames"] and info["bext_tr"] == 0,
          "confirmed v1 fully readable after SIGKILL (%s)" % mode)


def test_sigkill_recovery_cases(tmp, data_dir):
    print("test_sigkill_recovery: real SIGKILL + restart (staged & download)")
    _run_kill_case(tmp, data_dir, "stage")
    _run_kill_case(tmp, data_dir, "download")


# ---------------------------------------------------------------------------
# HTTP end-to-end + concurrency
# ---------------------------------------------------------------------------

def build_multipart(files, fields=None):
    boundary = "----voltest" + uuid.uuid4().hex
    body = bytearray()
    for key, value in (fields or []):
        body += ("--%s\r\n" % boundary).encode()
        body += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % key).encode()
        body += value.encode("utf-8") if isinstance(value, str) else value
        body += b"\r\n"
    for field, filename, data in files:
        body += ("--%s\r\n" % boundary).encode()
        body += ('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                 % (field, filename)).encode()
        body += b"Content-Type: audio/wav\r\n\r\n"
        body += data
        body += b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    return bytes(body), "multipart/form-data; boundary=%s" % boundary


def req(port, method, path, body=None, headers=None, raw=False, timeout=30):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    if raw:
        return conn, resp
    data = resp.read()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, hdrs, data


def file_bytes(tmp, name, samples, tr, **kw):
    path = write(tmp, name, samples, tr, **kw)
    with open(path, "rb") as fh:
        return fh.read()


def test_http_and_concurrency(tmp, data_dir, manager):
    print("test_http_and_concurrency: full HTTP flow + slow download races")
    # Reuse the process-wide manager (same instance the handler threads use)
    # so in-memory download pins are visible to compaction, as in production.
    srv.MANAGER = manager
    httpd = srv.make_server("127.0.0.1", 0, manager)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # Large enough (~8 MB) that a stalled client fills the socket buffer
        # and blocks the server's sendall, keeping the download pin active.
        lbytes = file_bytes(tmp, "h-l.wav",
                            [(i % 30000) - 15000 for i in range(1_000_000)], 1000)
        rbytes = file_bytes(tmp, "h-r.wav",
                            [(i % 20000) - 10000 for i in range(1_000_000)], 1040)

        # create v1
        body, ct = build_multipart(
            [("left", "h-l.wav", lbytes), ("right", "h-r.wav", rbytes)])
        status, hdrs, data = req(port, "POST", "/api/volumes", body,
                                 {"Content-Type": ct,
                                  "Content-Length": str(len(body))})
        check(status == 201, "POST /api/volumes -> 201", str(status))
        payload = json.loads(data)
        vid = payload["volume_id"]
        check(payload["version"] == 1 and len(vid) == 32,
              "v1 + 32-char volume id")
        check(payload["status"]["disk_bytes"] > 0 and
              payload["status"]["frames"] == 1_000_040,
              "status includes disk bytes and frames")

        # status
        status, _, data = req(port, "GET", "/api/volumes/" + vid)
        check(status == 200 and json.loads(data)["status"]["current_version"] == 1,
              "GET volume status")

        # bad punch -> 400 JSON with file + offset, version unchanged
        bad = b"XXXX" + lbytes[4:]
        body, ct = build_multipart([("file", "broken.wav", bad)],
                                   fields=[("side", "left")])
        status, hdrs, data = req(port, "POST",
                                 "/api/volumes/%s/punches" % vid, body,
                                 {"Content-Type": ct,
                                  "Content-Length": str(len(body))})
        err = json.loads(data)["error"]
        check(status == 400 and err["code"] == "BAD_RIFF_SIGNATURE" and
              err["file"] == "broken.wav" and err["offset"] == 0,
              "bad punch -> 400 with file+offset", str(err))
        status, _, data = req(port, "GET", "/api/volumes/" + vid)
        check(json.loads(data)["status"]["current_version"] == 1,
              "version unchanged after rejected punch")

        # stage + confirm a right punch
        pbytes = file_bytes(tmp, "h-p.wav",
                            [900 + i for i in range(800)], 1080)
        body, ct = build_multipart([("file", "h-p.wav", pbytes)],
                                   fields=[("side", "right")])
        status, _, data = req(port, "POST",
                              "/api/volumes/%s/punches" % vid, body,
                              {"Content-Type": ct,
                               "Content-Length": str(len(body))})
        check(status == 202, "punch stage -> 202", str(status))
        token = json.loads(data)["punch_token"]
        status, _, data = req(
            port, "POST", "/api/volumes/%s/punches/%s" % (vid, token))
        check(status == 201 and json.loads(data)["version"] == 2,
              "punch confirm -> 201 v2")

        # unknown volume / unknown token
        status, _, _ = req(port, "GET", "/api/volumes/" + "0" * 32)
        check(status == 404, "unknown volume -> 404")
        status, _, data = req(
            port, "POST",
            "/api/volumes/%s/punches/%s" % (vid, "a" * 32))
        check(status == 404 and
              json.loads(data)["error"]["code"] == "PUNCH_NOT_FOUND",
              "unknown punch token -> 404")

        # ---- concurrent slow download of v1 + punches + compact ----------
        # To emulate a genuinely slow client (TCP backpressure blocking the
        # server's sendall), the download thread reads one byte, then stops
        # reading for a stall window while punches and compaction run.
        slow_errors = []
        first_byte = threading.Event()
        may_resume = threading.Event()
        check_holder = {}
        collected = bytearray()

        def slow_download_v1():
            conn = None
            try:
                conn, resp = req(
                    port, "GET",
                    "/api/volumes/%s/download/1" % vid, raw=True, timeout=60)
                check_holder["v1_status"] = resp.status
                check_holder["v1_len"] = int(
                    resp.getheader("Content-Length"))
                head = resp.read(1)
                if not head:
                    raise RuntimeError("no response byte")
                collected.extend(head)
                first_byte.set()
                # Stall: do not read until the main thread releases us.  The
                # server's socket send buffer fills and sendall blocks, so
                # its download session (and v1 pin) stays active.
                may_resume.wait(timeout=30)
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    collected.extend(chunk)
            except Exception as exc:  # noqa: BLE001
                slow_errors.append(repr(exc))
            finally:
                if conn is not None:
                    conn.close()

        dl = threading.Thread(target=slow_download_v1)
        dl.start()
        check(first_byte.wait(timeout=10), "slow download started")
        # Give the server a moment to block on socket backpressure.
        time.sleep(0.4)
        st, _, data = req(port, "GET", "/api/volumes/" + vid)
        check(1 in json.loads(data)["status"]["pins"],
              "v1 pin visible while the client is stalled")

        # punch v3 and v4 while the v1 download session is active.
        for v, tr in ((3, 2000), (4, 3000)):
            pb = file_bytes(tmp, "race-p%d.wav" % v,
                            [v * 10 + i for i in range(400)], tr)
            body, ct = build_multipart([("file", "race-p%d.wav" % v, pb)],
                                       fields=[("side", "left")])
            st, _, da = req(port, "POST",
                            "/api/volumes/%s/punches" % vid, body,
                            {"Content-Type": ct,
                             "Content-Length": str(len(body))})
            tok = json.loads(da)["punch_token"]
            st, _, da = req(
                port, "POST",
                "/api/volumes/%s/punches/%s" % (vid, tok))
            check(st == 201 and json.loads(da)["version"] == v,
                  "concurrent punch -> v%d" % v)

        # confirm the pin is still held right before compaction.
        st, _, data = req(port, "GET", "/api/volumes/" + vid)
        check(1 in json.loads(data)["status"]["pins"],
              "v1 still pinned after concurrent confirms")

        # compaction while the slow v1 download is active.
        st, _, da = req(port, "POST",
                        "/api/volumes/%s/compact" % vid)
        compact_body = json.loads(da)
        check(st == 200, "compact during slow download -> 200")
        check(1 in compact_body["compact"]["kept_versions"],
              "active download pins v1 through compaction",
              str(compact_body["compact"]))

        # Release the stalled client and let the transfer finish.
        may_resume.set()
        dl.join(timeout=60)
        check(not slow_errors, "slow download finished without errors",
              str(slow_errors))
        check(check_holder.get("v1_status") == 200,
              "download accepted at v1")
        check(len(collected) == check_holder.get("v1_len"),
              "download returned the full accepted v1 render",
              "%d vs %s" % (len(collected), check_holder.get("v1_len")))
        out = os.path.join(tmp, "slow-v1.wav")
        with open(out, "wb") as fh:
            fh.write(collected)
        info = stereo_samples(out)
        check(info["frames"] == 1_000_040 and info["bext_tr"] == 1000,
              "slow-downloaded file is the v1 master (not the newer v4)")

        # after the pin is gone, another compact prunes v1 and respects the
        # master+1 MiB bound even with no old download occupancy.
        st, _, da = req(port, "POST",
                        "/api/volumes/%s/compact" % vid)
        body2 = json.loads(da)
        status_st = body2["status"]
        check(status_st["disk_bytes"] <=
              status_st["render_bytes"] + (1 << 20),
              "no-pin compaction bound holds",
              "disk=%d render=%d" % (status_st["disk_bytes"],
                                     status_st["render_bytes"]))
        check(status_st["current_version"] == 4, "current remains v4")

        # current-version download (no explicit version) works and is WAV.
        st, hdrs, data = req(
            port, "GET", "/api/volumes/%s/download" % vid)
        check(st == 200 and hdrs.get("content-type", "").startswith("audio/wav"),
              "current download audio/wav")
        out = os.path.join(tmp, "http-current.wav")
        with open(out, "wb") as fh:
            fh.write(data)
        check(read_output_stereo(out)["frames"] == status_st["frames"],
              "current download frames match status")

        # volume list
        st, _, data = req(port, "GET", "/api/volumes")
        ids = [v["id"] for v in json.loads(data)["volumes"]]
        check(vid in ids, "volume listed")

        # original single-shot merge still works alongside volumes.
        body, ct = build_multipart(
            [("left", "h-l.wav", lbytes), ("right", "h-r.wav", rbytes)])
        st, hdrs, data = req(port, "POST", "/api/merge", body,
                             {"Content-Type": ct,
                              "Content-Length": str(len(body))})
        check(st == 200 and hdrs.get("content-type", "").startswith("audio/wav"),
              "legacy /api/merge unchanged")
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def main():
    tmp = tempfile.mkdtemp(prefix="bwf-test-vol-")
    data_root = tempfile.mkdtemp(prefix="bwf-vol-data-")
    print("fixture dir:", tmp)
    print("volume data root:", data_root)
    try:
        # Each test gets an isolated volume root under the same data parent.
        def root(name):
            d = os.path.join(data_root, name)
            os.makedirs(d, exist_ok=True)
            return d

        lc_tmp = os.path.join(tmp, "lc")
        os.makedirs(lc_tmp, exist_ok=True)
        volume = test_lifecycle(lc_tmp, root("lc"))
        test_riff_limit_punch(lc_tmp, volume)
        test_validation_errors(os.path.join(tmp, "ve"), root("ve"))
        test_cancel_and_dedup(os.path.join(tmp, "cd"), root("cd"))
        test_crash_recovery(os.path.join(tmp, "cr"), root("cr"))
        test_compaction(os.path.join(tmp, "cp"), root("cp"))
        test_pin_refcount(os.path.join(tmp, "pf"), root("pf"))
        test_recovery_after_compact(os.path.join(tmp, "rc"), root("rc"))
        test_render_memory(os.path.join(tmp, "mem"), root("mem"))
        test_sigkill_recovery_cases(os.path.join(tmp, "kill"), root("kill"))
        http_root = root("http")
        http_manager = vol.VolumeManager(http_root)
        http_manager.initialize_storage()
        test_http_and_concurrency(
            os.path.join(tmp, "http"), http_root, http_manager)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(data_root, ignore_errors=True)

    print("\n==== volume tests: %d passed, %d failed ====" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
