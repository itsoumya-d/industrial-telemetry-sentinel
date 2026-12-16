import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import threading
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from integrations.aeo_geo.adapter import (  # noqa: E402
    AeoGeoBridgeError, AeoGeoClient, evaluate_aeo_telemetry_suite, evaluate_telemetry_with_aeo,
)

FIXTURE_PATH = ROOT / "integrations" / "aeo_geo" / "fixtures" / "facility_compliance_fixture.json"
EXAMPLE_PATH = ROOT / "integrations" / "aeo_geo" / "example.py"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _start_stub_server(mode: str = "healthy", cite_count: int = 2):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if mode == "http_502":
                self.send_response(502); self.end_headers(); self.wfile.write(b'{"error":"upstream failed"}'); return
            if mode == "bad_json":
                self.send_response(200); self.end_headers(); self.wfile.write(b"{broken-json"); return
            action = body.get("action")
            if action == "DISCOVER":
                res = [{"url": "https://grid-ops.example.com/", "type": "HOMEPAGE", "status": "ok"}]
            elif action == "CHECK_VISIBILITY_BATCH":
                checks = body.get("payload", {}).get("checks", [])
                res = [{"platform": c.get("platform", "Gemini"), "rank": i + 1, "citationFound": i < cite_count, "sentiment": 0.9} for i, c in enumerate(checks)]
            else:
                self.send_response(400); self.end_headers(); return
            raw = json.dumps(res).encode("utf-8")
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw))); self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def test_evaluate_telemetry_with_aeo_passes_when_both_healthy():
    srv, url = _start_stub_server(cite_count=2)
    try:
        res = evaluate_telemetry_with_aeo(FIXTURE["telemetry"], FIXTURE["website_url"], FIXTURE["queries"], AeoGeoClient(url))
        assert res.release_approved is True and res.telemetry_passed is True
        assert res.citation_ratio == 1.0 and res.blocked_reasons == ()
    finally:
        srv.shutdown()


def test_rejects_empty_config_and_empty_queries():
    with pytest.raises(AeoGeoBridgeError) as exc_cfg:
        AeoGeoClient("   ")
    assert exc_cfg.value.code == "INVALID_INPUT"
    with pytest.raises(AeoGeoBridgeError) as exc_q:
        evaluate_telemetry_with_aeo(FIXTURE["telemetry"], FIXTURE["website_url"], [], AeoGeoClient("http://127.0.0.1:1"))
    assert exc_q.value.code == "INVALID_INPUT"


def test_raises_on_malformed_json_response():
    srv, url = _start_stub_server(mode="bad_json")
    try:
        with pytest.raises(AeoGeoBridgeError) as exc:
            evaluate_telemetry_with_aeo(FIXTURE["telemetry"], FIXTURE["website_url"], FIXTURE["queries"], AeoGeoClient(url))
        assert exc.value.code == "MALFORMED_RESPONSE"
    finally:
        srv.shutdown()


def test_boundary_citation_threshold_blocks_below_min_ratio():
    srv_low, url_low = _start_stub_server(cite_count=1)
    try:
        blocked = evaluate_telemetry_with_aeo(FIXTURE["telemetry"], FIXTURE["website_url"], ["q1", "q2", "q3"], AeoGeoClient(url_low), min_citation_ratio=0.5)
        assert blocked.release_approved is False
        assert any("CITATION_BELOW_THRESHOLD" in r for r in blocked.blocked_reasons)
        boundary_ok = evaluate_telemetry_with_aeo(FIXTURE["telemetry"], FIXTURE["website_url"], ["q1", "q2"], AeoGeoClient(url_low), min_citation_ratio=0.5)
        assert boundary_ok.release_approved is True
    finally:
        srv_low.shutdown()


def test_raises_on_downstream_http_error():
    srv, url = _start_stub_server(mode="http_502")
    try:
        with pytest.raises(AeoGeoBridgeError) as exc:
            evaluate_telemetry_with_aeo(FIXTURE["telemetry"], FIXTURE["website_url"], FIXTURE["queries"], AeoGeoClient(url))
        assert exc.value.code == "API_ERROR"
    finally:
        srv.shutdown()


def test_example_cli_end_to_end_and_12_case_eval():
    srv, url = _start_stub_server(cite_count=2)
    try:
        proc = subprocess.run([sys.executable, str(EXAMPLE_PATH), "--aeo-geo-url", url], cwd=str(ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        assert out["release_approved"] is True
        assert out["eval_summary"]["total_cases"] == 12 and out["eval_summary"]["combined_passed"] == 12
        s1 = evaluate_aeo_telemetry_suite(FIXTURE["judged_cases"])
        assert s1 == evaluate_aeo_telemetry_suite(FIXTURE["judged_cases"])
        assert s1["baseline_passed"] == 6 and s1["combined_passed"] == 12
    finally:
        srv.shutdown()
