//! The documentation against the CLI, so they cannot drift (ADR-0043):
//! every `mainbus <command>` the
//! docs show in code (a `code span` or a fenced block) is a command of the
//! CLI, and every --flag it is shown with is one of that command's flags.
//! The Makefile is only a stub that says MainBus has no make targets and runs nothing; the
//! verbs of the frame are its commands. Part of mainbus test (rust-test).

use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;

use mainbus_cli::commands::{self, COMMANDS, Kind, Runs};
use mainbus_cli::run;
use mainbus_cli::targets::suites;

fn repo() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).parent().unwrap().to_path_buf()
}

fn read(path: &str) -> String {
    fs::read_to_string(repo().join(path)).unwrap_or_else(|e| panic!("{path}: {e}"))
}

/// The documents the operator follows that live with the code: the READMEs.
/// Not CHANGELOG.md and releases/: they record what was, make included.
/// The pages of the documentation site are not in this repository: with
/// MAINBUS_DOCS_SRC naming a directory of their Markdown sources, its pages
/// are read too.
fn documents() -> Vec<PathBuf> {
    let root = repo();
    let mut out = Vec::new();
    for f in [
        "README.md",
        "CONTRIBUTING.md",
        "examples/README.md",
        "layouts/README.md",
        "tests/README.md",
        "tests/hcloud_stub/README.md",
    ] {
        if root.join(f).is_file() {
            out.push(root.join(f));
        }
    }
    if let Some(dir) = docs_src() {
        let mut entries: Vec<_> = fs::read_dir(&dir)
            .unwrap_or_else(|e| panic!("MAINBUS_DOCS_SRC={}: {e}", dir.display()))
            .flatten()
            .map(|e| e.path())
            .collect();
        entries.sort();
        out.extend(entries.into_iter().filter(|p| p.extension().is_some_and(|x| x == "md")));
    }
    let mut platform: Vec<_> = fs::read_dir(root.join("platform")).unwrap().flatten().map(|e| e.path()).collect();
    platform.sort();
    for d in platform {
        if d.join("README.md").is_file() {
            out.push(d.join("README.md"));
        }
    }
    out
}

/// MAINBUS_DOCS_SRC, when it is set and not empty: the documentation's
/// Markdown sources, for the scan to read as well.
fn docs_src() -> Option<PathBuf> {
    std::env::var_os("MAINBUS_DOCS_SRC").filter(|d| !d.is_empty()).map(PathBuf::from)
}

/// The code of a Markdown text: each `code span` and each line of a fenced
/// block, a span that a line break splits joined again.
fn code(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut fenced = false;
    let mut prose = String::new();
    for line in text.lines() {
        if line.trim_start().starts_with("```") {
            fenced = !fenced;
            continue;
        }
        if fenced {
            out.push(line.split(" #").next().unwrap_or("").to_string());
        } else {
            prose.push_str(line);
            prose.push(' ');
        }
    }
    let mut parts = prose.split('`');
    parts.next();
    while let Some(span) = parts.next() {
        out.push(span.to_string());
        parts.next();
    }
    out
}

/// Each `mainbus <word> [args]` of a piece of code, not bin/mainbus's own
/// verb form (`bin/mainbus up hlab`), which the frame reads as it is: the
/// command and the words after it up to a shell operator.
fn invocations(code: &str) -> Vec<(String, Vec<String>)> {
    let words: Vec<&str> = code.split_whitespace().collect();
    let mut out = Vec::new();
    for (i, w) in words.iter().enumerate() {
        let w = w.trim_start_matches(['(', '"', '\'', '$']);
        if w != "mainbus" && w != "bin/mainbus" {
            continue;
        }
        let Some(cmd) = words.get(i + 1) else { continue };
        let cmd = cmd.trim_end_matches([',', '.', ';', ')', ':', '"', '\'']);
        let cmd = cmd.strip_suffix("'s").unwrap_or(cmd);
        if cmd.is_empty() || !cmd.chars().next().unwrap().is_ascii_lowercase() || cmd.contains('=') {
            continue;
        }
        let args: Vec<String> = words[i + 2..]
            .iter()
            .take_while(|a| !["|", "&&", "||", ";", "&", ">", "2>&1"].contains(a))
            .map(|a| a.trim_end_matches([',', '.', ';', ')', '"', '\'']).to_string())
            .collect();
        if w == "bin/mainbus" && args.first().is_some_and(|a| !a.starts_with('-')) {
            continue;
        }
        out.push((cmd.to_string(), args));
    }
    out
}

