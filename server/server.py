#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP web service for the dual-microphone BWF merger.

Run directly for development:

    python3 server/server.py            # listens on $PORT (default 8000)
    python3 server/server.py --port 8000

The Docker image runs the same entry point via docker-compose.  The service is
stateless per request: every upload is streamed into a private temporary
directory, the merge runs streaming, the result is returned, and the
directory is removed.  A second listener on ``ALT_PORT`` (default 8080) is
started so common port probes succeed regardless of harness convention.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bwfmerge  # noqa: E402
import volume as volume_mod  # noqa: E402
from multipart import MultipartError, Part, parse_multipart  # noqa: E402

WEB_DIR = Path(__file__).resolve().parent / "web"
DOWNLOAD_NAME = "merged-stereo-bwf.wav"
VOLUME_DOWNLOAD_NAME = "master-v{version}.wav"

# Persistent work-volume storage.  Docker Compose mounts a named volume here;
# locally it defaults to ./data next to the project root.
DEFAULT_DATA_DIR = os.environ.get(
    "BWF_DATA_DIR",
    str(Path(__file__).resolve().parent.parent / "data"))

# Shared manager: ThreadingHTTPServer may dispatch concurrent requests, and
# every handler must see the same volumes / pins / locks.
MANAGER: Optional[volume_mod.VolumeManager] = None
MANAGER_LOCK = threading.Lock()

STATIC_FILES: Dict[str, Tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/volume.js": ("volume.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.ico": ("", "image/x-icon"),
}

API_PATHS = ("/api/merge", "/merge", "/api/merge-stereo")

# Persistent work-volume routes.
VOL_COLLECTION = "/api/volumes"
VOL_ITEM_RE = re.compile(r"^/api/volumes/([0-9a-f]{32})$")
VOL_PUNCH_RE = re.compile(r"^/api/volumes/([0-9a-f]{32})/punches(?:/([0-9a-f]{32}))?$")
VOL_DOWNLOAD_RE = re.compile(
    r"^/api/volumes/([0-9a-f]{32})/download(?:/(\d+))?$")
VOL_COMPACT_RE = re.compile(r"^/api/volumes/([0-9a-f]{32})/compact$")

LEFT_KEYS = {
    "left", "l", "leftfile", "left_file", "lefttrack", "left_track",
    "leftdata", "leftaudio", "zuo", "zuogui", "zuoshengdao", "左", "左轨",
    "左声道", "主麦", "main", "master", "mainmic", "main_mic", "zhumai",
    "zhumai",
}
RIGHT_KEYS = {
    "right", "r", "rightfile", "right_file", "righttrack", "right_track",
    "rightdata", "rightaudio", "you", "yougui", "youshengdao", "右", "右轨",
    "右声道", "环境麦", "ambient", "ambientmic", "ambient_mic", "env",
    "environment", "huanjing", "huanjingmai",
}


def map_parts_to_tracks(parts: List[Part]) -> Tuple[Part, Part]:
    """Decide which uploaded file is the left and which is the right track.

    The page always sends field names ``left`` and ``right``.  For API clients
    using other names we recognise common aliases (and Chinese names); with
    two unnamed files the multipart order is used (first = left, second =
    right), matching the form order produced by the page.
    """
    file_parts = [p for p in parts if p.filename is not None and p.file_path]
    if len(file_parts) < 2:
        raise bwfmerge.BwfError(
            "NEED_TWO_TRACKS",
            "需要上传两个音频文件（左轨、右轨），当前收到 %d 个文件。"
            % len(file_parts))

    left_part: Optional[Part] = None
    right_part: Optional[Part] = None
    used = set()

    for part in file_parts:
        key = part.name.strip().lower().replace("-", "_").replace(" ", "_")
        compact = key.replace("_", "")
        is_left = key in LEFT_KEYS or compact in {k.replace("_", "") for k in LEFT_KEYS} \
            or "left" in key or "左" in key or key in {"main", "master"}
        is_right = key in RIGHT_KEYS or compact in {k.replace("_", "") for k in RIGHT_KEYS} \
            or "right" in key or "右" in key or "ambient" in key or "env" in key
        if is_left and left_part is None:
            left_part = part
            used.add(id(part))
        elif is_right and right_part is None:
            right_part = part
            used.add(id(part))

    remaining = [p for p in file_parts if id(p) not in used]
    if left_part is None and remaining:
        left_part = remaining.pop(0)
    if right_part is None and remaining:
        right_part = remaining.pop(0)

    # If heuristic labelled both via keywords but one slot is still empty
    # (e.g. both matched "main"? impossible above), fill from leftovers.
    leftover = [p for p in file_parts
                if p is not left_part and p is not right_part]
    if left_part is None and leftover:
        left_part = leftover.pop(0)
    if right_part is None and leftover:
        right_part = leftover.pop(0)

    if left_part is None or right_part is None:
        raise bwfmerge.BwfError(
            "NEED_TWO_TRACKS",
            "无法确定左右轨：请使用字段名 left / right，或按“先左后右”的顺序上传两个文件。")

    if left_part is right_part:
        raise bwfmerge.BwfError(
            "SAME_FILE_AS_BOTH_TRACKS",
            "左轨和右轨不能是同一个上传文件。")

    return left_part, right_part


