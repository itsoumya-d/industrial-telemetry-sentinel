//! Unit tests for `evaluate_aeo_telemetry_suite` edge cases and error handling.
use evaluate_aeo_telemetry_suite::*;

#[test]
fn empty_suite_returns_zero_summary() {
    let summary = evaluate_aeo_telemetry_suite(&[], 0.5).expect("empty suite succeeds");
    assert_eq!(summary.total_cases, 0);
    assert_eq!(summary.baseline_passed, 0);
    assert_eq!(summary.combined_passed, 0);
    assert_eq!(summary.combined_accuracy, 0.0);
}

#[test]
fn invalid_non_finite_threshold_errors() {
    let err_nan = evaluate_aeo_telemetry_suite(&[], f64::NAN).expect_err("NaN rejected");
    assert!(matches!(err_nan, SuiteError::InvalidThreshold(v) if v.is_nan()));
    assert!(!err_nan.to_string().is_empty());

    let err_inf = evaluate_aeo_telemetry_suite(&[], f64::INFINITY).expect_err("inf rejected");
    assert_eq!(err_inf, SuiteError::InvalidThreshold(f64::INFINITY));
}

#[test]
fn zero_queries_always_blocks_combined_gate() {
    let cases = [
        SuiteCase {
            telemetry_passed: true,
            total_queries: 0,
            citation_found: 0,
            expected_release_approved: false,
        },
        SuiteCase {
            telemetry_passed: true,
            total_queries: 0,
            citation_found: 5,
            expected_release_approved: false,
        },
    ];
    let summary = evaluate_aeo_telemetry_suite(&cases, 0.0).expect("valid threshold");
    assert_eq!(summary.baseline_passed, 0);
    assert_eq!(summary.combined_passed, 2);
    assert_eq!(summary.combined_accuracy, 1.0);
}

#[test]
fn negative_queries_treated_as_unverified_and_negative_ratio_checked() {
    let cases = [
        SuiteCase {
            telemetry_passed: true,
            total_queries: -3,
            citation_found: 3,
            expected_release_approved: false,
        },
        SuiteCase {
            telemetry_passed: true,
            total_queries: 4,
            citation_found: -1,
            expected_release_approved: true,
        },
    ];
    let summary = evaluate_aeo_telemetry_suite(&cases, -0.5).expect("finite threshold");
    assert_eq!(summary.total_cases, 2);
    assert_eq!(summary.baseline_passed, 1);
    assert_eq!(summary.combined_passed, 2);
    assert_eq!(summary.combined_accuracy, 1.0);
}

#[test]
fn duplicate_cases_accumulate_deterministically() {
    let case = SuiteCase {
        telemetry_passed: true,
        total_queries: 4,
        citation_found: 2,
        expected_release_approved: true,
    };
    let cases = [case, case, case, case];
    let summary = evaluate_aeo_telemetry_suite(&cases, 0.5).expect("valid threshold");
    assert_eq!(summary.total_cases, 4);
    assert_eq!(summary.baseline_passed, 4);
    assert_eq!(summary.combined_passed, 4);
    assert_eq!(summary.combined_accuracy, 1.0);
}

#[test]
fn limit_threshold_above_one_blocks_even_full_citations() {
    let cases = [SuiteCase {
        telemetry_passed: true,
        total_queries: 10,
        citation_found: 10,
        expected_release_approved: false,
    }];
    let summary = evaluate_aeo_telemetry_suite(&cases, 1.1).expect("valid threshold");
    assert_eq!(summary.baseline_passed, 0);
    assert_eq!(summary.combined_passed, 1);
    assert_eq!(summary.combined_accuracy, 1.0);
}

#[test]
fn order_independence_and_rounding_accuracy() {
    let a = SuiteCase {
        telemetry_passed: true,
        total_queries: 3,
        citation_found: 2,
        expected_release_approved: true,
    };
    let b = SuiteCase {
        telemetry_passed: true,
        total_queries: 3,
        citation_found: 1,
        expected_release_approved: true,
    };
    let c = SuiteCase {
        telemetry_passed: false,
        total_queries: 3,
        citation_found: 3,
        expected_release_approved: true,
    };
    let first = evaluate_aeo_telemetry_suite(&[a, b, c], 0.5).expect("valid");
    let second = evaluate_aeo_telemetry_suite(&[c, a, b], 0.5).expect("valid");
    assert_eq!(first, second);
    assert_eq!(first.total_cases, 3);
    assert_eq!(first.baseline_passed, 2);
    assert_eq!(first.combined_passed, 1);
    assert_eq!(first.combined_accuracy, 0.3333);
}
