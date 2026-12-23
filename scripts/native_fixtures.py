"""Runs the original `evaluate_aeo_telemetry_suite` of this repo and writes fixtures/evaluate_aeo_telemetry_suite.json.

The Rust core in rust/evaluate_aeo_telemetry_suite must give the same answer for every case.
"""

import dataclasses
import enum
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from integrations.aeo_geo.adapter import evaluate_aeo_telemetry_suite  # noqa: E402

# Each case: ("short_name", [first argument, second argument, ...]).
CASES = [
    (
        "all_approved_full_citations",
        [
            [
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 4, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 2, "citation_found": 2, "expected_release_approved": True},
            ],
            0.5,
        ],
    ),
    (
        "combined_blocks_low_citation",
        [
            [
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 3, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 1, "expected_release_approved": False},
            ],
            0.5,
        ],
    ),
    (
        "baseline_beats_strict_threshold",
        [
            [
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 3, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 4, "expected_release_approved": True},
                {"telemetry_passed": False, "total_queries": 4, "citation_found": 4, "expected_release_approved": False},
            ],
            0.8,
        ],
    ),
    (
        "mixed_four_case_suite",
        [
            [
                {"telemetry_passed": True, "total_queries": 6, "citation_found": 3, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 5, "citation_found": 2, "expected_release_approved": False},
                {"telemetry_passed": False, "total_queries": 4, "citation_found": 4, "expected_release_approved": False},
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 1, "expected_release_approved": True},
            ],
            0.5,
        ],
    ),
    (
        "five_case_partial_accuracy",
        [
            [
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 3, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 2, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 1, "expected_release_approved": True},
                {"telemetry_passed": False, "total_queries": 4, "citation_found": 0, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 4, "citation_found": 4, "expected_release_approved": False},
            ],
            0.75,
        ],
    ),
    (
        "exact_half_boundary_ratio",
        [
            [
                {"telemetry_passed": True, "total_queries": 2, "citation_found": 1, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 8, "citation_found": 4, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 10, "citation_found": 4, "expected_release_approved": False},
            ],
            0.5,
        ],
    ),
    (
        "empty_suite",
        [
            [],
            0.5,
        ],
    ),
    (
        "zero_queries_and_citations",
        [
            [
                {"telemetry_passed": True, "total_queries": 0, "citation_found": 0, "expected_release_approved": False},
                {"telemetry_passed": True, "total_queries": 0, "citation_found": 3, "expected_release_approved": False},
                {"telemetry_passed": True, "total_queries": 3, "citation_found": 0, "expected_release_approved": False},
            ],
            0.0,
        ],
    ),
    (
        "limit_threshold_one_point_zero",
        [
            [
                {"telemetry_passed": True, "total_queries": 1000, "citation_found": 1000, "expected_release_approved": True},
                {"telemetry_passed": True, "total_queries": 1000, "citation_found": 999, "expected_release_approved": False},
                {"telemetry_passed": False, "total_queries": 1000, "citation_found": 1000, "expected_release_approved": False},
            ],
            1.0,
        ],
    ),
    (
        "negative_queries_and_citations",
        [
            [
                {"telemetry_passed": True, "total_queries": -5, "citation_found": 5, "expected_release_approved": False},
                {"telemetry_passed": True, "total_queries": 5, "citation_found": -2, "expected_release_approved": False},
                {"telemetry_passed": True, "total_queries": 5, "citation_found": -2, "expected_release_approved": True},
            ],
            -0.5,
        ],
    ),
    (
        "unicode_extra_metadata_fields",
        [
            [
                {
                    "telemetry_passed": True,
                    "total_queries": 3,
                    "citation_found": 2,
                    "expected_release_approved": True,
                    "label": "Tāmaki Makaurau — 日本語",
                },
                {
                    "telemetry_passed": False,
                    "total_queries": 3,
                    "citation_found": 3,
                    "expected_release_approved": False,
                    "label": "Ωμέγα-sensor",
                },
            ],
            0.6,
        ],
    ),
    (
        "invalid_total_queries_string",
        [
            [
                {"telemetry_passed": True, "total_queries": "invalid", "citation_found": 1, "expected_release_approved": True},
            ],
            0.5,
        ],
    ),
]


def call(args):
    """Calls the original function with the arguments of one case."""
    return evaluate_aeo_telemetry_suite(*args)


def plain(value):
    """Turns a result into plain JSON data."""
    if dataclasses.is_dataclass(value):
        return plain(dataclasses.asdict(value))
    if isinstance(value, enum.Enum):
        return plain(value.value)
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def main():
    cases = []
    for name, args in CASES:
        case = {"name": name, "args": plain(args)}
        try:
            case["expected"] = plain(call(args))
        except Exception as error:
            case["error"] = type(error).__name__
        cases.append(case)
    data = {"unit": "evaluate_aeo_telemetry_suite", "source": "integrations/aeo_geo/adapter.py:evaluate_aeo_telemetry_suite", "cases": cases}
    out = ROOT / "fixtures" / "evaluate_aeo_telemetry_suite.json"
    out.parent.mkdir(exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
    out.write_text(text + "\n", encoding="utf-8")
    print(f"{len(cases)} cases written to fixtures/evaluate_aeo_telemetry_suite.json")


if __name__ == "__main__":
    main()
