"""Local HTTP server mirroring API Gateway + Lambda + EventBridge + DynamoDB + SNS."""

from __future__ import annotations

import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.core.store import get_store
from backend.handlers.common import json_response
from backend.handlers.telemetry_tick import lambda_handler as tick_worker_handler
from backend.handlers.trip_api import lambda_handler as trip_api_handler

FRONTEND_DIR = ROOT_DIR / "frontend"


def dispatch_api(
    method: str,
    raw_path: str,
    body_bytes: bytes = b"",
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    parsed = urlparse(raw_path)
    path = parsed.path
    q_params = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
    event: Dict[str, Any] = {
        "rawPath": path,
        "queryStringParameters": q_params,
        "headers": {k.lower(): v for k, v in (headers or {}).items()},
        "requestContext": {"http": {"method": method}},
        "body": body_bytes.decode("utf-8") if body_bytes else "",
    }

    if path.rstrip("/") == "/api/health":
        store = get_store()
        return json_response(
            200,
            {
                "status": "ok",
                "service": "FogLine",
                "region": os.environ.get("AWS_REGION", "ap-southeast-2"),
                "storage_backend": os.environ.get("STORAGE_BACKEND", "local"),
                "trips_count": len(store.list_trips(include_private=False)),
            },
        )

    if path.rstrip("/") == "/api/eventbridge/sweep" and method == "POST":
        return json_response(200, tick_worker_handler(event))

    if (
        path.startswith("/api/trips")
        or path.startswith("/api/weather/")
        or path.rstrip("/") in ("/api/alerts", "/api/verify", "/api/metrics", "/api/network", "/api/backtest", "/api/calibration")
    ):
        return trip_api_handler(event)

    return json_response(404, {"error": f"Unknown API route: {method} {path}"})


class FogLineHTTPHandler(BaseHTTPRequestHandler):
    server_version = "FogLineLocal/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("FOGLINE_QUIET_LOGS") != "1":
            super().log_message(format, *args)

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        if self.path.startswith("/api/"):
            hdrs = {k: v for k, v in self.headers.items()}
            resp = dispatch_api(method, self.path, body, headers=hdrs)
            self.send_response(resp["statusCode"])
            for k, v in resp.get("headers", {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(resp["body"].encode("utf-8"))
            return
        self._serve_static()

    def _serve_static(self) -> None:
        req_path = urlparse(self.path).path
        rel = "index.html" if req_path in ("/", "") else req_path.lstrip("/")
        target = (FRONTEND_DIR / rel).resolve()
        if not str(target).startswith(str(FRONTEND_DIR.resolve())) or not target.is_file():
            target = FRONTEND_DIR / "index.html"
        content_type, _ = mimetypes.guess_type(str(target))
        self.send_response(200)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.end_headers()
        self.wfile.write(target.read_bytes())

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_OPTIONS(self) -> None:
        self._handle("OPTIONS")


def create_server(host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    get_store()
    return ThreadingHTTPServer((host, port), FogLineHTTPHandler)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "127.0.0.1")
    srv = create_server(host, port)
    print(f"FogLine running at http://{host}:{port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.server_close()
