//! Which MainBus checkout the CLI runs: MAINBUS_ROOT if set (bin/mainbus
//! sets it to its own), else the one the current directory is in (a
//! worktree runs its own code), else the one the binary was built in
//! (mainbus cli-install links ~/.local/bin/mainbus to it). A current
//! directory in a MainBus checkout that has no CLI (an older branch) is
//! refused, never passed over for another checkout's code.

use std::path::{Path, PathBuf};

/// A MainBus checkout: bin/mainbus and this CLI's sources.
pub fn is_checkout(dir: &Path) -> bool {
    dir.join("bin/mainbus").is_file() && dir.join("cli/Cargo.toml").is_file()
}

/// What MAINBUS_ROOT may name: a checkout, or the copy of bin/mainbus and
/// the resolver a suite makes (tests/bin/under_test.py), which bin/mainbus
/// names when it starts the CLI there.
fn is_named_checkout(dir: &Path) -> bool {
    is_checkout(dir) || dir.join("bin/mainbus").is_file() && dir.join("scripts/mainbus_locate.py").is_file()
}

/// A MainBus checkout of any age: its Makefile and bin/mainbus, before
/// there was a CLI.
fn is_mainbus(dir: &Path) -> bool {
    dir.join("bin/mainbus").is_file() && (dir.join("Makefile").is_file() || dir.join("cli/Cargo.toml").is_file())
}

fn enclosing(start: &Path) -> Option<PathBuf> {
    start.ancestors().find(|d| is_checkout(d)).map(Path::to_path_buf)
}

/// The checkout, and a note for stderr when it is not the binary's own.
pub fn find(
    env_root: Option<PathBuf>,
    cwd: Option<PathBuf>,
    exe: Option<PathBuf>,
) -> Result<(PathBuf, Option<String>), String> {
    let own = exe.and_then(|e| e.canonicalize().ok()).and_then(|e| e.parent().and_then(enclosing));
    // An empty MAINBUS_ROOT is unset; a set one is made absolute, since
    // the frame and what it starts get it.
    if let Some(r) = env_root.filter(|r| !r.as_os_str().is_empty()) {
        let abs = r
            .canonicalize()
            .ok()
            .filter(|a| is_named_checkout(a))
            .ok_or_else(|| format!("MAINBUS_ROOT={} is no MainBus checkout (no bin/mainbus, cli/)", r.display()))?;
        return Ok((abs, None));
    }
    let cwd = cwd.and_then(|c| c.canonicalize().ok());
    if let Some(near) = cwd.as_deref().and_then(|c| c.ancestors().find(|d| is_mainbus(d)))
        && !is_checkout(near)
    {
        return Err(format!(
            "the current directory is in the MainBus checkout {}, which has no CLI (no cli/): \
             run its bin/mainbus there, or set MAINBUS_ROOT to say which checkout runs",
            near.display()
        ));
    }
    if let Some(here) = cwd.as_deref().and_then(enclosing) {
        let note = match &own {
            Some(o) if o != &here => Some(format!(
                "mainbus: running the checkout {} (the current directory's), not {} (this binary's)",
                here.display(),
                o.display()
            )),
            _ => None,
        };
        return Ok((here, note));
    }
    own.map(|o| (o, None)).ok_or_else(|| "no MainBus checkout: run mainbus inside one, or set MAINBUS_ROOT".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn checkout(dir: &Path) {
        fs::create_dir_all(dir.join("bin")).unwrap();
        fs::create_dir_all(dir.join("cli/target/release")).unwrap();
        fs::write(dir.join("Makefile"), "").unwrap();
        fs::write(dir.join("bin/mainbus"), "").unwrap();
        fs::write(dir.join("cli/Cargo.toml"), "").unwrap();
        fs::write(dir.join("cli/target/release/mainbus"), "").unwrap();
    }

    #[test]
    fn env_then_current_directory_then_the_binarys() {
        let base = std::env::temp_dir().join(format!("mainbus-cli-root-{}", std::process::id()));
        let (a, b) = (base.join("a"), base.join("b"));
        checkout(&a);
        checkout(&b);
        let a = a.canonicalize().unwrap();
        let b = b.canonicalize().unwrap();
        let exe = Some(a.join("cli/target/release/mainbus"));
        let elsewhere = Some(base.clone());

        assert_eq!(find(None, elsewhere.clone(), exe.clone()).unwrap(), (a.clone(), None));
        let (r, note) = find(None, Some(b.join("bin")), exe.clone()).unwrap();
        assert_eq!(r, b);
        assert!(note.unwrap().contains("not "));
        assert_eq!(find(Some(b.clone()), Some(a.clone()), exe.clone()).unwrap(), (b.clone(), None));
        assert!(find(Some(base.clone()), None, exe.clone()).is_err());
        assert!(find(None, elsewhere.clone(), None).is_err());
        // An empty MAINBUS_ROOT is unset; a relative one is made absolute.
        assert_eq!(find(Some(PathBuf::new()), elsewhere.clone(), exe.clone()).unwrap(), (a.clone(), None));
        let rel = PathBuf::from(format!("{}/../b", b.display()));
        assert_eq!(find(Some(rel), None, exe.clone()).unwrap().0, b);
        // A checkout without the CLI inside another one (a worktree of an
        // older branch): refused, not passed over for the outer checkout.
        let old = b.join("worktrees/old");
        fs::create_dir_all(old.join("bin")).unwrap();
        fs::write(old.join("Makefile"), "").unwrap();
        fs::write(old.join("bin/mainbus"), "").unwrap();
        assert!(find(None, Some(old.clone()), exe.clone()).unwrap_err().contains("has no CLI"));
        assert!(find(None, Some(old.join("bin")), exe).is_err());
        fs::remove_dir_all(&base).unwrap();
    }
}
