//! `mainbus --version`: the release of the checkout the CLI runs. Only at a
//! release tag, unchanged, is it that release; anything else says its commit,
//! so that a report from a development tree is not read as one from a release.

use std::path::Path;
use std::process::Command;

/// A program's stdout, trimmed; None when it fails or cannot start.
fn out(program: &str, args: &[&str], root: &Path) -> Option<String> {
    let o = Command::new(program).args(args).current_dir(root).output().ok()?;
    o.status.success().then(|| String::from_utf8_lossy(&o.stdout).trim().to_string())
}

pub fn text(root: &Path) -> Result<String, String> {
    let git = |args: &[&str]| out("git", args, root);
    // The top of a repository, not a copy unpacked inside another one.
    let own = git(&["rev-parse", "--show-toplevel"]).and_then(|t| Path::new(&t).canonicalize().ok());
    let commit = git(&["rev-parse", "--short=8", "HEAD"]).filter(|_| own == root.canonicalize().ok());
    let changed = if git(&["status", "--porcelain", "-uno"]).is_some_and(|s| !s.is_empty()) {
        ", with local changes"
    } else {
        ""
    };
    if commit.is_some()
        && let Some(tag) = git(&["describe", "--tags", "--exact-match", "--match", "v[0-9]*", "HEAD"])
    {
        return Ok(format!("mainbus {tag}{changed}\n"));
    }
    // The newest release file, by the one place that orders them.
    let bin = out("scripts/tools-bin.sh", &[], root).ok_or("no release file in releases/ of the checkout")?;
    let release = bin.rsplit('/').next().unwrap_or_default();
    Ok(match commit {
        Some(c) => format!("mainbus {release}, not a release: commit {c}{changed}\n"),
        None => format!("mainbus {release}, from a copy without its Git history\n"),
    })
}
