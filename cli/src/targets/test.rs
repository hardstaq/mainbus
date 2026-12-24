//! `mainbus test`: every suite of tests/suites.toml, in its order, one at a
//! time, stopping at the first failure. While iterating, `--suite a,b`
//! runs only those (in the file's order) and says so: the full run is
//! still required before the final commit, and CI and release-tag run only
//! the full one (tests/README.md). `--jobs N` runs N suites at a time
//! instead, the longest first, each suite's output printed whole when it
//! ends; after a failure no new suite starts and the run fails. `--suite
//! list` (or test-list) prints the suites and runs nothing.

use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::thread::sleep;
use std::time::Duration;

use super::suites::{self, Suite};
use super::{Ctx, Exit, Step, TEST_AWS_INVENTORY, TEST_HCLOUD_INVENTORY, TEST_INVENTORY, code, refuse};
use crate::shell_quote;

/// Each suite, its time, what it covers and its paths.
pub fn list(suites: &[Suite]) -> String {
    let mut s = format!("{:<18} {:>6}  {}\n", "SUITE", "TIME", "WHAT IT COVERS, THEN ITS PATHS");
    let mut total = 0;
    for x in suites {
        total += x.seconds;
        s.push_str(&format!("{:<18} {:>6}  {}\n{:27}{}\n", x.name, format!("~{}s", x.seconds), x.what, "", x.paths));
    }
    s.push_str(&format!(
        "{:<18} {:>6}  {}\n",
        "(all)",
        format!("~{total}s"),
        "the full mainbus test, one suite at a time"
    ));
    s.push_str("mainbus test --suite a,b runs those; the full mainbus test before the final commit.\n");
    s
}

/// The suite's commands as one sh -e script, from the checkout, with the
/// shell variables they name (tests/suites.toml).
fn script(ctx: &Ctx, s: &Suite) -> String {
    let exe = std::env::current_exe().map(|e| e.to_string_lossy().into_owned()).unwrap_or_else(|_| "mainbus".into());
    let mut out = format!(
        "TEST_INVENTORY={}\nTEST_HCLOUD_INVENTORY={}\nMAINBUS_ROOT={}\nMAINBUS={}\n",
        shell_quote(&TEST_INVENTORY.join(" ")),
        shell_quote(&TEST_HCLOUD_INVENTORY.join(" ")),
        shell_quote(&ctx.root.to_string_lossy()),
        shell_quote(&exe),
    );
    out.push_str(&format!("TEST_AWS_INVENTORY={}\n", shell_quote(&TEST_AWS_INVENTORY.join(" "))));
    for line in &s.run {
        out.push_str(line);
        out.push('\n');
    }
    out
}

/// What every suite gets: no journal line per Ansible module run on this
/// host (about 100,000 a day), an empty registry of environment
/// repositories and an empty config file (no suite reads the workstation's;
/// one that needs a registry or config names its own), the pinned tools of
/// the newest release.
fn command(ctx: &mut Ctx, s: &Suite) -> Command {
    let bin = ctx.mainbus_bin();
    let mut c = ctx.command("sh");
    c.arg("-ec").arg(script(ctx, s)).arg(format!("mainbus-test-{}", s.name));
    c.env("ANSIBLE_NO_TARGET_SYSLOG", "True")
        .env("MAINBUS_REPOS", "")
        .env("MAINBUS_CONFIG", "/dev/null")
        .env("MAINBUS_BIN", bin);
    c
}

