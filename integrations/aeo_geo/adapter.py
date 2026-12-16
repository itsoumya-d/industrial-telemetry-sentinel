"""HTTP adapter combining telemetry_sentinel verification with aeo_geo /api/ai-audit."""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Dict, Iterable, List, Tuple
import urllib.error
import urllib.parse
import urllib.request

from telemetry_sentinel.verify_repair import verify_telemetry_output


class AeoGeoBridgeError(RuntimeError):
    """Typed failure raised when aeo_geo bridge inputs or upstream responses fail."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AeoTelemetryReport:
    """Combined gate output from telemetry verification and aeo_geo visibility checks."""

    telemetry_score: int
    telemetry_passed: bool
    discovered_pages: int
    citation_found: int
    total_queries: int
    citation_ratio: float
    release_approved: bool
    blocked_reasons: Tuple[str, ...]


class AeoGeoClient:
    """Client invoking aeo_geo's public POST /api/ai-audit endpoint."""

    def __init__(self, base_url: str, timeout_s: float = 10.0) -> None:
        cleaned = (base_url or "").strip().rstrip("/")
        parsed = urllib.parse.urlparse(cleaned)
        if not cleaned or parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise AeoGeoBridgeError("INVALID_INPUT", "base_url must be a valid http(s) URL.")
        self.base_url = cleaned
        self.timeout_s = timeout_s

    def _post_audit(self, action: str, payload: Dict[str, Any]) -> Any:
        url = f"{self.base_url}/api/ai-audit"
        body = json.dumps({"action": action, "payload": payload}).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        hostname = urllib.parse.urlparse(url).hostname
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if hostname in {"127.0.0.1", "localhost"}
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise AeoGeoBridgeError("API_ERROR", f"aeo_geo {action} returned HTTP {exc.code}.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AeoGeoBridgeError("API_ERROR", f"aeo_geo {action} request failed: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AeoGeoBridgeError("MALFORMED_RESPONSE", "aeo_geo returned invalid JSON.") from exc
        if not isinstance(data, list):
            raise AeoGeoBridgeError("MALFORMED_RESPONSE", f"Expected JSON list from aeo_geo {action}.")
        return data

    def discover(self, website_url: str) -> List[Dict[str, Any]]:
        clean = (website_url or "").strip()
        if not clean:
            raise AeoGeoBridgeError("INVALID_INPUT", "website_url must be non-empty.")
        return self._post_audit("DISCOVER", {"url": clean})

    def check_visibility_batch(self, domain: str, queries: Iterable[str], platform: str = "Gemini") -> List[Dict[str, Any]]:
        query_list = [q.strip() for q in queries if q and q.strip()]
        clean_domain = (domain or "").strip()
        if not clean_domain or not query_list:
            raise AeoGeoBridgeError("INVALID_INPUT", "domain and non-empty queries are required.")
        checks = [{"query": q, "domain": clean_domain, "platform": platform} for q in query_list]
        return self._post_audit("CHECK_VISIBILITY_BATCH", {"checks": checks})


def evaluate_telemetry_with_aeo(
    telemetry_payload: Dict[str, Any],
    website_url: str,
    queries: Iterable[str],
    client: AeoGeoClient,
    platform: str = "Gemini",
    min_citation_ratio: float = 0.5,
) -> AeoTelemetryReport:
    """Gate facility telemetry verification together with public aeo_geo citation coverage."""
    query_list = [q.strip() for q in queries if q and q.strip()]
    parsed_site = urllib.parse.urlparse((website_url or "").strip())
    domain = (parsed_site.hostname or "").removeprefix("www.")
    if not isinstance(telemetry_payload, dict) or not domain or not query_list:
        raise AeoGeoBridgeError("INVALID_INPUT", "telemetry_payload, valid website_url, and queries are required.")

    tel_res = verify_telemetry_output(telemetry_payload)
    discovered = client.discover(website_url)
    visibility = client.check_visibility_batch(domain, query_list, platform=platform)
    citations = sum(1 for item in visibility if isinstance(item, dict) and bool(item.get("citationFound")))
    ratio = round(citations / len(query_list), 4)

    blocked: List[str] = []
    if not tel_res.passed:
        blocked.append(f"TELEMETRY_FAILED:{tel_res.score}<{tel_res.threshold}")
    if ratio < min_citation_ratio:
        blocked.append(f"CITATION_BELOW_THRESHOLD:{ratio}<{min_citation_ratio}")

    return AeoTelemetryReport(
        telemetry_score=tel_res.score,
        telemetry_passed=tel_res.passed,
        discovered_pages=len(discovered),
        citation_found=citations,
        total_queries=len(query_list),
        citation_ratio=ratio,
        release_approved=(len(blocked) == 0),
        blocked_reasons=tuple(blocked),
    )


def evaluate_aeo_telemetry_suite(
    cases: List[Dict[str, Any]], min_citation_ratio: float = 0.5
) -> Dict[str, Any]:
    """Compare telemetry-only approval (baseline) vs combined telemetry + AEO citation gate."""
    baseline_passed = 0
    combined_passed = 0
    for c in cases:
        tel_ok = bool(c.get("telemetry_passed"))
        total_q = int(c.get("total_queries", 0))
        cited = int(c.get("citation_found", 0))
        ratio = (cited / total_q) if total_q > 0 else 0.0
        combined_ok = tel_ok and total_q > 0 and ratio >= min_citation_ratio
        expected = bool(c.get("expected_release_approved"))
        if tel_ok == expected:
            baseline_passed += 1
        if combined_ok == expected:
            combined_passed += 1
    n = len(cases)
    return {
        "total_cases": n,
        "baseline_passed": baseline_passed,
        "combined_passed": combined_passed,
        "combined_accuracy": round(combined_passed / n, 4) if n else 0.0,
    }
