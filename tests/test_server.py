"""HTTP-level tests for the correction service.

Uses the real ``ThreadingHTTPServer`` bound to an ephemeral port so the
multipart/raw-body handling and error mapping are exercised end to end.
"""

from __future__ import annotations

import http.client
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.server import make_server  # noqa: E402
from tests.test_correction import build_basic_fit  # noqa: E402


@pytest.fixture(scope="module")
def server():
    httpd = make_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def _request(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1],
                                      timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp.status, dict(resp.getheaders()), payload


def test_health_endpoint(server):
    status, _headers, body = _request(server, "GET", "/health")
    assert status == 200
    assert body == b"ok\n"


def test_correct_raw_octet_stream(server):
    data = build_basic_fit()
    status, headers, body = _request(
        server, "POST", "/correct", data,
        {"Content-Type": "application/octet-stream",
         "Content-Length": str(len(data))})
    assert status == 200
    assert headers["Content-Type"] == "application/vnd.ant.fit"
    assert len(body) == len(data)
    assert headers["X-FIT-Corrected"] == "1"


def test_correct_multipart_upload(server):
    data = build_basic_fit()
    boundary = "----solo-boundary-42"
    part = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="a.fit"\r\n'
        "Content-Type: application/vnd.ant.fit\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    status, _headers, body = _request(
        server, "POST", "/correct", part,
        {"Content-Type": f"multipart/form-data; boundary={boundary}",
         "Content-Length": str(len(part))})
    assert status == 200
    assert len(body) == len(data)


def test_422_returns_first_bad_offset_and_server_survives(server):
    data = bytearray(build_basic_fit())
    data[9] = ord("X")  # corrupt magic
    status, headers, body = _request(
        server, "POST", "/correct", bytes(data),
        {"Content-Type": "application/octet-stream",
         "Content-Length": str(len(data))})
    assert status == 422
    assert headers["Content-Type"] == "application/json"
    import json
    err = json.loads(body)
    assert err["offset"] == 8
    assert "magic" in err["error"]
    # the process is still alive and serving
    status2, _, _ = _request(server, "GET", "/health")
    assert status2 == 200


def test_repeated_bad_files_never_crash_server(server):
    good = build_basic_fit()
    for _ in range(5):
        bad = bytearray(good)
        bad[-3] ^= 0x01  # break CRC
        status, _, body = _request(
            server, "POST", "/correct", bytes(bad),
            {"Content-Type": "application/octet-stream",
             "Content-Length": str(len(bad))})
        assert status == 422
    status, _, _ = _request(server, "GET", "/health")
    assert status == 200


def test_empty_body_is_400(server):
    status, _, _ = _request(
        server, "POST", "/correct", b"",
        {"Content-Type": "application/octet-stream", "Content-Length": "0"})
    assert status == 400


def test_no_correlation_file_round_trips_identically(server):
    from tests.fit_builder import FitBuilder, Field, UINT32, ENUM
    b = FitBuilder()
    b.add(0, [Field(0, ENUM, 4), Field(4, UINT32, 1_000_000_000)],
          local_num=0)
    data = b.build()
    status, _headers, body = _request(
        server, "POST", "/correct", data,
        {"Content-Type": "application/octet-stream",
         "Content-Length": str(len(data))})
    assert status == 200
    assert body == data


def test_unknown_route_404(server):
    status, _, _ = _request(server, "GET", "/nope")
    assert status == 404
