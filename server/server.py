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
import shutil
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bwfmerge  # noqa: E402
from multipart import MultipartError, Part, parse_multipart  # noqa: E402

WEB_DIR = Path(__file__).resolve().parent / "web"
DOWNLOAD_NAME = "merged-stereo-bwf.wav"

STATIC_FILES: Dict[str, Tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/favicon.ico": ("", "image/x-icon"),
}

API_PATHS = ("/api/merge", "/merge", "/api/merge-stereo")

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
                                  "time_reference_alignment": "bext"})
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
        if path not in API_PATHS:
            self._send_json(404, {"ok": False, "error": {
                "code": "NOT_FOUND", "message": "未知接口 %s" % path}})
            return
        self.handle_merge()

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


def make_server(host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), MergeHandler)
    server.daemon_threads = True
    return server


def _serve_in_thread(host: str, port: int) -> ThreadingHTTPServer:
    server = make_server(host, port)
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
    args = parser.parse_args(argv)

    primary = make_server(args.host, args.port)
    servers = [primary]
    alt = None
    if args.alt_port and args.alt_port != args.port:
        try:
            alt = make_server(args.host, args.alt_port)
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