pub fn test(ctx: &mut Ctx) -> Step {
    let all = suites::load(&ctx.root).or_else(refuse)?;
    let pick: Vec<String> =
        ctx.val("SUITE").unwrap_or("").split(',').filter(|s| !s.is_empty()).map(String::from).collect();
    let list_asked = pick.iter().any(|p| p == "list");
    if list_asked && pick.len() > 1 {
        return refuse("mainbus test: --suite list takes no other suite (mainbus test-list)");
    }
    for p in pick.iter().filter(|p| *p != "list") {
        if !all.iter().any(|s| &s.name == p) {
            return refuse(format!("mainbus test: no suite {p} (mainbus test-list lists them)"));
        }
    }
    let jobs = match ctx.val("JOBS") {
        None => None,
        Some(j) => match j.parse::<usize>() {
            Ok(n @ 1..=99) => Some(n),
            _ => return refuse(format!("mainbus test: --jobs {j} is not a number from 1 to 99")),
        },
    };
    if list_asked {
        print!("{}", list(&all));
        return Ok(());
    }
    ctx.deps_lint()?;
    let run: Vec<Suite> = all.into_iter().filter(|s| pick.is_empty() || pick.contains(&s.name)).collect();
    match jobs {
        Some(n) => parallel(ctx, run.clone(), n)?,
        None => {
            for s in &run {
                let c = command(ctx, s);
                if ctx.dry_run {
                    println!("{}", one_line(ctx, s));
                    continue;
                }
                println!("mainbus test: {}", s.name);
                if let Err(e) = ctx.run_quiet(c) {
                    eprintln!("mainbus test: suite {} failed (exit {}); no other suite runs", s.name, e.0);
                    return Err(e);
                }
            }
        }
    }
    if !pick.is_empty() {
        let names: Vec<&str> = run.iter().map(|s| s.name.as_str()).collect();
        println!(
            "mainbus test: only {} ran; the full mainbus test is still required before the final commit",
            names.join(" ")
        );
    }
    Ok(())
}

/// A suite under --dry-run: its name and what it runs.
fn one_line(_ctx: &Ctx, s: &Suite) -> String {
    format!("suite {}: {}", s.name, s.run.join(" && "))
}

/// A private directory for the suites' output while they run.
fn out_dir() -> Result<PathBuf, Exit> {
    let d = std::env::temp_dir().join(format!("mainbus-test-{}", std::process::id()));
    let _ = fs::remove_dir_all(&d);
    fs::DirBuilder::new().mode(0o700).create(&d).map_err(|e| {
        eprintln!("mainbus test: cannot make {}: {e}", d.display());
        Exit(1)
    })?;
    Ok(d)
}

/// n suites at a time, the longest first (the file's order between equal
/// times), each one's output, stdout and stderr together in a file of its
/// own, printed whole when it ends. A file, not a pipe: a process a suite
/// leaves behind cannot hold the run open.
fn parallel(ctx: &mut Ctx, mut run: Vec<Suite>, n: usize) -> Step {
    run.sort_by_key(|s| std::cmp::Reverse(s.seconds));
    if ctx.dry_run {
        println!("{n} at a time, the longest first:");
        for s in &run {
            println!("{}", one_line(ctx, s));
        }
        return Ok(());
    }
    let dir = out_dir()?;
    let mut queue = run.into_iter();
    let mut running: Vec<(Suite, Child, PathBuf)> = Vec::new();
    let mut failed: Vec<String> = Vec::new();
    loop {
        while failed.is_empty() && running.len() < n {
            let Some(s) = queue.next() else { break };
            let log = dir.join(format!("{}.log", s.name));
            let file = fs::File::create(&log).and_then(|f| f.try_clone().map(|g| (f, g)));
            let Ok((out, err)) = file else {
                eprintln!("mainbus test: cannot write {}", log.display());
                failed.push(s.name.clone());
                break;
            };
            let mut c = command(ctx, &s);
            c.stdin(Stdio::null()).stdout(out).stderr(err);
            match c.spawn() {
                Ok(child) => running.push((s, child, log)),
                Err(e) => {
                    eprintln!("mainbus test: cannot start suite {}: {e}", s.name);
                    failed.push(s.name.clone());
                }
            }
        }
        if running.is_empty() {
            break;
        }
        let mut i = 0;
        let mut ended = false;
        while i < running.len() {
            match running[i].1.try_wait() {
                Ok(Some(st)) => {
                    let (s, _, log) = running.remove(i);
                    println!("mainbus test: {}", s.name);
                    print!("{}", String::from_utf8_lossy(&fs::read(&log).unwrap_or_default()));
                    if !st.success() {
                        eprintln!("mainbus test: suite {} failed (exit {}); no new suite starts", s.name, code(st));
                        failed.push(s.name);
                    }
                    ended = true;
                }
                Ok(None) => i += 1,
                Err(e) => {
                    let (s, _, _) = running.remove(i);
                    eprintln!("mainbus test: suite {}: {e}", s.name);
                    failed.push(s.name);
                }
            }
        }
        if !ended {
            sleep(Duration::from_millis(100));
        }
    }
    let _ = fs::remove_dir_all(&dir);
    if failed.is_empty() {
        Ok(())
    } else {
        eprintln!("mainbus test: failed: {}", failed.join(" "));
        Err(Exit(1))
    }
}
