"""End-to-end HTTP verification against a live local FogLine server."""

import json
import os
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["FOGLINE_QUIET_LOGS"] = "1"


def request_json(base: str, method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200, f"Unexpected status {resp.status} for {path}"
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["FOGLINE_DATA_DIR"] = tmpdir
        from backend.local_server import create_server

        server = create_server("127.0.0.1", 0)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            health = request_json(base, "GET", "/api/health")
            assert health["status"] == "ok" and health["trips_count"] == 4

            step4 = request_json(base, "POST", "/api/trips/trip-del-cnb-01/tick", {"step_index": 4})
            assert step4["alert"] is not None

            alerts = request_json(base, "GET", "/api/alerts")
            assert len(alerts["alerts"]) >= 1

            verify = request_json(base, "GET", "/api/verify")
            assert verify["all_passed"] and verify["max_abs_error"] <= 0.015

            with urllib.request.urlopen(f"{base}/", timeout=5) as html_resp:
                assert "FogLine" in html_resp.read().decode("utf-8")

            print(f"E2E verification passed on {base}.")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
