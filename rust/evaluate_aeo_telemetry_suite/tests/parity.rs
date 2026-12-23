//! Parity: the crate must agree with the original `evaluate_aeo_telemetry_suite` on every case of `fixtures/evaluate_aeo_telemetry_suite.json`.
use evaluate_aeo_telemetry_suite::{evaluate_aeo_telemetry_suite, SuiteCase};
use serde_json::{json, Value};

fn parse_i64_field(obj: &serde_json::Map<String, Value>, key: &str) -> Result<i64, String> {
    match obj.get(key) {
        None => Ok(0),
        Some(Value::Number(n)) => n
            .as_i64()
            .ok_or_else(|| format!("field {key} is not an i64")),
        Some(Value::Bool(b)) => Ok(if *b { 1 } else { 0 }),
        Some(other) => Err(format!("field {key} is not an integer: {other}")),
    }
}

fn parse_bool_field(obj: &serde_json::Map<String, Value>, key: &str) -> bool {
    match obj.get(key) {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|v| v != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(m)) => !m.is_empty(),
    }
}

/// One case. `args` holds the arguments of the original function, in order.
/// An input that the crate refuses must give `Err`.
fn run_case(args: &[Value]) -> Result<Value, String> {
    let raw_cases = args
        .first()
        .and_then(Value::as_array)
        .ok_or_else(|| "missing cases array".to_string())?;
    let min_citation_ratio = match args.get(1) {
        None => 0.5,
        Some(Value::Number(n)) => n
            .as_f64()
            .ok_or_else(|| "invalid min_citation_ratio".to_string())?,
        Some(_) => return Err("min_citation_ratio must be a number".to_string()),
    };

    let mut parsed_cases = Vec::with_capacity(raw_cases.len());
    for item in raw_cases {
        let obj = item
            .as_object()
            .ok_or_else(|| "case entry must be an object".to_string())?;
        parsed_cases.push(SuiteCase {
            telemetry_passed: parse_bool_field(obj, "telemetry_passed"),
            total_queries: parse_i64_field(obj, "total_queries")?,
            citation_found: parse_i64_field(obj, "citation_found")?,
            expected_release_approved: parse_bool_field(obj, "expected_release_approved"),
        });
    }

    let summary = evaluate_aeo_telemetry_suite(&parsed_cases, min_citation_ratio)
        .map_err(|err| err.to_string())?;
    Ok(json!({
        "total_cases": summary.total_cases,
        "baseline_passed": summary.baseline_passed,
        "combined_passed": summary.combined_passed,
        "combined_accuracy": summary.combined_accuracy,
    }))
}

fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) if x.is_f64() || y.is_f64() => {
            match (x.as_f64(), y.as_f64()) {
                (Some(x), Some(y)) => (x - y).abs() <= 1e-9 * x.abs().max(y.abs()).max(1.0),
                _ => false,
            }
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(x, y)| same(x, y))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| same(v, w)))
        }
        _ => a == b,
    }
}

#[test]
fn parity_with_the_original_on_every_case() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../fixtures/evaluate_aeo_telemetry_suite.json"
    );
    let text = std::fs::read_to_string(path).expect("the fixtures file");
    let data: Value = serde_json::from_str(&text).expect("valid JSON");
    let cases = data["cases"].as_array().expect("a list of cases");
    assert!(cases.len() >= 10, "only {} cases", cases.len());
    for case in cases {
        let args = case["args"].as_array().expect("a list of arguments");
        match (run_case(args), case.get("expected")) {
            (Ok(got), Some(want)) => {
                assert!(same(&got, want), "{}: got {got}, want {want}", case["name"])
            }
            (Err(_), None) => {}
            (got, want) => panic!("{}: got {got:?}, want {want:?}", case["name"]),
        }
    }
}
