# Notes: evaluate_aeo_telemetry_suite

Pure-stdlib Rust port of `evaluate_aeo_telemetry_suite` that compares telemetry-only release gating against combined telemetry and citation-ratio gating with typed inputs and parity verification.

## Design decisions

1. Typed `SuiteCase` and `SuiteSummary` structs replace untyped dictionaries so missing fields or wrong value types are rejected at the boundary instead of silently coercing inside the scoring loop.
2. `combined_accuracy` uses checked `i64` scaling and integer round-half-to-even rather than floating-point rounding so results match Python's `round(..., 4)` rule deterministically and reject counter overflow via `SuiteError::Overflow`.
3. Non-finite thresholds (`NaN` or infinity) return `SuiteError::InvalidThreshold` while finite thresholds outside `[0.0, 1.0]` preserve the Python comparison semantics (`ratio >= min_citation_ratio`).

## Interviewer questions

1. Q: Why use integer round-half-to-even instead of `(x * 10_000.0).round() / 10_000.0`?
   A: Rust's `f64::round` rounds halves away from zero, whereas Python's `round` rounds halves to the nearest even digit. Integer remainder comparison matches half-to-even cleanly without introducing extra floating-point error.
2. Q: How are `total_queries <= 0` handled compared with negative `citation_found`?
   A: Following the original adapter logic, `total_queries <= 0` forces `ratio = 0.0` and `combined_ok = false`. Negative `citation_found` with positive `total_queries` still computes the signed ratio and compares it directly against `min_citation_ratio`.
3. Q: Where does JSON input validation happen if the crate has no `serde` dependency?
   A: The library crate stays pure standard library with zero runtime dependencies. JSON decoding and type checks happen in the test harness (`tests/parity.rs`), matching how a thin host adapter validates wire payloads before invoking the core.
