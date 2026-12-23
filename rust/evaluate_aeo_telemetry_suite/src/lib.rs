//! Evaluates telemetry-only approval against a combined telemetry and citation-ratio gate.
#![forbid(unsafe_code)]

use std::error::Error;
use std::fmt;

/// Single evaluation case comparing telemetry status and citation counts to an expected outcome.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SuiteCase {
    /// Whether the standalone telemetry gate passed.
    pub telemetry_passed: bool,
    /// Total number of visibility queries evaluated.
    pub total_queries: i64,
    /// Number of queries that returned a valid citation.
    pub citation_found: i64,
    /// Ground-truth release approval expectation for this case.
    pub expected_release_approved: bool,
}

/// Aggregated pass counts and accuracy for baseline versus combined release gating.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SuiteSummary {
    /// Total number of evaluated cases.
    pub total_cases: i64,
    /// Count of cases where telemetry-only approval matched expectation.
    pub baseline_passed: i64,
    /// Count of cases where combined telemetry and citation gating matched expectation.
    pub combined_passed: i64,
    /// Combined accuracy rounded to four decimal places using round-half-to-even.
    pub combined_accuracy: f64,
}

/// Failure returned when suite evaluation inputs are invalid or overflow checked arithmetic.
#[derive(Debug, Clone, PartialEq)]
pub enum SuiteError {
    /// The citation ratio threshold is not finite.
    InvalidThreshold(f64),
    /// Integer counting or scaling overflowed `i64`.
    Overflow,
}

impl fmt::Display for SuiteError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SuiteError::InvalidThreshold(value) => {
                write!(f, "min_citation_ratio must be finite, got {value}")
            }
            SuiteError::Overflow => write!(f, "integer overflow while evaluating suite"),
        }
    }
}

impl Error for SuiteError {}

/// Rounds `numerator / denominator` to four decimal places using round-half-to-even.
fn round_ratio_4(numerator: i64, denominator: i64) -> Result<f64, SuiteError> {
    if denominator <= 0 {
        return Ok(0.0);
    }
    let scaled = numerator.checked_mul(10_000).ok_or(SuiteError::Overflow)?;
    let mut quotient = scaled / denominator;
    let remainder = scaled % denominator;
    let twice_remainder = remainder.checked_mul(2).ok_or(SuiteError::Overflow)?;
    if twice_remainder > denominator || (twice_remainder == denominator && quotient % 2 != 0) {
        quotient = quotient.checked_add(1).ok_or(SuiteError::Overflow)?;
    }
    Ok((quotient as f64) / 10_000.0)
}

/// Compares telemetry-only approval against combined telemetry and citation-ratio gating.
pub fn evaluate_aeo_telemetry_suite(
    cases: &[SuiteCase],
    min_citation_ratio: f64,
) -> Result<SuiteSummary, SuiteError> {
    if !min_citation_ratio.is_finite() {
        return Err(SuiteError::InvalidThreshold(min_citation_ratio));
    }

    let mut baseline_passed: i64 = 0;
    let mut combined_passed: i64 = 0;

    for case in cases {
        let ratio = if case.total_queries > 0 {
            (case.citation_found as f64) / (case.total_queries as f64)
        } else {
            0.0
        };
        let combined_ok =
            case.telemetry_passed && case.total_queries > 0 && ratio >= min_citation_ratio;
        if case.telemetry_passed == case.expected_release_approved {
            baseline_passed = baseline_passed.checked_add(1).ok_or(SuiteError::Overflow)?;
        }
        if combined_ok == case.expected_release_approved {
            combined_passed = combined_passed.checked_add(1).ok_or(SuiteError::Overflow)?;
        }
    }

    let total_cases = i64::try_from(cases.len()).map_err(|_| SuiteError::Overflow)?;
    let combined_accuracy = round_ratio_4(combined_passed, total_cases)?;

    Ok(SuiteSummary {
        total_cases,
        baseline_passed,
        combined_passed,
        combined_accuracy,
    })
}
