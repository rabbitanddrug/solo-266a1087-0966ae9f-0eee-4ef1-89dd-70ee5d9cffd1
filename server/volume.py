#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persistent BWF master work volumes with versioned punch-in support.

A *work volume* (工作卷) owns a stereo master timeline built from two 16-bit
mono BWF tracks (left / right).  Version 1 is created from an initial pair;
every confirmed punch-in replaces one track (positioned by its own
``bext.TimeReference``) while the other track is retained, producing a new
incrementing version.  The timeline always spans from the earliest track
TimeReference to the latest track end; uncovered regions are zero-filled.

Durability model (crash safety)
-------------------------------
* Uploaded PCM is extracted into **immutable, content-addressed blobs**
  (``blobs/<sha256>.<frames>.pcm``).  Blobs are first written to
  ``.tmp-*`` files, fsynced and atomically renamed.
* Each confirmed version is an **immutable JSON manifest** written with
  temp-file + atomic rename + directory fsync.
* The current-version pointer (``meta.json``) is likewise atomically replaced.
* Unconfirmed work lives only under ``staging/`` and is discarded on open,
  so a force-kill at any point leaves every confirmed version readable and
  every unconfirmed write without effect.  Recovery is idempotent and safe
  to run repeatedly.

Space model
-----------
* All I/O is streaming (fixed-size blocks / chunked pread); resident memory
  is independent of recording length.
* ``compact()`` deletes blobs and historical manifests unreachable from the
  current version and any in-flight (pinned) downloads.  With no old
  downloads pinning history, post-compaction occupancy is bounded by the
  current stereo master render size plus 1 MiB of metadata allowance.
* Downloads pin a specific version for their whole lifetime, so a slow
  download always renders the version that was accepted when it started,
  even while punches and compactions run concurrently.

Only the Python standard library is used.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys
import threading
import uuid
from array import array
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

import bwfmerge
from bwfmerge import (
    BEXT_FIXED_SIZE,
    BLOCK_FRAMES,
    BwfError,
    FMT_ID,
    OUTPUT_BYTES_PER_FRAME,
    PCM_SAMPLE_BYTES,
    RIFF_MAGIC,
    RIFF_SIZE_MAX,
    WAVE_MAGIC,
    BEXT_ID,
    DATA_ID,
    build_bext,
    inspect_file,
    plan_merge,
)

# ---------------------------------------------------------------------------
# Layout / naming constants
# ---------------------------------------------------------------------------

ID_BYTES = 16
ID_RE = __import__("re").compile(r"^[0-9a-f]{%d}$" % (ID_BYTES * 2))
TOKEN_RE = ID_RE
VERSION_RE = __import__("re").compile(r"^v(\d+)\.json$")

BLOB_PREFIX = ".tmp.blob."
JSON_PREFIX = ".tmp.json."
COMPACT_ALLOWANCE = 1 << 20  # 1 MiB metadata allowance for the disk bound

# Streaming copy block for blob extraction: 1 MiB.
EXTRACT_BLOCK = 1 << 20


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fsync_dir(path: str) -> None:
    """fsync a directory so that renames/unlinks inside it are durable."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically (temp + rename + dir fsync)."""
    directory = os.path.dirname(path) or "."
    tmp = os.path.join(directory, JSON_PREFIX + uuid.uuid4().hex)
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(directory)


