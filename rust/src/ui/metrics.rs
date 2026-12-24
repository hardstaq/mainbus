//! A handful of counters in Prometheus's text format, written by hand: a
//! metrics crate would bring more dependencies than this whole program.
//! Names, labels and help texts are the Go UI's (the dashboard and alerts
//! read them).

use std::sync::atomic::{AtomicU64, Ordering};

#[derive(Default)]
pub struct Metrics {
    /// By status class: index 1 is 1xx ... 5 is 5xx.
    requests: [AtomicU64; 6],
    pub login_success: AtomicU64,
    pub login_failure: AtomicU64,
}

impl Metrics {
    pub fn request(&self, status: u16) {
        let c = (status / 100) as usize;
        if (1..=5).contains(&c) {
            self.requests[c].fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn success(&self) {
        self.login_success.fetch_add(1, Ordering::Relaxed);
    }

    pub fn failure(&self) {
        self.login_failure.fetch_add(1, Ordering::Relaxed);
    }

    pub fn write(&self, version: &str) -> String {
        let mut w = String::new();
        w.push_str("# HELP mainbus_ui_build_info The running version of the MainBus UI.\n");
        w.push_str("# TYPE mainbus_ui_build_info gauge\n");
        w.push_str(&format!("mainbus_ui_build_info{{version={}}} 1\n", go_quote(version)));
        w.push_str("# HELP mainbus_ui_http_requests_total Requests served on the app port, by status class.\n");
        w.push_str("# TYPE mainbus_ui_http_requests_total counter\n");
        // Index 0 is never counted (request() takes 1xx to 5xx only).
        for (c, n) in self.requests.iter().enumerate().skip(1) {
            w.push_str(&format!("mainbus_ui_http_requests_total{{code=\"{c}xx\"}} {}\n", n.load(Ordering::Relaxed)));
        }
        w.push_str("# HELP mainbus_ui_logins_total Sign-ins through authentik, by result.\n");
        w.push_str("# TYPE mainbus_ui_logins_total counter\n");
        w.push_str(&format!(
            "mainbus_ui_logins_total{{result=\"success\"}} {}\n",
            self.login_success.load(Ordering::Relaxed)
        ));
        w.push_str(&format!(
            "mainbus_ui_logins_total{{result=\"failure\"}} {}\n",
            self.login_failure.load(Ordering::Relaxed)
        ));
        w
    }
}

/// A label value in double quotes, escaped as Go's %q does for the
/// characters a version can hold.
fn go_quote(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            c if c.is_control() => out.push_str(&format!("\\x{:02x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn text_format() {
        let m = Metrics::default();
        m.request(302);
        m.request(303);
        m.request(99);
        m.success();
        let t = m.write("v0.1.0-dev");
        for want in [
            "mainbus_ui_build_info{version=\"v0.1.0-dev\"} 1\n",
            "mainbus_ui_http_requests_total{code=\"3xx\"} 2\n",
            "mainbus_ui_http_requests_total{code=\"1xx\"} 0\n",
            "mainbus_ui_logins_total{result=\"success\"} 1\n",
            "mainbus_ui_logins_total{result=\"failure\"} 0\n",
        ] {
            assert!(t.contains(want), "lacks {want:?}:\n{t}");
        }
        assert_eq!(go_quote("a\"b"), "\"a\\\"b\"");
    }
}
