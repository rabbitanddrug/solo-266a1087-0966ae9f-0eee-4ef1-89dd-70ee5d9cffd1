#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end HTTP tests: start the real stdlib server on an ephemeral port,
POST multipart merges (standard field names, generic names, aliases),
exercise the error JSON contract (file + offset), reuse after failure, and
unit-check the streaming multipart parser."""

import http.client
import json
import os
import sys
import tempfile
import threading
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "server")
sys.path.insert(0, SERVER)
sys.path.insert(0, HERE)

import server as srv  # noqa: E402
from multipart import parse_multipart  # noqa: E402
from bwf_fixtures import write_bwf, patch_bytes, read_output_stereo  # noqa: E402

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


def build_multipart(files, fields=None):
    """files: list of (field, filename, bytes). Returns (body, content_type)."""
    boundary = "----gsbtest" + uuid.uuid4().hex
    body = bytearray()
    for key, value in (fields or []):
        body += ("--%s\r\n" % boundary).encode()
        body += ('Content-Disposition: form-data; name="%s"\r\n\r\n' % key).encode()
        body += value.encode("utf-8") if isinstance(value, str) else value
        body += b"\r\n"
    for field, filename, data in files:
        body += ("--%s\r\n" % boundary).encode()
        body += ('Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
                 % (field, filename)).encode("utf-8")
        body += b"Content-Type: audio/wav\r\n\r\n"
        body += data
        body += b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    return bytes(body), "multipart/form-data; boundary=%s" % boundary


def request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, hdrs, data


def make_fixture_bytes(tmp, name, samples, tr, rate=48000, **kw):
    path = os.path.join(tmp, name)
    write_bwf(path, samples, time_reference=tr, rate=rate, **kw)
    with open(path, "rb") as fh:
        return fh.read()


def test_multipart_parser(tmp):
    print("test_multipart_parser")
    fdir = tempfile.mkdtemp(prefix="mp-", dir=tmp)
    lbytes = make_fixture_bytes(tmp, "mp-l.wav", [1, 2], 0)
    rbytes = make_fixture_bytes(tmp, "mp-r.wav", [3], 9)
    body, ct = build_multipart(
        [("left", "主麦 L.wav", lbytes), ("right", "环境麦 R.wav", rbytes)],
        fields=[("note", "hello")])
    import io
    parts = parse_multipart(io.BytesIO(body), ct, fdir,
                            content_length=len(body))
    names = {p.name: p for p in parts}
    check(set(names) == {"note", "left", "right"}, "parser sees all parts",
          str(list(names)))
    check(names["note"].value == b"hello", "text field value")
    check(names["left"].filename == "主麦 L.wav", "UTF-8 filename preserved",
          names["left"].filename)
    check(os.path.getsize(names["left"].file_path) == len(lbytes),
          "file part streamed to disk with exact size")
    with open(names["left"].file_path, "rb") as fh:
        check(fh.read() == lbytes, "file part bytes exact")


def main():
    tmp = tempfile.mkdtemp(prefix="bwf-test-http-")
    httpd = srv.make_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    print("test server on port", port)

    try:
        # health + index
        status, hdrs, body = request(port, "GET", "/healthz")
        check(status == 200 and json.loads(body)["ok"] is True, "GET /healthz 200")
        status, hdrs, body = request(port, "GET", "/")
        check(status == 200 and b"\xe5\x8f\x8c\xe9\xba\xa6" in body,
              "GET / serves Chinese UI", "status=%d" % status)
        status, _, body = request(port, "GET", "/app.js")
        check(status == 200 and b"api/merge" in body, "GET /app.js")
        status, _, _ = request(port, "GET", "/nope")
        check(status == 404, "unknown path 404")

        lbytes = make_fixture_bytes(tmp, "main.wav", [100 + i for i in range(100)],
                                    tr=100000)
        rbytes = make_fixture_bytes(tmp, "ambient.wav", [200 + i for i in range(40)],
                                    tr=100500)

        # standard field names -> success
        body, ct = build_multipart([("left", "main.wav", lbytes),
                                    ("right", "ambient.wav", rbytes)])
        status, hdrs, resp = request(
            port, "POST", "/api/merge", body,
            {"Content-Type": ct, "Content-Length": str(len(body))})
        check(status == 200, "standard multipart -> 200",
              resp[:300].decode("utf-8", "replace"))
        check(hdrs.get("content-type", "").startswith("audio/wav"),
              "Content-Type audio/wav", hdrs.get("content-type"))
        check(hdrs.get("content-disposition", "").find("merged-stereo-bwf.wav") >= 0,
              "Content-Disposition download name")
        check(hdrs.get("x-time-reference") == "100000", "X-Time-Reference header",
              hdrs.get("x-time-reference"))
        out_path = os.path.join(tmp, "http-out.wav")
        with open(out_path, "wb") as fh:
            fh.write(resp)
        info = read_output_stereo(out_path)
        # L: TR 100000 + 100 frames -> end 100100; R: TR 100500 + 40 ->
        # end 100540 (later); t0=100000; N=540; R starts at frame 500.
        check(info["frames"] == 540, "HTTP output frames=540", str(info["frames"]))
        check(info["left"] == [100 + i for i in range(100)] + [0] * 440,
              "HTTP L samples exact at frames 0..99 then zeros")
        check(info["right"] == [0] * 500 + [200 + i for i in range(40)],
              "HTTP R aligned at offset 500 with exact samples")

        # generic field names in order -> first is left
        body, ct = build_multipart([("file1", "a.wav", rbytes),
                                    ("file2", "b.wav", lbytes)])
        status, _, resp = request(port, "POST", "/api/merge", body,
                                  {"Content-Type": ct,
                                   "Content-Length": str(len(body))})
        check(status == 200, "generic field names -> 200 (order mapping)",
              resp[:200].decode("utf-8", "replace"))
        p2 = os.path.join(tmp, "http-out2.wav")
        with open(p2, "wb") as fh:
            fh.write(resp)
        info2 = read_output_stereo(p2)
        # file1=r (TR 100500, 40 frames) assigned LEFT; file2=l (TR 100000,
        # 100 frames) assigned RIGHT. t0=100000; left offset=500, right=0;
        # N = max(100500+40=100540, 100000+100=100100)-100000 = 540.
        check(info2["frames"] == 540, "order-mapped frames=540", str(info2["frames"]))
        check(info2["right"][0:100] == [100 + i for i in range(100)],
              "order mapping: second part -> right at frame 0")
        check(info2["left"][500:540] == [200 + i for i in range(40)],
              "order mapping: first part -> left at offset 500")

        # semantic aliases main/ambient
        body, ct = build_multipart([("main", "主麦.wav", lbytes),
                                    ("ambient", "环境麦.wav", rbytes)])
        status, _, resp = request(port, "POST", "/api/merge", body,
                                  {"Content-Type": ct,
                                   "Content-Length": str(len(body))})
        check(status == 200, "main/ambient aliases -> 200",
              resp[:200].decode("utf-8", "replace"))

        # bad file -> 400 JSON with file + offset; no audio body
        bad = make_fixture_bytes(tmp, "broken-main.wav", [1, 2, 3], 0)
        bad = b"XXXX" + bad[4:]
        good_r = rbytes
        body, ct = build_multipart([("left", "broken-main.wav", bad),
                                    ("right", "ambient.wav", good_r)])
        status, hdrs, resp = request(port, "POST", "/api/merge", body,
                                    {"Content-Type": ct,
                                     "Content-Length": str(len(body))})
        check(status == 400, "bad signature -> HTTP 400", str(status))
        check(hdrs.get("content-type", "").startswith("application/json"),
              "error response JSON")
        err = json.loads(resp)["error"]
        check(err["code"] == "BAD_RIFF_SIGNATURE", "error code", err.get("code"))
        check(err.get("file") == "broken-main.wav", "error carries file name",
              str(err.get("file")))
        check(err.get("offset") == 0 and err.get("offset_hex") == "0x0",
              "error carries offset 0", str(err))
        check("broken-main.wav" in err["message"] and "0" in err["message"],
              "human message includes file and offset", err.get("message", ""))

        # reuse after failure: good request still works on same server
        body, ct = build_multipart([("left", "main.wav", lbytes),
                                    ("right", "ambient.wav", rbytes)])
        status, _, resp = request(port, "POST", "/api/merge", body,
                                  {"Content-Type": ct,
                                   "Content-Length": str(len(body))})
        check(status == 200, "reuse after error -> 200",
              resp[:200].decode("utf-8", "replace"))

        # missing boundary / wrong method path
        status, _, _ = request(port, "POST", "/api/merge", b"x",
                              {"Content-Type": "text/plain"})
        check(status == 400, "non-multipart -> 400")

        # only one file
        body, ct = build_multipart([("left", "only.wav", lbytes)])
        status, _, resp = request(port, "POST", "/api/merge", body,
                                  {"Content-Type": ct,
                                   "Content-Length": str(len(body))})
        check(status == 400 and json.loads(resp)["error"]["code"] == "NEED_TWO_TRACKS",
              "single file -> NEED_TWO_TRACKS")

        test_multipart_parser(tmp)
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)

    print("\n==== http tests: %d passed, %d failed ====" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
