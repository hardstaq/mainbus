//! JSON log lines on stderr, the shape Go's log/slog JSON handler wrote,
//! so the monitoring stack's queries and the runbooks keep working:
//!
//! {"time":"2026-11-11T20:05:00.123456789Z","level":"INFO","msg":"signed in","user":"ada"}
//!
//! Attributes keep the order they are given in. Secrets are never logged:
//! callers pass only names, counts and error texts that carry none.

use serde_json::Value;
use std::io::Write;
use std::sync::{Arc, Mutex};
use std::time::SystemTime;

/// A system error as Go words it: "no such file or directory", without
/// Rust's " (os error 2)".
pub fn os_error(e: &std::io::Error) -> String {
    let s = e.to_string();
    let s = match s.rfind(" (os error ") {
        Some(i) => &s[..i],
        None => &s,
    };
    let mut c = s.chars();
    match c.next() {
        Some(f) => f.to_lowercase().collect::<String>() + c.as_str(),
        None => String::new(),
    }
}

/// Where the lines go: stderr, nowhere (tests) or a buffer (tests).
#[derive(Clone)]
pub struct Logger {
    out: Option<Arc<Mutex<Vec<u8>>>>,
    discard: bool,
}

impl Logger {
    /// Lines to stderr.
    pub fn stderr() -> Self {
        Logger { out: None, discard: false }
    }

    /// No lines at all.
    pub fn discard() -> Self {
        Logger { out: None, discard: true }
    }

    /// Lines into a buffer the caller can read.
    pub fn buffer() -> (Self, Arc<Mutex<Vec<u8>>>) {
        let b = Arc::new(Mutex::new(Vec::new()));
        (Logger { out: Some(b.clone()), discard: false }, b)
    }

    pub fn info(&self, msg: &str, attrs: &[(&str, Value)]) {
        self.log("INFO", msg, attrs)
    }

    pub fn warn(&self, msg: &str, attrs: &[(&str, Value)]) {
        self.log("WARN", msg, attrs)
    }

    pub fn error(&self, msg: &str, attrs: &[(&str, Value)]) {
        self.log("ERROR", msg, attrs)
    }

    fn log(&self, level: &str, msg: &str, attrs: &[(&str, Value)]) {
        if self.discard {
            return;
        }
        let line = format_line(SystemTime::now(), level, msg, attrs);
        match &self.out {
            Some(b) => b.lock().unwrap_or_else(|e| e.into_inner()).extend_from_slice(line.as_bytes()),
            // A failed write to stderr has nowhere to be reported.
            None => drop(std::io::stderr().lock().write_all(line.as_bytes())),
        }
    }
}

fn format_line(t: SystemTime, level: &str, msg: &str, attrs: &[(&str, Value)]) -> String {
    let q = |s: &str| Value::String(s.to_string()).to_string();
    let mut line =
        format!("{{\"time\":{},\"level\":{},\"msg\":{}", q(&crate::clock::rfc3339_nano(t)), q(level), q(msg));
    for (k, v) in attrs {
        line.push(',');
        line.push_str(&q(k));
        line.push(':');
        line.push_str(&v.to_string());
    }
    line.push_str("}\n");
    line
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::time::{Duration, UNIX_EPOCH};

    #[test]
    fn lines_have_slogs_shape() {
        let t = UNIX_EPOCH + Duration::from_millis(1_793_000_000_123);
        let line = format_line(
            t,
            "INFO",
            "mainbus-ui started",
            &[("version", json!("v0.1.0-dev")), ("tools", json!(6)), ("namespaces", json!(true))],
        );
        assert_eq!(
            line,
            "{\"time\":\"2026-10-26T07:33:20.123Z\",\"level\":\"INFO\",\"msg\":\"mainbus-ui started\",\
             \"version\":\"v0.1.0-dev\",\"tools\":6,\"namespaces\":true}\n"
        );
        let v: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(v["msg"], "mainbus-ui started");
    }
}