def atomic_json(path: str, payload: Dict[str, Any]) -> None:
    atomic_write_bytes(
        path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def read_json(path: str) -> Dict[str, Any]:
    with open(path, "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Geometry:
    rate: int
    t0: int                 # master TimeReference (earliest track start)
    frames: int             # total stereo frames on the master timeline
    left_offset: int
    right_offset: int
    riff_size: int          # RIFF size field of a rendered stereo master
    data_size: int          # rendered data chunk payload bytes
    render_bytes: int       # full rendered stereo BWF file size
    earlier_side: str       # "left" | "right" | "equal"


def _riff_geometry(rate: int, tr_l: int, n_l: int,
                   tr_r: int, n_r: int) -> Geometry:
    if tr_l < tr_r:
        t0, earlier = tr_l, "left"
    elif tr_r < tr_l:
        t0, earlier = tr_r, "right"
    else:
        t0, earlier = tr_l, "equal"
    end = max(tr_l + n_l, tr_r + n_r)
    frames = end - t0
    if frames <= 0:
        raise BwfError("EMPTY_OUTPUT", "成片时间轴长度为 0：没有有效采样。")
    data_size = frames * OUTPUT_BYTES_PER_FRAME
    # Same header layout as bwfmerge.merge_tracks:
    # 4 ("WAVE") + (8 + 602 bext) + (8 + 16 fmt) + (8 + data)
    riff_size = 4 + (8 + BEXT_FIXED_SIZE) + (8 + 16) + (8 + data_size)
    if data_size > RIFF_SIZE_MAX or riff_size > RIFF_SIZE_MAX:
        raise BwfError(
            "RIFF_SIZE_LIMIT_EXCEEDED",
            "成片将超过 RIFF 32 位大小上限：本次需要 %d 帧立体声（data 块 %d 字节），"
            "RIFF 大小字段为 %d 字节（约 %.2f GiB），上限为 %d 字节（4 GiB-1）。"
            "当前工作卷版本保持不变。"
            % (frames, data_size, riff_size, riff_size / (1 << 30),
               RIFF_SIZE_MAX),
            output_frames=frames, data_size=data_size,
            riff_size=riff_size, riff_limit=RIFF_SIZE_MAX)
    return Geometry(
        rate=rate, t0=t0, frames=frames,
        left_offset=tr_l - t0, right_offset=tr_r - t0,
        riff_size=riff_size, data_size=data_size,
        render_bytes=riff_size + 8, earlier_side=earlier)


def _track_ref(track: Dict[str, Any]) -> int:
    return int(track.get("time_reference") or 0)


def geometry_from_manifest(manifest: Dict[str, Any]) -> Geometry:
    left = manifest["tracks"]["left"]
    right = manifest["tracks"]["right"]
    return _riff_geometry(
        int(manifest["sample_rate"]),
        _track_ref(left), int(left["frames"]),
        _track_ref(right), int(right["frames"]))


# ---------------------------------------------------------------------------
# Validation of an uploaded BWF against the volume spec
# ---------------------------------------------------------------------------

def _validate_mono_pcm16(info: bwfmerge.TrackInfo, rate: int) -> None:
    if info.sample_rate != rate:
        raise BwfError(
            "SAMPLE_RATE_MISMATCH",
            "补录件 %s 采样率为 %s Hz，与工作卷采样率 %s Hz 不一致；"
            "工作卷只接受同采样率补录件，当前版本保持不变。"
            % (info.name, info.sample_rate, rate),
            info.name,
            volume_rate=rate, upload_rate=info.sample_rate)
    if info.channels != 1 or info.bits_per_sample != 16:
        raise BwfError(
            "UNSUPPORTED_FORMAT",
            "补录件 %s 不是 16 位单声道 PCM（声道=%s，位深=%s）；"
            "工作卷只接受同规格 16-bit mono RIFF PCM，当前版本保持不变。"
            % (info.name, info.channels, info.bits_per_sample),
            info.name,
            channels=info.channels, bits_per_sample=info.bits_per_sample)


# ---------------------------------------------------------------------------
# Work volume
# ---------------------------------------------------------------------------

class Volume:
    """A single persistent work volume directory and its operations."""

    def __init__(self, root: str, volume_id: str) -> None:
        if not ID_RE.match(volume_id):
            raise ValueError("bad volume id")
        self.root = root
        self.id = volume_id
        self.dir = os.path.join(root, volume_id)
        self.blobs_dir = os.path.join(self.dir, "blobs")
        self.versions_dir = os.path.join(self.dir, "versions")
        self.staging_dir = os.path.join(self.dir, "staging")
        # Guards every metadata mutation (create/punch confirm/compact) and
        # the pin set.  Long-running renders never hold it.
        self.meta_lock = threading.RLock()
        # Reference-counted download pins: version -> active session count.
        # A plain set would drop the pin as soon as any one of several
        # concurrent downloads of the same version finished, even while
        # another transfer was still in flight.
        self._pins: Dict[int, int] = {}
        self._meta: Dict[str, Any] = {}

    # ----- paths / lifecycle ---------------------------------------------

    def ensure_dirs(self) -> None:
        for d in (self.dir, self.blobs_dir, self.versions_dir,
                  self.staging_dir, self.downloads_dir()):
            os.makedirs(d, exist_ok=True)

    def blob_path(self, name: str) -> str:
        # Blob names are content-addressed and generated by us; still verify
        # the shape to keep the path join strictly local.
        if not name or "/" in name or ".." in name or name.startswith("."):
            raise BwfError("BAD_BLOB_NAME", "非法的 blob 文件名：%r" % name)
        return os.path.join(self.blobs_dir, name)

    def manifest_path(self, version: int) -> str:
        return os.path.join(self.versions_dir, "v%06d.json" % version)

    def punch_path(self, token: str) -> str:
        if not TOKEN_RE.match(token):
            raise BwfError("PUNCH_NOT_FOUND", "补录会话不存在或已失效。")
        return os.path.join(self.staging_dir, "punch-%s.json" % token)

    # ----- recovery -------------------------------------------------------

    def recover(self) -> None:
        """Open / repair the volume after a (possibly dirty) shutdown.

        Idempotent: safe to run on every startup and repeatedly.  Confirmed
        versions remain readable; everything unconfirmed under staging/ and
        every partial temp write is discarded.
        """
        with self.meta_lock:
            self.ensure_dirs()

            # 1) Remove partial writes and all unconfirmed staging state.
            for folder in (self.blobs_dir, self.versions_dir, self.dir):
                try:
                    entries = os.listdir(folder)
                except FileNotFoundError:
                    continue
                for name in entries:
                    if name.startswith(".tmp."):
                        self._unlink_quiet(os.path.join(folder, name))
            for name in os.listdir(self.staging_dir):
                self._unlink_quiet(os.path.join(self.staging_dir, name))
            # Interrupted downloads never survive a restart: their in-memory
            # pin is gone, so the temp render is dead weight.
            dl_dir = os.path.join(self.dir, "downloads")
            if os.path.isdir(dl_dir):
                for name in os.listdir(dl_dir):
                    self._unlink_quiet(os.path.join(dl_dir, name))

            # 2) Scan version manifests, keeping only fully valid ones.
            valid: Dict[int, Dict[str, Any]] = {}
            for name in sorted(os.listdir(self.versions_dir)):
                match = VERSION_RE.match(name)
                if not match:
                    continue
                version = int(match.group(1))
                path = os.path.join(self.versions_dir, name)
                try:
                    manifest = read_json(path)
                    self._check_manifest_integrity(manifest, version)
                except (OSError, ValueError, KeyError, BwfError):
                    # A torn manifest cannot be a confirmed version; drop it.
                    self._unlink_quiet(path)
                    continue
                valid[version] = manifest

            # After compaction the version set need not be contiguous from 1:
            # historical manifests are legitimately pruned, leaving only the
            # current (and any pinned) versions.  Every manifest that survived
            # has already passed full integrity (blob presence + size).
            valid_versions = set(valid)

            # 3) Resolve the current pointer.
            meta: Dict[str, Any] = {}
            meta_path = os.path.join(self.dir, "meta.json")
            if os.path.exists(meta_path):
                try:
                    meta = read_json(meta_path)
                except (OSError, ValueError):
                    meta = {}
            declared = meta.get("current_version")
            if isinstance(declared, int) and declared in valid:
                current = declared
            else:
                current = max(valid_versions, default=0)

            # next_version must never collide with an on-disk manifest,
            # even one whose confirm died between manifest and meta swap.
            next_version = max(
                int(meta.get("next_version") or 1),
                (max(valid_versions) + 1 if valid_versions else 1))

            # 4) Drop blobs no surviving manifest references (no pins exist
            #    during startup; staging was already purged).
            referenced = self._referenced_blobs(valid.values())
            for name in os.listdir(self.blobs_dir):
                if name.startswith("."):
                    continue
                if name not in referenced:
                    self._unlink_quiet(os.path.join(self.blobs_dir, name))

            rate = (valid[current]["sample_rate"]
                    if current else meta.get("sample_rate"))
            self._meta = {
                "id": self.id,
                "current_version": current,
                "next_version": next_version,
                "sample_rate": rate,
                "created_at": meta.get("created_at", _utc_now()),
                "updated_at": _utc_now(),
            }
            atomic_json(meta_path, self._meta)

    def _check_manifest_integrity(self, manifest: Dict[str, Any],
                                  version: int) -> None:
        if int(manifest.get("version", -1)) != version:
            raise BwfError("BAD_MANIFEST", "版号与文件名不一致")
        tracks = manifest["tracks"]
        for side in ("left", "right"):
            track = tracks[side]
            blob = track["blob"]
            path = self.blob_path(blob)
            expect = int(track["frames"]) * PCM_SAMPLE_BYTES
            if os.path.getsize(path) != expect:
                raise BwfError("BLOB_MISSING",
                               "版本 %d 的 %s 轨 blob 不完整" % (version, side))

    @staticmethod
    def _unlink_quiet(path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            pass

    @staticmethod
    def _referenced_blobs(manifests: Iterator[Dict[str, Any]]) -> Set[str]:
        refs: Set[str] = set()
        for manifest in manifests:
            for side in ("left", "right"):
                refs.add(manifest["tracks"][side]["blob"])
        return refs

    # ----- blobs ----------------------------------------------------------

    def _extract_blob(self, info: bwfmerge.TrackInfo) -> str:
        """Copy a validated upload's PCM extents into an immutable blob.

        Streaming pread in fixed blocks; returns the content-addressed blob
        name.  Equal uploads share one blob (the temp copy is dropped).
        """
        self.ensure_dirs()
        tmp = os.path.join(self.blobs_dir,
                           BLOB_PREFIX + uuid.uuid4().hex)
        digest = hashlib.sha256()
        src_fd = os.open(info.path, os.O_RDONLY)
        out = open(tmp, "wb")
        total = 0
        try:
            for extent in info.data_extents:
                pos = 0
                while pos < extent.size:
                    nb = min(EXTRACT_BLOCK, extent.size - pos)
                    chunk = os.pread(src_fd, nb, extent.offset + pos)
                    if len(chunk) != nb:
                        raise BwfError(
                            "PCM_READ_TRUNCATED",
                            "文件 %s 提取 PCM 时在偏移 %d 遇到截断。"
                            % (info.name, extent.offset + pos),
                            info.name, extent.offset + pos)
                    out.write(chunk)
                    digest.update(chunk)
                    total += nb
                    pos += nb
            out.flush()
            os.fsync(out.fileno())
        finally:
            out.close()
            os.close(src_fd)

        expect = info.frames * PCM_SAMPLE_BYTES
        if total != expect:
            self._unlink_quiet(tmp)
            raise BwfError(
                "PCM_RANGE_INVALID",
                "文件 %s 的 PCM 字节数 %d 与帧数 %d 不匹配。"
                % (info.name, total, info.frames), info.name)

        name = "%s.%d.pcm" % (digest.hexdigest(), info.frames)
        final = self.blob_path(name)
        if os.path.exists(final):
            # Identical content already stored: share it, drop the duplicate.
            self._unlink_quiet(tmp)
        else:
            os.replace(tmp, final)
            _fsync_dir(self.blobs_dir)
        return name

    def _track_entry(self, info: bwfmerge.TrackInfo, blob: str,
                     reason: str) -> Dict[str, Any]:
        return {
            "blob": blob,
            "frames": info.frames,
            "time_reference": info.time_reference or 0,
            "source": info.name,
            "bext_date": info.bext_date.hex(),
            "bext_time": info.bext_time.hex(),
            "reason": reason,
        }

    # ----- create v1 ------------------------------------------------------

    def initialize(self, left_info: bwfmerge.TrackInfo,
                   right_info: bwfmerge.TrackInfo) -> Dict[str, Any]:
        """Populate a brand-new volume directory with version 1."""
        with self.meta_lock:
            self.ensure_dirs()
            left_blob = self._extract_blob(left_info)
            try:
                right_blob = self._extract_blob(right_info)
            except Exception:
                # Half-initialized volume: remove the first blob too.
                self._unlink_quiet(self.blob_path(left_blob))
                raise

            manifest = {
                "version": 1,
                "sample_rate": left_info.sample_rate,
                "created_at": _utc_now(),
                "reason": "create",
                "tracks": {
                    "left": self._track_entry(left_info, left_blob, "create"),
                    "right": self._track_entry(right_info, right_blob,
                                               "create"),
                },
            }
            geometry = geometry_from_manifest(manifest)
            manifest["time_reference"] = geometry.t0
            manifest["frames"] = geometry.frames
            atomic_json(self.manifest_path(1), manifest)

            self._meta = {
                "id": self.id,
                "current_version": 1,
                "next_version": 2,
                "sample_rate": left_info.sample_rate,
                "created_at": manifest["created_at"],
                "updated_at": manifest["created_at"],
            }
            atomic_json(os.path.join(self.dir, "meta.json"), self._meta)
            return manifest

    # ----- punch-in staging / confirm ------------------------------------

    def stage_punch(self, upload_path: str, upload_name: str,
                    side: str) -> Dict[str, Any]:
        """Validate a punch upload and stage it without touching the version.

        The current version never changes here; all mutation happens at
        :meth:`confirm_punch`.  Validation errors therefore leave the volume
        exactly as it was.
        """
        if side not in ("left", "right"):
            raise BwfError("INVALID_SIDE",
                           "补录轨道必须是 left 或 right，收到：%r。" % side)
        with self.meta_lock:
            current_version = int(self._meta["current_version"])
            if current_version <= 0:
                raise BwfError("VOLUME_EMPTY", "工作卷尚未建立，无法补录。")
            rate = int(self._meta["sample_rate"])
            base = read_json(self.manifest_path(current_version))

            # Strict structural validation (bad signature / out-of-bounds /
            # truncation / incomplete final frame all carry file + offset).
            info = inspect_file(upload_path, upload_name)
            _validate_mono_pcm16(info, rate)

            other = "right" if side == "left" else "left"
            kept = base["tracks"][other]
            tr_new = info.time_reference or 0
            if side == "left":
                geo = _riff_geometry(rate, tr_new, info.frames,
                                     _track_ref(kept), int(kept["frames"]))
            else:
                geo = _riff_geometry(rate,
                                     _track_ref(kept), int(kept["frames"]),
                                     tr_new, info.frames)

            # RIFF limit is enforced *before* any blob is written.
            assert geo.riff_size <= RIFF_SIZE_MAX

            blob = self._extract_blob(info)
            token = uuid.uuid4().hex
            staged = {
                "token": token,
                "side": side,
                "base_version": current_version,
                "planned_version": int(self._meta["next_version"]),
                "blob": blob,
                "frames": info.frames,
                "time_reference": tr_new,
                "source": info.name,
                "bext_date": info.bext_date.hex(),
                "bext_time": info.bext_time.hex(),
                "planned_time_reference": geo.t0,
                "planned_frames": geo.frames,
                "planned_riff_size": geo.riff_size,
                "planned_render_bytes": geo.render_bytes,
                "created_at": _utc_now(),
            }
            atomic_json(self.punch_path(token), staged)
            return staged

    def confirm_punch(self, token: str) -> Dict[str, Any]:
        """Commit a staged punch as the next immutable version."""
        if not TOKEN_RE.match(token):
            raise BwfError("PUNCH_NOT_FOUND", "补录会话不存在或已失效。")
        with self.meta_lock:
            path = self.punch_path(token)
            if not os.path.exists(path):
                raise BwfError("PUNCH_NOT_FOUND",
                               "补录会话不存在、已确认或已取消。")
            staged = read_json(path)
            current_version = int(self._meta["current_version"])
            base = read_json(self.manifest_path(current_version))
            side = staged["side"]
            other = "right" if side == "left" else "left"

            tracks = {
                "left": dict(base["tracks"]["left"]),
                "right": dict(base["tracks"]["right"]),
            }
            tracks[side] = {
                "blob": staged["blob"],
                "frames": int(staged["frames"]),
                "time_reference": int(staged["time_reference"]),
                "source": staged["source"],
                "bext_date": staged.get("bext_date", ""),
                "bext_time": staged.get("bext_time", ""),
                "reason": "punch",
            }
            new_version = int(self._meta["next_version"])
            manifest = {
                "version": new_version,
                "sample_rate": int(self._meta["sample_rate"]),
                "created_at": _utc_now(),
                "reason": "punch",
                "punch_token": token,
                "base_version": current_version,
                "tracks": tracks,
            }
            geo = geometry_from_manifest(manifest)
            manifest["time_reference"] = geo.t0
            manifest["frames"] = geo.frames

            # Manifest first (immutable), then flip the current pointer.
            atomic_json(self.manifest_path(new_version), manifest)
            self._meta.update({
                "current_version": new_version,
                "next_version": new_version + 1,
                "updated_at": manifest["created_at"],
            })
            atomic_json(os.path.join(self.dir, "meta.json"), self._meta)

            # Staging entry is only removed after the pointer is durable.
            self._unlink_quiet(path)
            _fsync_dir(self.staging_dir)
            return manifest

    def cancel_punch(self, token: str) -> None:
        if not TOKEN_RE.match(token):
            raise BwfError("PUNCH_NOT_FOUND", "补录会话不存在或已失效。")
        with self.meta_lock:
            path = self.punch_path(token)
            if not os.path.exists(path):
                raise BwfError("PUNCH_NOT_FOUND",
                               "补录会话不存在、已确认或已取消。")
            staged = read_json(path)
            self._unlink_quiet(path)
            # The staged blob may be shared with a confirmed version; only
            # remove it when nothing references it anymore.
            referenced = self._live_blob_refs_locked()
            orphan = os.path.join(self.blobs_dir, staged["blob"])
            if staged["blob"] not in referenced:
                self._unlink_quiet(orphan)
            _fsync_dir(self.staging_dir)

    def list_punches(self) -> List[Dict[str, Any]]:
        with self.meta_lock:
            out = []
            for name in sorted(os.listdir(self.staging_dir)):
                if not name.startswith("punch-") or not name.endswith(".json"):
                    continue
                try:
                    out.append(read_json(os.path.join(self.staging_dir, name)))
                except (OSError, ValueError):
                    continue
            return out

    # ----- compaction -----------------------------------------------------

    def _live_blob_refs_locked(self) -> Set[str]:
        """Blobs reachable from manifests plus staged punches."""
        refs: Set[str] = set()
        current = int(self._meta["current_version"])
        if current > 0:
            manifest = read_json(self.manifest_path(current))
            refs.update(self._referenced_blobs([manifest]))
        for version in self._pins:
            path = self.manifest_path(version)
            if os.path.exists(path):
                refs.update(self._referenced_blobs([read_json(path)]))
        for name in os.listdir(self.staging_dir):
            if name.startswith("punch-") and name.endswith(".json"):
                try:
                    refs.add(read_json(
                        os.path.join(self.staging_dir, name))["blob"])
                except (OSError, ValueError, KeyError):
                    continue
        return refs

    def compact(self) -> Dict[str, int]:
        """Reclaim unreachable blobs and historical manifests.

        Confirms racing with compaction block on ``meta_lock`` and then
        commit; their blobs were finalized before the deletion snapshot and
        can never appear in the deletion set, so confirmed punches survive.
        """
        with self.meta_lock:
            before = self.disk_bytes()
            current = int(self._meta["current_version"])
            keep_versions = set(self._pins)
            if current > 0:
                keep_versions.add(current)

            keep_blobs = self._live_blob_refs_locked()

            for name in os.listdir(self.blobs_dir):
                if name.startswith("."):
                    continue
                if name not in keep_blobs:
                    self._unlink_quiet(os.path.join(self.blobs_dir, name))
            _fsync_dir(self.blobs_dir)

            for name in os.listdir(self.versions_dir):
                match = VERSION_RE.match(name)
                if match and int(match.group(1)) not in keep_versions:
                    self._unlink_quiet(os.path.join(self.versions_dir, name))
            _fsync_dir(self.versions_dir)

            # Defensive: sweep any request/upload leftovers in staging.
            for name in os.listdir(self.staging_dir):
                if name.startswith(".tmp.") or name.startswith("part-"):
                    self._unlink_quiet(os.path.join(self.staging_dir, name))
            _fsync_dir(self.staging_dir)

            after = self.disk_bytes()
            return {"before_bytes": before, "after_bytes": after,
                    "freed_bytes": before - after,
                    "kept_versions": sorted(keep_versions)}

    # ----- download sessions ----------------------------------------------
    #
    # A render is materialized into a private temp file before the response
    # starts.  This makes the "accepted version" fully independent of client
    # read speed: a slow client keeps consuming its temp file while punches
    # and compactions proceed concurrently, and compaction may not reclaim
    # any version that still has a live download session.  Rendering itself
    # stays streaming (fixed-size blocks), so memory remains bounded.

    def _pin_add_locked(self, version: int) -> None:
        self._pins[version] = self._pins.get(version, 0) + 1

    def _pin_drop_locked(self, version: int) -> None:
        count = self._pins.get(version, 0)
        if count <= 1:
            self._pins.pop(version, None)
        else:
            self._pins[version] = count - 1

    def downloads_dir(self) -> str:
        path = os.path.join(self.dir, "downloads")
        os.makedirs(path, exist_ok=True)
        return path

    def begin_download(self, version: int) -> Tuple[str, str, int]:
        """Pin ``version`` and render it to a private download temp file.

        Returns ``(token, temp_path, render_bytes)``.  The caller owns the
        session and must call :meth:`finish_download` exactly once.
        """
        with self.meta_lock:
            # Re-check existence under the lock so the manifest cannot be
            # pruned between status lookup and pin registration.
            self.get_manifest(version)
            token = uuid.uuid4().hex
            path = os.path.join(self.downloads_dir(),
                                "dl-%s-v%d.wav" % (token, version))
            self._pin_add_locked(version)
        try:
            total = 0
            with open(path, "wb", buffering=1 << 20) as out:
                for chunk in self.iter_render(version):
                    out.write(chunk)
                    total += len(chunk)
                out.flush()
                os.fsync(out.fileno())
        except Exception:
            with self.meta_lock:
                self._pin_drop_locked(version)
            self._unlink_quiet(path)
            raise
        return token, path, total

    def finish_download(self, version: int, token: str, path: str) -> None:
        """Release the download session and remove its temp file."""
        self._unlink_quiet(path)
        with self.meta_lock:
            self._pin_drop_locked(version)

    def register_pin(self, version: int) -> None:
        with self.meta_lock:
            path = self.manifest_path(version)
            if not os.path.exists(path):
                raise BwfError("VERSION_EXPIRED",
                               "版本 %d 的成片已被空间整理回收，无法下载；"
                               "可下载当前版本。" % version)
            self._pin_add_locked(version)

    def unregister_pin(self, version: int) -> None:
        with self.meta_lock:
            self._pin_drop_locked(version)

    # ----- status ---------------------------------------------------------

    def current_manifest(self) -> Dict[str, Any]:
        with self.meta_lock:
            current = int(self._meta["current_version"])
            if current <= 0:
                raise BwfError("VOLUME_EMPTY", "工作卷尚未建立。")
            return read_json(self.manifest_path(current))

    def get_manifest(self, version: int) -> Dict[str, Any]:
        path = self.manifest_path(version)
        if not os.path.exists(path):
            raise BwfError("VERSION_NOT_FOUND",
                           "版本 %d 不存在。" % version)
        manifest = read_json(path)
        # Blobs may have been reclaimed by compaction; report a clear error.
        for side in ("left", "right"):
            blob = manifest["tracks"][side]["blob"]
            if not os.path.exists(self.blob_path(blob)):
                raise BwfError(
                    "VERSION_EXPIRED",
                    "版本 %d 的 %s 轨数据已被空间整理回收；当前版本仍可下载。"
                    % (version, side))
        return manifest

    def disk_bytes(self) -> int:
        total = 0
        for dirpath, _dirs, files in os.walk(self.dir):
            for name in files:
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except OSError:
                    continue
        return total

    def status(self) -> Dict[str, Any]:
        with self.meta_lock:
            current = int(self._meta["current_version"])
            manifest: Optional[Dict[str, Any]] = None
            geo: Optional[Geometry] = None
            if current > 0:
                manifest = read_json(self.manifest_path(current))
                geo = geometry_from_manifest(manifest)
            versions_on_disk = len([
                n for n in os.listdir(self.versions_dir)
                if VERSION_RE.match(n)])
            return {
                "id": self.id,
                "current_version": current,
                "next_version": int(self._meta["next_version"]),
                "versions_on_disk": versions_on_disk,
                "sample_rate": self._meta.get("sample_rate"),
                "time_reference": geo.t0 if geo else None,
                "frames": geo.frames if geo else 0,
                "render_bytes": geo.render_bytes if geo else 0,
                "riff_size": geo.riff_size if geo else 0,
                "disk_bytes": self.disk_bytes(),
                "pins": sorted(self._pins),
                "punches": self.list_punches(),
                "tracks": manifest["tracks"] if manifest else None,
                "created_at": self._meta.get("created_at"),
                "updated_at": self._meta.get("updated_at"),
            }

    # ----- streaming stereo render ---------------------------------------

    def render_header(self, manifest: Dict[str, Any]) -> bytes:
        geo = geometry_from_manifest(manifest)
        left = manifest["tracks"]["left"]
        right = manifest["tracks"]["right"]
        if geo.earlier_side == "right":
            earlier = right
        else:
            earlier = left
        bext = build_bext(
            geo.t0,
            date=bytes.fromhex(earlier.get("bext_date") or ""),
            time=bytes.fromhex(earlier.get("bext_time") or ""),
            description="GSB persistent work volume master (v%d)"
                        % int(manifest["version"]))
        header = bytearray()
        header += RIFF_MAGIC
        header += struct.pack("<I", geo.riff_size)
        header += WAVE_MAGIC
        header += BEXT_ID
        header += struct.pack("<I", len(bext))
        header += bext
        header += FMT_ID
        header += struct.pack("<I", 16)
        header += struct.pack(
            "<HHIIHH", 1, 2, geo.rate,
            geo.rate * OUTPUT_BYTES_PER_FRAME,
            OUTPUT_BYTES_PER_FRAME, 16)
        header += DATA_ID
        header += struct.pack("<I", geo.data_size)
        return bytes(header)

    def iter_render(self, version: int) -> Iterator[bytes]:
        """Yield a complete stereo BWF for ``version`` in fixed-size blocks.

        Memory usage is a handful of fixed buffers regardless of timeline
        length.  Blob files are raw little-endian mono 16-bit PCM.

        Download pinning is handled by :meth:`begin_download` /
        :meth:`finish_download` at the session layer, because a generator
        closes as soon as its final chunk is produced, before a slow socket
        drain completes.
        """
        with self.meta_lock:
            manifest = self.get_manifest(version)
            geo = geometry_from_manifest(manifest)
            tracks = manifest["tracks"]
            blob_fds: Dict[str, int] = {}
            for side in ("left", "right"):
                entry = tracks[side]
                path = self.blob_path(entry["blob"])
                expect = int(entry["frames"]) * PCM_SAMPLE_BYTES
                if os.path.getsize(path) != expect:
                    raise BwfError("VERSION_EXPIRED",
                                   "版本 %d 的 %s 轨数据不完整。"
                                   % (version, side))
                blob_fds[side] = os.open(path, os.O_RDONLY)

        try:
            yield self.render_header(manifest)
            offsets = {"left": geo.left_offset, "right": geo.right_offset}
            channels = {"left": 0, "right": 1}
            n = geo.frames
            for k0 in range(0, n, BLOCK_FRAMES):
                k1 = min(n, k0 + BLOCK_FRAMES)
                block_frames = k1 - k0
                block = array("h", [0]) * (block_frames * 2)
                for side in ("left", "right"):
                    entry = tracks[side]
                    track_frames = int(entry["frames"])
                    offset = offsets[side]
                    lo = max(k0, offset)
                    hi = min(k1, offset + track_frames)
                    if hi <= lo:
                        continue
                    src_frame = lo - offset
                    count = hi - lo
                    raw = os.pread(blob_fds[side],
                                   count * PCM_SAMPLE_BYTES,
                                   src_frame * PCM_SAMPLE_BYTES)
                    if len(raw) != count * PCM_SAMPLE_BYTES:
                        raise BwfError(
                            "PCM_READ_TRUNCATED",
                            "版本 %d 的 %s 轨读取截断。" % (version, side))
                    src = array("h")
                    src.frombytes(raw)
                    if sys.byteorder != "little":
                        src.byteswap()
                    base_slot = 2 * (lo - k0) + channels[side]
                    block[base_slot:base_slot + 2 * count:2] = src
                pcm = block.tobytes()
                if sys.byteorder != "little":
                    block.byteswap()
                    pcm = block.tobytes()
                yield pcm
        finally:
            for fd in blob_fds.values():
                os.close(fd)

    def render_to_file(self, version: int, out_path: str) -> Dict[str, Any]:
        """Render a version to a file with bounded memory (tests / tools)."""
        total = 0
        with open(out_path, "wb", buffering=1 << 20) as out:
            for chunk in self.iter_render(version):
                out.write(chunk)
                total += len(chunk)
        manifest = self.get_manifest(version)
        geo = geometry_from_manifest(manifest)
        if total != geo.render_bytes:
            raise BwfError("OUTPUT_SIZE_MISMATCH",
                           "成片写入大小异常：实际 %d，预期 %d。"
                           % (total, geo.render_bytes))
        return {"output_path": out_path, "output_bytes": total,
                "frames": geo.frames, "time_reference": geo.t0,
                "sample_rate": geo.rate, "riff_size": geo.riff_size,
                "version": version}


# ---------------------------------------------------------------------------
# Manager (one per data root, shared by all HTTP listener threads)
# ---------------------------------------------------------------------------

class VolumeManager:
    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)
        self.incoming_dir = os.path.join(self.root, ".incoming")
        self._volumes: Dict[str, Volume] = {}
        self._lock = threading.Lock()

    def initialize_storage(self) -> None:
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.incoming_dir, exist_ok=True)
        for name in os.listdir(self.root):
            if name == ".incoming":
                continue
            path = os.path.join(self.root, name)
            if os.path.isdir(path) and ID_RE.match(name):
                self._open_volume(name)

    def _open_volume(self, volume_id: str) -> Volume:
        volume = Volume(self.root, volume_id)
        volume.recover()
        self._volumes[volume_id] = volume
        return volume

    def get(self, volume_id: str) -> Volume:
        if not ID_RE.match(volume_id or ""):
            raise BwfError("VOLUME_NOT_FOUND",
                           "工作卷 %r 不存在。" % volume_id)
        with self._lock:
            # All handler threads must share the same Volume instance so the
            # in-memory pin set / meta lock are global for the volume.
            volume = self._volumes.get(volume_id)
            if volume is not None:
                return volume
            path = os.path.join(self.root, volume_id)
            if not os.path.isdir(path):
                raise BwfError("VOLUME_NOT_FOUND",
                               "工作卷 %s 不存在。" % volume_id)
            return self._open_volume(volume_id)

    def list_volumes(self) -> List[Dict[str, Any]]:
        with self._lock:
            ids = sorted(self._volumes)
        return [self._volumes[i].status() for i in ids]

    def new_incoming_dir(self) -> str:
        path = os.path.join(self.incoming_dir, "req-" + uuid.uuid4().hex)
        os.makedirs(path, exist_ok=True)
        return path

    def cleanup_incoming(self, path: str) -> None:
        import shutil
        shutil.rmtree(path, ignore_errors=True)

    def create_volume(self, left_path: str, left_name: str,
                      right_path: str, right_name: str) -> Tuple[Volume,
                                                                  Dict[str, Any]]:
        """Validate the pair and create a volume as version 1.

        All validation runs before the volume directory exists, so rejected
        uploads leave no storage behind.
        """
        left = inspect_file(left_path, left_name)
        right = inspect_file(right_path, right_name)
        # Reuses the proven single-shot validation path (rate / mono / 16-bit
        # / RIFF limit) so v1 obeys exactly the same contract as /api/merge.
        plan_merge(left, right)

        volume_id = uuid.uuid4().hex
        with self._lock:
            volume = Volume(self.root, volume_id)
            if os.path.exists(volume.dir):  # astronomically unlikely
                raise BwfError("VOLUME_EXISTS", "工作卷标识冲突，请重试。")
            volume.ensure_dirs()
            try:
                manifest = volume.initialize(left, right)
            except Exception:
                import shutil
                shutil.rmtree(volume.dir, ignore_errors=True)
                raise
            self._volumes[volume_id] = volume
        return volume, manifest
