//! Stage prod (ADR-0027): the installation's stage and domain from
//! environment.yml, through the resolver, as group_vars/all.yml reads them
//! (a missing stage is prod). On prod a destructive verb always asks its
//! typed code, --force is ignored and said so, and maintain and rebuild
//! outside maintenance.window need a one-line reason (ADR-0032).

use super::{Run, Step, fail, lease::json_string};

/// The stage, and on prod the words every question about it starts with.
pub struct Stage {
    pub stage: String,
    pub production: String,
}

impl Run {
    /// Reads the stage and domain from the resolver. Any stage other than lab
    /// and pre is taken as prod so a typo in environment.yml never loosens the
    /// guard.
    pub fn read_stage(&self) -> Stage {
        let stage = self.loc.get("stage").to_string();
        let domain = match self.loc.get("domain") {
            "" => "no domain",
            d => d,
        };
        let production = match stage.as_str() {
            "lab" | "pre" => String::new(),
            "prod" => format!("PRODUCTION environment {} ({domain})", self.env),
            _ => format!("environment {} of stage '{stage}', taken as PRODUCTION", self.env),
        };
        Stage { stage, production }
    }

    /// On prod the code is always asked: --force is ignored,
    /// and said so. Clears force.
    pub fn prod_ignores_force(&self, st: &Stage, force: &mut bool) {
        if st.production.is_empty() {
            return;
        }
        if *force {
            self.say(format!(
                "mainbus {}: --force is ignored on {}: stage prod always asks the name and the code.",
                self.cmd, st.production
            ));
        }
        *force = false;
    }

    /// The question of a destructive verb: on prod it cannot be skipped;
    /// elsewhere --force skips it (cmd says how).
    pub fn confirm_destroy(&self, st: &Stage, headline: &str, cmd: &str) -> Step {
        self.confirm_code(headline, if st.production.is_empty() { cmd } else { "" })
    }
}

/// --reason TEXT as the preflight's extra variable: one line of printable
/// text, as JSON, so the preflight prints it and the log keeps it.
pub fn reason_extra(cmd: &str, text: &str) -> Step<String> {
    if text.chars().any(char::is_control) || text.chars().all(char::is_whitespace) {
        return fail(format!(
            "mainbus {cmd}: --reason needs one line of text: why this run goes outside the maintenance window."
        ));
    }
    Ok(format!("{{\"mainbus_maintenance_reason\":{}}}", json_string(text)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::run::{hcloud, locate};

    fn run_in(stage: &str) -> Run {
        let loc = locate::parse(&format!("locate_name=hlab\nlocate_stage={stage}\nlocate_domain=hlab.example.org\n"))
            .unwrap();
        Run {
            root: ".".into(),
            cmd: "down".to_string(),
            env: "hlab".to_string(),
            loc,
            env_dir: String::new(),
            inventory: String::new(),
            secrets_dir: String::new(),
            data_root: String::new(),
            provider: String::new(),
            argv: Vec::new(),
            resumed: true,
            locked: false,
            read_only: false,
            child_env: Vec::new(),
            lease: None,
            hcloud: hcloud::Tokens::default(),
        }
    }

    #[test]
    fn force_skips_the_questions_below_prod_and_never_on_prod() {
        // The callers ask only when force is false, and the name and the
        // code are asked together (confirm.rs): what skips one skips both.
        for (stage, skipped) in [("lab", true), ("pre", true), ("prod", false)] {
            let run = run_in(stage);
            let (st, mut force) = (run.read_stage(), true);
            run.prod_ignores_force(&st, &mut force);
            assert_eq!(force, skipped, "stage {stage}");
        }
        // On prod the headline names the environment the name must match.
        assert!(run_in("prod").read_stage().production.starts_with("PRODUCTION environment hlab ("));
    }

    #[test]
    fn unknown_stage_is_taken_as_prod() {
        for stage in ["lab", "pre"] {
            let run = run_in(stage);
            let st = run.read_stage();
            assert!(st.production.is_empty(), "stage {stage}: {}", st.production);
            let mut force = true;
            run.prod_ignores_force(&st, &mut force);
            assert!(force, "stage {stage}");
        }
        for stage in ["production", "Prod", "", "staging"] {
            let run = run_in(stage);
            let st = run.read_stage();
            assert!(st.production.contains("taken as PRODUCTION"), "stage {stage:?}: {}", st.production);
            let mut force = true;
            run.prod_ignores_force(&st, &mut force);
            assert!(!force, "stage {stage:?}");
        }
    }

    #[test]
    fn reasons() {
        assert_eq!(
            reason_extra("maintain", "CVE-2026-0001").unwrap(),
            r#"{"mainbus_maintenance_reason":"CVE-2026-0001"}"#
        );
        assert_eq!(
            reason_extra("rebuild", r#"disk "sdb" failing"#).unwrap(),
            r#"{"mainbus_maintenance_reason":"disk \"sdb\" failing"}"#
        );
        for bad in ["", "  ", "two\nlines", "a\tb", "bell\u{7}"] {
            assert!(reason_extra("maintain", bad).is_err(), "{bad:?}");
        }
    }
}