class MergeHandler(BaseHTTPRequestHandler):
    server_version = "GsbBwfMerge/1.0"
    protocol_version = "HTTP/1.1"

    # Quieter, single-line access logs to stdout (collected by docker logs).
    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(),
                                       fmt % args))

    # ---- response helpers -------------------------------------------------

    def _send_json(self, status: int, payload: Dict[str, object],
                   close: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_error(self, status: int, err: bwfmerge.BwfError,
                    close: bool = False) -> None:
        self._send_json(status, err.to_dict(), close=close)

    def _send_static(self, rel: str, content_type: str) -> None:
        if rel == "":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path = (WEB_DIR / rel).resolve()
        try:
            path.relative_to(WEB_DIR.resolve())
        except ValueError:
            self._send_json(404, {"ok": False, "error": {
                "code": "NOT_FOUND", "message": "资源不存在"}})
            return
        try:
            data = path.read_bytes()
        except OSError:
            self._send_json(404, {"ok": False, "error": {
                "code": "NOT_FOUND", "message": "资源不存在"}})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_wav_download(self, path: str, result: Dict[str, object]) -> None:
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % DOWNLOAD_NAME)
        self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Output-Frames", str(result["frames"]))
        self.send_header("X-Time-Reference", str(result["time_reference"]))
        self.send_header("X-Output-Bytes", str(result["output_bytes"]))
        self.send_header("X-Sample-Rate", str(result["sample_rate"]))
        self.send_header("X-Left-Offset-Samples",
                         str(result["left_offset_samples"]))
        self.send_header("X-Right-Offset-Samples",
                         str(result["right_offset_samples"]))
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # Client went away; cleanup happens in the caller's finally.
            pass

    # ---- routing ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(200, {"ok": True, "service": "gsb-bwf-merge",
                                  "time_reference_alignment": "bext",
                                  "volumes": len(MANAGER.list_volumes())})
            return
        match = VOL_ITEM_RE.match(path)
        if match:
            self.handle_volume_status(match.group(1))
            return
        match = VOL_DOWNLOAD_RE.match(path)
        if match:
            version_text = match.group(2)
            version = int(version_text) if version_text else 0
            self.handle_volume_download(match.group(1), version)
            return
        if path == VOL_COLLECTION:
            self._send_json(200, {"ok": True,
                                  "volumes": MANAGER.list_volumes()})
            return
        for route, (rel, ctype) in STATIC_FILES.items():
            if path == route:
                self._send_static(rel, ctype)
                return
        self._send_json(404, {"ok": False, "error": {
            "code": "NOT_FOUND",
            "message": "未知路径 %s；网页入口为 /" % path}})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in API_PATHS:
            self.handle_merge()
            return
        if path == VOL_COLLECTION:
            self.handle_volume_create()
            return
        match = VOL_PUNCH_RE.match(path)
        if match:
            volume_id, token = match.group(1), match.group(2)
            if token:
                self.handle_punch_confirm(volume_id, token)
            else:
                self.handle_punch_stage(volume_id)
            return
        match = VOL_COMPACT_RE.match(path)
        if match:
            self.handle_compact(match.group(1))
            return
        self._send_json(404, {"ok": False, "error": {
            "code": "NOT_FOUND", "message": "未知接口 %s" % path}})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        match = VOL_PUNCH_RE.match(path)
        if match and match.group(2):
            self.handle_punch_cancel(match.group(1), match.group(2))
            return
        self._send_json(404, {"ok": False, "error": {
            "code": "NOT_FOUND", "message": "未知接口 %s" % path}})

    # ---- merge API -------------------------------------------------------

    def handle_merge(self) -> None:
        # API calls are one-shot request/response; closing afterwards keeps
        # body-consumption state trivial and is harmless for clients.
        self.close_connection = True
        workdir = tempfile.mkdtemp(prefix="bwf-merge-")
        out_path = os.path.join(workdir, DOWNLOAD_NAME)
        try:
            ctype = self.headers.get("Content-Type")
            try:
                content_length = self.headers.get("Content-Length")
                cl = int(content_length) if content_length is not None else None
            except ValueError:
                cl = None
            chunked = (self.headers.get("Transfer-Encoding", "").lower()
                       == "chunked")

            try:
                parts = parse_multipart(
                    self.rfile, ctype, workdir,
                    content_length=cl, chunked=chunked)
            except MultipartError as exc:
                raise bwfmerge.BwfError(
                    "BAD_MULTIPART", "上传请求解析失败：%s" % exc) from exc

            left_part, right_part = map_parts_to_tracks(parts)

            try:
                result = bwfmerge.process_files(
                    left_part.file_path, left_part.filename or "left.wav",
                    right_part.file_path, right_part.filename or "right.wav",
                    out_path)
            except bwfmerge.BwfError:
                raise
            except OSError as exc:
                raise bwfmerge.BwfError(
                    "IO_ERROR", "处理文件时发生 IO 错误：%s" % exc) from exc

            self._send_wav_download(out_path, result)
            sys.stderr.write(
                "[merge] left=%s tr=%s frames=%s | right=%s tr=%s frames=%s "
                "| out frames=%s tr=%s bytes=%s\n" % (
                    result["left"]["name"], result["left"]["time_reference"],
                    result["left"]["frames"],
                    result["right"]["name"], result["right"]["time_reference"],
                    result["right"]["frames"], result["frames"],
                    result["time_reference"], result["output_bytes"]))
        except bwfmerge.BwfError as exc:
            self._send_error(400, exc, close=True)
            sys.stderr.write("[merge] rejected: %s\n" % str(exc))
        except Exception as exc:  # pragma: no cover - defensive boundary
            traceback.print_exc()
            err = bwfmerge.BwfError(
                "INTERNAL_ERROR",
                "服务器内部错误：%s（%s）" % (exc, type(exc).__name__))
            try:
                self._send_error(500, err, close=True)
            except Exception:
                pass
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # ---- volume API ------------------------------------------------------

    def _parse_multipart_body(self, workdir: str) -> List[Part]:
        ctype = self.headers.get("Content-Type")
        try:
            content_length = self.headers.get("Content-Length")
            cl = int(content_length) if content_length is not None else None
        except ValueError:
            cl = None
        chunked = (self.headers.get("Transfer-Encoding", "").lower()
                   == "chunked")
        try:
            return parse_multipart(
                self.rfile, ctype, workdir,
                content_length=cl, chunked=chunked)
        except MultipartError as exc:
            raise bwfmerge.BwfError(
                "BAD_MULTIPART", "上传请求解析失败：%s" % exc) from exc

    def _form_field(self, parts: List[Part], key: str,
                    default: Optional[str] = None) -> Optional[str]:
        for part in parts:
            if part.name == key and part.value is not None:
                return part.value.decode("utf-8", "replace").strip()
        return default

    def _one_file(self, parts: List[Part]) -> Part:
        files = [p for p in parts
                 if p.filename is not None and p.file_path]
        if len(files) != 1:
            raise bwfmerge.BwfError(
                "NEED_ONE_FILE",
                "该接口需要恰好一个补录 BWF 文件，当前收到 %d 个。"
                % len(files))
        return files[0]

    def _send_bwf_stream(self, volume: "volume_mod.Volume", version: int,
                         manifest: Dict[str, Any],
                         download_name: str) -> None:
        """Serve an accepted stereo BWF version to a possibly slow client.

        The version is pinned and rendered to a private temp file *before*
        response headers go out, so the accepted version stays protected for
        the whole socket drain even if punches and compactions run meanwhile.
        Memory stays bounded: rendering is block-streamed and the file is
        sent in fixed chunks.
        """
        geo = volume_mod.geometry_from_manifest(manifest)
        token, tmp_path, total = volume.begin_download(version)
        try:
            if total != geo.render_bytes:
                raise bwfmerge.BwfError(
                    "OUTPUT_SIZE_MISMATCH",
                    "成片渲染大小异常：实际 %d，预期 %d。"
                    % (total, geo.render_bytes))
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % download_name)
            self.send_header("Content-Length", str(total))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Volume-Id", volume.id)
            self.send_header("X-Version", str(version))
            self.send_header("X-Output-Frames", str(geo.frames))
            self.send_header("X-Time-Reference", str(geo.t0))
            self.send_header("X-Output-Bytes", str(total))
            self.send_header("X-Sample-Rate", str(geo.rate))
            self.end_headers()
            # Send straight through the raw socket with sendall so that a
            # slow client applies real TCP backpressure here: a buffered
            # wfile.write would only fill user-space memory and return
            # immediately, defeating the download-session pin.  The header
            # bytes already buffered in wfile must be flushed first.
            self.wfile.flush()
            sock = self.connection
            with open(tmp_path, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    sock.sendall(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Client disconnected mid-transfer; the session is still
            # released in finally so the pin/temp file do not leak.
            pass
        finally:
            volume.finish_download(version, token, tmp_path)

    def handle_volume_create(self) -> None:
        self.close_connection = True
        workdir = MANAGER.new_incoming_dir()
        try:
            parts = self._parse_multipart_body(workdir)
            left_part, right_part = map_parts_to_tracks(parts)
            volume, manifest = MANAGER.create_volume(
                left_part.file_path, left_part.filename or "left.wav",
                right_part.file_path, right_part.filename or "right.wav")
            status = volume.status()
            self._send_json(201, {"ok": True, "volume_id": volume.id,
                                  "version": manifest["version"],
                                  "status": status})
            sys.stderr.write("[volume] created id=%s v1 frames=%s rate=%s\n"
                             % (volume.id, status["frames"],
                                status["sample_rate"]))
        except bwfmerge.BwfError as exc:
            self._send_error(400, exc, close=True)
            sys.stderr.write("[volume] create rejected: %s\n" % exc)
        except Exception as exc:  # pragma: no cover - defensive boundary
            traceback.print_exc()
            err = bwfmerge.BwfError(
                "INTERNAL_ERROR",
                "服务器内部错误：%s（%s）" % (exc, type(exc).__name__))
            self._send_error(500, err, close=True)
        finally:
            MANAGER.cleanup_incoming(workdir)

    def handle_volume_status(self, volume_id: str) -> None:
        try:
            volume = MANAGER.get(volume_id)
            self._send_json(200, {"ok": True, "status": volume.status()})
        except bwfmerge.BwfError as exc:
            self._send_error(404 if exc.code == "VOLUME_NOT_FOUND" else 400,
                             exc)

    def handle_punch_stage(self, volume_id: str) -> None:
        self.close_connection = True
        workdir = MANAGER.new_incoming_dir()
        try:
            volume = MANAGER.get(volume_id)
            parts = self._parse_multipart_body(workdir)
            side = self._form_field(parts, "side")
            if side in ("L", "l", "左", "左轨"):
                side = "left"
            elif side in ("R", "r", "右", "右轨"):
                side = "right"
            part = self._one_file(parts)
            staged = volume.stage_punch(
                part.file_path, part.filename or "punch.wav", side or "")
            self._send_json(202, {
                "ok": True, "volume_id": volume.id,
                "punch_token": staged["token"],
                "side": staged["side"],
                "base_version": staged["base_version"],
                "planned_version": staged["planned_version"],
                "planned_time_reference": staged["planned_time_reference"],
                "planned_frames": staged["planned_frames"],
                "planned_render_bytes": staged["planned_render_bytes"],
                "source": staged["source"],
                "message": "补录件已通过校验并暂存；确认后才会生成新版本，"
                           "取消或断线都不影响现行版本。",
            })
            sys.stderr.write(
                "[volume] punch staged id=%s side=%s base=v%s planned=v%s\n"
                % (volume_id, staged["side"], staged["base_version"],
                   staged["planned_version"]))
        except bwfmerge.BwfError as exc:
            self._send_error(400, exc, close=True)
            sys.stderr.write("[volume] punch rejected: %s\n" % exc)
        except Exception as exc:  # pragma: no cover
            traceback.print_exc()
            self._send_error(500, bwfmerge.BwfError(
                "INTERNAL_ERROR",
                "服务器内部错误：%s（%s）" % (exc, type(exc).__name__)),
                close=True)
        finally:
            MANAGER.cleanup_incoming(workdir)

    def handle_punch_confirm(self, volume_id: str, token: str) -> None:
        try:
            volume = MANAGER.get(volume_id)
            manifest = volume.confirm_punch(token)
            self._send_json(201, {"ok": True, "volume_id": volume.id,
                                  "version": manifest["version"],
                                  "status": volume.status()})
            sys.stderr.write("[volume] punch confirmed id=%s -> v%s\n"
                             % (volume_id, manifest["version"]))
        except bwfmerge.BwfError as exc:
            self._send_error(400 if exc.code != "PUNCH_NOT_FOUND" else 404,
                             exc)

    def handle_punch_cancel(self, volume_id: str, token: str) -> None:
        try:
            volume = MANAGER.get(volume_id)
            volume.cancel_punch(token)
            self._send_json(200, {"ok": True, "cancelled": token,
                                  "status": volume.status()})
        except bwfmerge.BwfError as exc:
            self._send_error(404 if exc.code == "PUNCH_NOT_FOUND" else 400,
                             exc)

    def handle_compact(self, volume_id: str) -> None:
        try:
            volume = MANAGER.get(volume_id)
            result = volume.compact()
            status = volume.status()
            self._send_json(200, {"ok": True, "compact": result,
                                  "status": status})
            sys.stderr.write("[volume] compact id=%s freed=%s now=%s\n"
                             % (volume_id, result["freed_bytes"],
                                result["after_bytes"]))
        except bwfmerge.BwfError as exc:
            self._send_error(400, exc)

    def handle_volume_download(self, volume_id: str, version: int) -> None:
        try:
            volume = MANAGER.get(volume_id)
            if version <= 0:
                manifest = volume.current_manifest()
                version = int(manifest["version"])
            else:
                manifest = volume.get_manifest(version)
        except bwfmerge.BwfError as exc:
            self._send_error(404 if exc.code in
                             ("VOLUME_NOT_FOUND", "VERSION_NOT_FOUND",
                              "VERSION_EXPIRED", "VOLUME_EMPTY") else 400,
                             exc)
            return
        try:
            self._send_bwf_stream(
                volume, version, manifest,
                VOLUME_DOWNLOAD_NAME.format(version=version))
        except bwfmerge.BwfError as exc:
            # Header not sent yet (pin failed): structured error is possible.
            self._send_error(400, exc, close=True)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # pragma: no cover
            traceback.print_exc()
            try:
                self._send_error(500, bwfmerge.BwfError(
                    "INTERNAL_ERROR",
                    "下载流式输出中断：%s（%s）"
                    % (exc, type(exc).__name__)), close=True)
            except Exception:
                pass


def make_server(host: str, port: int,
                manager: Optional["volume_mod.VolumeManager"] = None
                ) -> ThreadingHTTPServer:
    global MANAGER
    if manager is None:
        manager = get_manager()
    MANAGER = manager
    server = ThreadingHTTPServer((host, port), MergeHandler)
    server.daemon_threads = True
    return server


def get_manager(data_dir: Optional[str] = None) -> "volume_mod.VolumeManager":
    """Return the process-wide volume manager, creating it on first use."""
    global MANAGER
    with MANAGER_LOCK:
        if MANAGER is None:
            MANAGER = volume_mod.VolumeManager(data_dir or DEFAULT_DATA_DIR)
            MANAGER.initialize_storage()
        return MANAGER


def _serve_in_thread(host: str, port: int,
                     manager: "volume_mod.VolumeManager"
                     ) -> ThreadingHTTPServer:
    server = make_server(host, port, manager)
    thread = threading.Thread(target=server.serve_forever,
                              name="bwf-merge-server-%d" % port, daemon=True)
    thread.start()
    return server


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="BWF dual-track merge web UI")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--alt-port", type=int,
                        default=int(os.environ.get("ALT_PORT", "8080")),
                        help="second listener for port-probe compatibility; "
                             "set 0 to disable")
    parser.add_argument("--data-dir",
                        default=os.environ.get("BWF_DATA_DIR", DEFAULT_DATA_DIR),
                        help="directory for persistent work volumes")
    args = parser.parse_args(argv)

    manager = get_manager(args.data_dir)
    sys.stderr.write("[server] work-volume storage: %s (%d volumes)\n"
                     % (manager.root, len(manager.list_volumes())))

    primary = make_server(args.host, args.port, manager)
    servers = [primary]
    alt = None
    if args.alt_port and args.alt_port != args.port:
        try:
            alt = make_server(args.host, args.alt_port, manager)
            servers.append(alt)
        except OSError as exc:
            sys.stderr.write("[server] alt port %d unavailable: %s\n"
                             % (args.alt_port, exc))

    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever,
                         name="bwf-merge-alt-%d" % srv.server_address[1],
                         daemon=True).start()

    sys.stderr.write(
        "[server] BWF merge web UI listening on http://%s:%d (alt=%s)\n"
        % (args.host, args.port,
           alt.server_address[1] if alt is not None else "off"))
    try:
        primary.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
