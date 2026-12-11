"""HTTP front-end for the FIT timestamp-correction engine.

Endpoints
---------
``GET /health``
    Liveness probe.

``POST /correct``
    Accepts a FIT file either as the raw request body
    (``Content-Type: application/octet-stream``) or as a
    ``multipart/form-data`` upload using the form field ``file``.

    * 200: returns the corrected FIT file (``application/vnd.ant.fit``).
      Files without a ``timestamp_correlation`` message come back byte for
      byte identical to the upload.
    * 422: invalid FIT file (bad magic/header/CRC, truncation, undefined
      local message number, ...).  The JSON body carries
      ``{"error": "...", "offset": <first bad byte>}``.
    * 400: no file payload supplied.
    * 413: payload larger than ``FIT_MAX_BODY_BYTES`` (default 64 MiB).

The process never exits because of a malformed upload.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from app.fit_time import FitFormatError, correct_fit

FIT_CONTENT_TYPE = "application/vnd.ant.fit"
DEFAULT_MAX_BODY_BYTES = 64 * 1024 * 1024
LOG = logging.getLogger("fit-correct")


class _FitHandler(BaseHTTPRequestHandler):
    server_version = "FitTimeCorrect/1.0"

    # injected by make_server
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        LOG.info("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") in ("/health", "/healthz", "/"):
            self._send(200, b"ok\n", "text/plain")
            return
        self._send_json(404, {"error": "not found"})

    # ----------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/correct":
            self._send_json(404, {"error": "not found"})
            return

        payload = self._read_payload()
        if isinstance(payload, tuple):
            self._send_json(payload[0], payload[1])
            return
        if not payload:
            self._send_json(400, {"error": "empty FIT payload"})
            return

        try:
            corrected, report = correct_fit(payload)
        except FitFormatError as exc:
            LOG.warning("rejected upload: %s", exc)
            self._send_json(422, {"error": exc.message, "offset": exc.offset})
            return
        except Exception as exc:  # defensive: never take the server down
            LOG.exception("unexpected failure")
            self._send_json(500, {"error": f"internal error: {exc!s}"})
            return

        headers = {"X-FIT-Corrected": "1" if report.corrected else "0",
                   "X-FIT-Time-Delta": str(report.delta)}
        self._send(200, corrected, FIT_CONTENT_TYPE, extra_headers=headers)

    # ------------------------------------------------------------- helpers
    def _read_payload(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return 400, {"error": "invalid Content-Length"}
        if length <= 0:
            return 400, {"error": "missing file payload"}
        if length > self.max_body_bytes:
            return 413, {"error": "payload too large",
                         "limit": self.max_body_bytes}

        ctype = self.headers.get("Content-Type", "")
        body = self.rfile.read(length)
        if len(body) != length:
            return 400, {"error": "truncated request body"}

        if ctype.startswith("multipart/form-data"):
            return self._extract_multipart(body, ctype)
        return body

    def _extract_multipart(self, body: bytes, ctype: str):
        boundary = self._multipart_boundary(ctype)
        if boundary is None:
            return 400, {"error": "multipart request missing boundary"}
        delim = b"--" + boundary
        parts = body.split(delim)
        for part in parts:
            if not part or part in (b"--", b"--\r\n", b"\r\n"):
                continue
            if b"\r\n\r\n" not in part:
                continue
            raw_headers, content = part.split(b"\r\n\r\n", 1)
            if b'name="file"' not in raw_headers:
                continue
            if content.endswith(b"\r\n"):
                content = content[:-2]
            return content
        return 400, {"error": 'multipart form has no "file" field'}

    @staticmethod
    def _multipart_boundary(ctype: str) -> Optional[bytes]:
        for item in ctype.split(";"):
            item = item.strip()
            if item.startswith("boundary="):
                value = item[len("boundary="):].strip('"')
                return value.encode("ascii")
        return None

    def _send(self, status: int, body: bytes, content_type: str,
              extra_headers: Optional[dict] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self._send(status, body, "application/json")


def make_server(host: str = "0.0.0.0", port: int = 8080,
                max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
                ) -> ThreadingHTTPServer:
    handler = _FitHandler
    handler.max_body_bytes = max_body_bytes
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd


def main() -> None:
    import os

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    host = os.environ.get("FIT_HOST", "0.0.0.0")
    port = int(os.environ.get("FIT_PORT", "8080"))
    max_body = int(os.environ.get("FIT_MAX_BODY_BYTES",
                                  str(DEFAULT_MAX_BODY_BYTES)))
    httpd = make_server(host, port, max_body)
    LOG.info("FIT time-correction service listening on %s:%s", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
