//! The evidence of `mainbus purge --logs-bucket`
//! (https://docs.hardstaq.com/mainbus/hcloud.html#mainbus-down-and-mainbus-purge). ansible-playbook exits 0 when it ran no task at
//! all (a tag setting, no host in the hypervisor group), so an exit code
//! proves neither that the facts were shown nor that the bucket is gone. Each
//! of the two playbooks is handed the path of a marker file, in a private
//! directory of this run (the extra var mainbus_purge_logs_marker), and the
//! role writes it at its last task: the facts after they were shown, the
//! delete after its final assert. The CLI asks for the code only after the
//! first marker is there and says this environment, and reports the purge
//! done only after the second. The marker holds the environment, the bucket's
//! name and its state, never a key:
//!
//! ```text
//! mainbus-logs-bucket-marker 1
//! phase=facts
//! environment=hlab
//! bucket=mainbus-hlab-logs
//! state=present
//! ```

use std::fs::{self, DirBuilder};
use std::os::unix::fs::DirBuilderExt;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use super::{Step, fail};

const HEADER: &str = "mainbus-logs-bucket-marker 1";

/// What a marker says about the logs bucket: its name and its state.
#[derive(Debug, PartialEq, Eq)]
pub struct Marker {
    pub bucket: String,
    pub state: String,
}

/// The two phases and the states each may report.
#[derive(Clone, Copy)]
pub enum Phase {
    Facts,
    Delete,
}

impl Phase {
    pub fn name(self) -> &'static str {
        match self {
            Phase::Facts => "facts",
            Phase::Delete => "delete",
        }
    }

    fn states(self) -> &'static [&'static str] {
        match self {
            Phase::Facts => &["present", "absent"],
            Phase::Delete => &["deleted", "absent"],
        }
    }

    fn possessive(self) -> &'static str {
        match self {
            Phase::Facts => "the facts' marker",
            Phase::Delete => "the delete's marker",
        }
    }
}

/// A private directory of this run, removed when the run ends.
pub struct Markers {
    dir: PathBuf,
}

impl Markers {
    /// A new directory of mode 0700 under the temporary directory: never an
    /// existing one, so nobody else can have put a marker in it.
    pub fn new() -> Step<Markers> {
        let base = std::env::temp_dir();
        for _ in 0..8 {
            let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.subsec_nanos());
            let dir = base.join(format!("mainbus-purge-{}-{nanos}", std::process::id()));
            match DirBuilder::new().mode(0o700).create(&dir) {
                Ok(()) => return Ok(Markers { dir }),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
                Err(e) => {
                    return fail(format!(
                        "mainbus purge --logs-bucket: cannot make a private directory under {} for the playbooks' markers: {e}. Nothing was changed.",
                        base.display()
                    ));
                }
            }
        }
        fail(
            "mainbus purge --logs-bucket: cannot make a private directory for the playbooks' markers. Nothing was changed.",
        )
    }

    pub fn path(&self, phase: Phase) -> PathBuf {
        self.dir.join(phase.name())
    }

    /// The playbook's extra var: the marker's path, as JSON so that no
    /// character of the path is read as anything else.
    pub fn extra(&self, phase: Phase) -> Vec<String> {
        let path = self.path(phase);
        let json = format!("{{\"mainbus_purge_logs_marker\": {}}}", json_string(&path.to_string_lossy()));
        vec!["-e".to_string(), json]
    }

    /// The marker the playbook wrote, judged: refuses (with what to do) when
    /// it is not there, or says another environment, another bucket than the
    /// facts' (bucket), another phase or a state this phase never reports.
    pub fn read(&self, phase: Phase, env: &str, inventory: &str, bucket: Option<&str>) -> Step<Marker> {
        let path = self.path(phase);
        let text = fs::read_to_string(&path).ok();
        let Some(text) = text else {
            return fail(no_task(phase, inventory));
        };
        match judge(&text, phase, env, bucket) {
            Ok(m) => Ok(m),
            Err(why) => fail(format!(
                "mainbus purge --logs-bucket: the playbook's marker {why}. {}",
                match phase {
                    Phase::Facts => "Nothing was deleted.",
                    Phase::Delete => "The logs bucket is not reported deleted: run the command again.",
                }
            )),
        }
    }
}