#[test]
fn every_documented_command_exists_with_its_flags() {
    let frame: BTreeSet<&str> = run::CHANGING.iter().chain(run::READING).copied().collect();
    let global = ["-e", "--env", "-n", "--dry-run", "-h", "--help"];
    let mut wrong = Vec::new();
    let mut seen = 0;
    for doc in documents() {
        let shown = doc.strip_prefix(repo()).unwrap_or(&doc).display().to_string();
        let text = fs::read_to_string(&doc).unwrap();
        for piece in code(&text) {
            for (cmd, args) in invocations(&piece) {
                // `mainbus run <verb>` is the frame's own entry, a verb of
                // it there; conf takes its own arguments.
                let Some(c) = commands::find(&cmd) else {
                    if cmd != "run" && !frame.contains(cmd.as_str()) {
                        wrong.push(format!("{shown}: `mainbus {cmd}` is no command of the CLI"));
                    }
                    continue;
                };
                seen += 1;
                if matches!(c.runs, Runs::Verb | Runs::Own) {
                    continue;
                }
                // A flag that takes a value takes the next word, which
                // may start with a dash only after `=` (the CLI refuses
                // `--args --json`).
                let mut words = args.iter();
                while let Some(a) = words.next() {
                    if !(a.starts_with("--") || a == "-e" || a == "-n") {
                        continue;
                    }
                    let (long, inline) = match a.split_once('=') {
                        Some((l, v)) => {
                            // A quoted value with spaces goes on to its closing quote.
                            if let Some(q) = v.chars().next().filter(|q| *q == '"' || *q == '\'')
                                && (v.len() == 1 || !v.ends_with(q))
                            {
                                for w in words.by_ref() {
                                    if w.ends_with(q) {
                                        break;
                                    }
                                }
                            }
                            (l, true)
                        }
                        None => (a.as_str(), false),
                    };
                    if global.contains(&long) || long == "--" {
                        if long == "-e" || long == "--env" {
                            words.next();
                        }
                        continue;
                    }
                    match c.flags.iter().find(|f| format!("--{}", f.long) == long) {
                        None => wrong.push(format!("{shown}: `mainbus {cmd}` has no flag {long}")),
                        Some(f) if f.kind != Kind::Yes && !inline => {
                            if words.next().is_some_and(|v| v.starts_with('-')) {
                                wrong.push(format!(
                                    "{shown}: `mainbus {cmd} {long}` takes a dash value only as {long}=..."
                                ));
                            }
                        }
                        Some(_) => {}
                    }
                }
            }
        }
    }
    assert!(seen > 200, "the documents show only {seen} mainbus commands: is the scan reading them?");
    wrong.sort();
    wrong.dedup();
    assert!(wrong.is_empty(), "documented commands the CLI does not have: {wrong:#?}");
}

#[test]
fn the_makefile_is_a_stub_that_runs_nothing() {
    let text = read("Makefile");
    let rules: Vec<&str> =
        text.lines().filter(|l| !l.starts_with('#') && !l.starts_with('\t') && l.contains(':')).collect();
    assert!(text.contains("MainBus has no make targets"), "the Makefile says MainBus has no make targets");
    assert!(!text.contains("$(MAINBUS)") && !text.contains("bin/mainbus' "), "the Makefile runs nothing: {rules:?}");
    for l in text.lines().filter(|l| l.starts_with('\t')) {
        assert!(
            l.trim_start().starts_with("@echo ") || l.trim() == "@exit 2",
            "a recipe line that does more than say so: {l}"
        );
    }
}

#[test]
fn the_frame_s_verbs_are_its_commands() {
    let frame: BTreeSet<&str> = COMMANDS.iter().filter(|c| c.runs == Runs::Frame).map(|c| c.name).collect();
    let verbs: BTreeSet<&str> = run::CHANGING.iter().chain(run::READING).copied().collect();
    // purge is `down --purge`; env is a verb with its arguments as given.
    let expected: BTreeSet<&str> = verbs.iter().copied().filter(|v| *v != "env").chain(["purge"]).collect();
    assert_eq!(frame, expected, "the frame's verbs and the Frame commands");
    assert!(COMMANDS.iter().any(|c| c.name == "env" && c.runs == Runs::Verb));
    let mut names: Vec<_> = COMMANDS.iter().map(|c| c.name).collect();
    names.sort();
    names.dedup();
    assert_eq!(names.len(), COMMANDS.len(), "a subcommand twice");
    for c in COMMANDS {
        let mut longs: Vec<_> = c.flags.iter().map(|f| f.long).collect();
        longs.sort();
        longs.dedup();
        assert_eq!(longs.len(), c.flags.len(), "{}: a flag twice", c.name);
        assert!(c.flags.iter().all(|f| f.long != "env" && f.long != "help" && f.long != "dry-run"), "{}", c.name);
    }
}

#[test]
fn the_launcher_starts_the_cli_with_its_arguments() {
    let bin = read("bin/mainbus");
    assert!(bin.contains("exec \"$bin\" \"$@\""), "bin/mainbus does not exec the CLI with its arguments");
    let code: String = bin.lines().filter(|l| !l.trim_start().starts_with('#')).collect::<Vec<_>>().join("\n");
    for w in ["flock", "9<", "kubectl", "sops", "Lease", "HCLOUD_TOKEN", "make "] {
        assert!(!code.contains(w), "bin/mainbus holds {w}: the frame's, not the launcher's");
    }
}

#[test]
fn the_suites_read() {
    let s = suites::load(&repo()).unwrap();
    assert!(s.iter().any(|x| x.name == "rust" && x.run == ["\"$MAINBUS\" rust-test"]));
}

#[test]
fn the_scan_finds_what_it_must() {
    let got = invocations("mainbus up -e hlab --force && bin/mainbus up hlab; bin/mainbus test --suite render");
    assert_eq!(
        got,
        [
            ("up".to_string(), vec!["-e".to_string(), "hlab".to_string(), "--force".to_string()]),
            ("test".to_string(), vec!["--suite".to_string(), "render".to_string()])
        ]
    );
    assert_eq!(
        code("a `mainbus up\n-e x` b\n```sh\nmainbus down -e x  # c\n```\n"),
        ["mainbus down -e x ", "mainbus up -e x"]
    );
}