impl Drop for Markers {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

/// The refusal when the marker is missing: the playbook exited 0 (or the CLI
/// would not be here) having run no task on the logs bucket.
fn no_task(phase: Phase, inventory: &str) -> String {
    let what = match phase {
        Phase::Facts => "The facts were not shown, so no code is asked. Nothing was deleted.",
        Phase::Delete => {
            "The logs bucket is not reported deleted: run the command again, and read the Ansible output above."
        }
    };
    format!(
        "mainbus purge --logs-bucket: the playbook ran no task on the logs bucket (it exited 0 and wrote no marker: an Ansible setting that skips tasks, or no host in the hypervisor group of {inventory}/environment.yml). {what}"
    )
}

/// What a marker's text says, or why it is not the one asked for.
pub fn judge(text: &str, phase: Phase, env: &str, facts_bucket: Option<&str>) -> Result<Marker, String> {
    let mut lines = text.lines();
    if lines.next() != Some(HEADER) {
        return Err("is not a marker of mainbus purge --logs-bucket".to_string());
    }
    let field = |name: &str| -> Option<&str> {
        let mut found = text.lines().filter_map(|l| l.strip_prefix(name).and_then(|r| r.strip_prefix('=')));
        let first = found.next()?;
        found.next().is_none().then_some(first)
    };
    let (Some(p), Some(e), Some(b), Some(s)) = (field("phase"), field("environment"), field("bucket"), field("state"))
    else {
        return Err("lacks its phase, environment, bucket or state".to_string());
    };
    if p != phase.name() {
        return Err(format!("is not {} (it says phase {p})", phase.possessive()));
    }
    if e != env {
        return Err(format!("names environment {e}, not {env}"));
    }
    if b.is_empty() || !b.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'.' || c == b'-') {
        return Err("names no bucket".to_string());
    }
    if let Some(want) = facts_bucket
        && b != want
    {
        return Err(format!("names bucket {b}, not {want}, which the facts showed"));
    }
    if !phase.states().contains(&s) {
        return Err(format!("says state {s}, which the {} phase never reports", phase.name()));
    }
    Ok(Marker { bucket: b.to_string(), state: s.to_string() })
}

/// A JSON string literal.
fn json_string(s: &str) -> String {
    let mut out = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c if u32::from(c) < 0x20 => out.push_str(&format!("\\u{:04x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(phase: &str, env: &str, bucket: &str, state: &str) -> String {
        format!("{HEADER}\nphase={phase}\nenvironment={env}\nbucket={bucket}\nstate={state}\n")
    }

    #[test]
    fn a_marker_of_this_environment_and_phase_is_read() {
        let m = judge(&text("facts", "hlab", "mainbus-hlab-logs", "present"), Phase::Facts, "hlab", None).unwrap();
        assert_eq!(m, Marker { bucket: "mainbus-hlab-logs".into(), state: "present".into() });
        let d = judge(
            &text("delete", "hlab", "mainbus-hlab-logs", "deleted"),
            Phase::Delete,
            "hlab",
            Some("mainbus-hlab-logs"),
        );
        assert_eq!(d.unwrap().state, "deleted");
        assert!(judge(&text("delete", "hlab", "b", "absent"), Phase::Delete, "hlab", Some("b")).is_ok());
    }

    #[test]
    fn a_marker_that_is_not_the_one_asked_for_is_refused() {
        let ok = |p, e, b, s| text(p, e, b, s);
        let refused = |t: String, phase, bucket| judge(&t, phase, "hlab", bucket).unwrap_err();
        assert!(
            refused(ok("facts", "other", "b", "present"), Phase::Facts, None)
                .contains("names environment other, not hlab")
        );
        assert!(refused(ok("delete", "hlab", "b", "present"), Phase::Delete, Some("b")).contains("state present"));
        assert!(refused(ok("facts", "hlab", "b", "deleted"), Phase::Facts, None).contains("state deleted"));
        assert!(
            refused(ok("facts", "hlab", "b", "present"), Phase::Delete, Some("b"))
                .contains("is not the delete's marker")
        );
        assert!(
            refused(ok("delete", "hlab", "c", "deleted"), Phase::Delete, Some("b")).contains("names bucket c, not b")
        );
        assert!(refused(ok("facts", "hlab", "", "present"), Phase::Facts, None).contains("names no bucket"));
        assert!(refused(ok("facts", "hlab", "B u", "present"), Phase::Facts, None).contains("names no bucket"));
        assert!(refused("hello\n".into(), Phase::Facts, None).contains("is not a marker"));
        assert!(refused(format!("{HEADER}\nphase=facts\n"), Phase::Facts, None).contains("lacks"));
        // A field twice is no field: the first line must not be the one that wins.
        let twice = format!("{}environment=other\n", text("facts", "hlab", "b", "present"));
        assert!(refused(twice, Phase::Facts, None).contains("lacks"));
    }

    #[test]
    fn the_extra_var_is_json_and_the_directory_is_private_and_goes_away() {
        use std::os::unix::fs::PermissionsExt;
        let dir;
        {
            let m = Markers::new().unwrap();
            dir = m.dir.clone();
            assert_eq!(fs::metadata(&dir).unwrap().permissions().mode() & 0o777, 0o700);
            let extra = m.extra(Phase::Facts);
            assert_eq!(extra[0], "-e");
            assert!(
                extra[1].starts_with("{\"mainbus_purge_logs_marker\": \"") && extra[1].ends_with("/facts\"}"),
                "{extra:?}"
            );
            assert_ne!(m.path(Phase::Facts), m.path(Phase::Delete));
            let missing = m.read(Phase::Facts, "hlab", "environments/hlab/inventory", None);
            assert!(missing.is_err());
        }
        assert!(!dir.exists());
        assert_eq!(json_string("a\"b\\c\nd"), "\"a\\\"b\\\\c\\u000ad\"");
    }
}
