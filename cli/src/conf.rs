//! What the configuration file means: where each path is, which repository
//! an environment comes from, and the Git clones of the remotes. The config
//! file adds an environment's repository to the registry's
//! (~/.config/mainbus/repos, or MAINBUS_REPOS, scripts/mainbus_locate.py);
//! it overrides nothing: a name in both the config's repository and another
//! registered one is refused, by `mainbus conf env` and by the resolver.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use crate::config::{self, Config, Source};

/// An environment variable, read through a function so the tests can give
/// their own.
pub type Getenv<'a> = &'a dyn Fn(&str) -> Option<String>;

#[derive(Debug, Clone)]
pub struct Paths {
    /// The config file: MAINBUS_CONFIG, else
    /// $XDG_CONFIG_HOME/mainbus/config.toml, else ~/.config/mainbus/config.toml.
    pub config: PathBuf,
    /// The resolver's registry: ~/.config/mainbus/repos (it reads no XDG).
    pub registry: PathBuf,
    /// Environment repositories cloned from a remote:
    /// $XDG_DATA_HOME/mainbus/envs, else ~/.local/share/mainbus/envs. Not a
    /// cache: an environment's .secrets/ (its age key) lives in its checkout.
    pub env_clones: PathBuf,
}

impl Paths {
    pub fn new(get: Getenv) -> Result<Paths, String> {
        let home = PathBuf::from(get("HOME").filter(|h| !h.is_empty()).ok_or("HOME is not set")?);
        let xdg = |var: &str, default: &str| match get(var).filter(|v| v.starts_with('/')) {
            Some(v) => PathBuf::from(v).join("mainbus"),
            None => home.join(default).join("mainbus"),
        };
        let config = match get("MAINBUS_CONFIG").filter(|v| !v.is_empty()) {
            Some(c) => PathBuf::from(c),
            None => xdg("XDG_CONFIG_HOME", ".config").join("config.toml"),
        };
        Ok(Paths {
            config,
            registry: home.join(".config/mainbus/repos"),
            env_clones: xdg("XDG_DATA_HOME", ".local/share").join("envs"),
        })
    }
}

/// The config file, or an empty one when there is none.
pub fn load(paths: &Paths) -> Result<Config, String> {
    match fs::read_to_string(&paths.config) {
        Ok(text) => config::parse(&text).map_err(|e| format!("{}: {e}", paths.config.display())),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Config::default()),
        Err(e) => Err(format!("{}: {e}", paths.config.display())),
    }
}

/// Written whole, through a file beside it renamed over it. A symlinked
/// config (a dotfiles checkout) is written where the link points, so the
/// link stays a link.
pub fn save(paths: &Paths, cfg: &Config) -> Result<(), String> {
    let file = match fs::symlink_metadata(&paths.config) {
        Ok(m) if m.file_type().is_symlink() => fs::canonicalize(&paths.config)
            .map_err(|e| format!("{}: a symlink whose target does not resolve ({e})", paths.config.display()))?,
        _ => paths.config.clone(),
    };
    let dir = file.parent().ok_or("the config file has no directory")?;
    fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    let tmp = file.with_extension("toml.new");
    fs::write(&tmp, config::render(cfg)).map_err(|e| format!("{}: {e}", tmp.display()))?;
    fs::rename(&tmp, &file).map_err(|e| format!("{}: {e}", file.display()))
}

fn expand(home: Option<&str>, p: &str) -> PathBuf {
    match (p.strip_prefix("~/"), home) {
        (Some(rest), Some(h)) => Path::new(h).join(rest),
        _ => PathBuf::from(p),
    }
}

/// The registered repositories as the resolver reads them, and from where.
pub fn registry(paths: &Paths, get: Getenv) -> (Vec<PathBuf>, String) {
    let home = get("HOME");
    if let Some(v) = get("MAINBUS_REPOS") {
        let repos = v.split(':').filter(|e| !e.trim().is_empty()).map(|e| expand(home.as_deref(), e.trim())).collect();
        return (repos, "MAINBUS_REPOS".into());
    }
    let text = fs::read_to_string(&paths.registry).unwrap_or_default();
    let repos = text
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty() && !l.starts_with('#'))
        .map(|l| expand(home.as_deref(), l))
        .collect();
    (repos, paths.registry.display().to_string())
}

/// An environment's file in a repository, as the resolver finds it.
pub fn env_file(repo: &Path, name: &str) -> PathBuf {
    repo.join("environments").join(name).join("inventory/environment.yml")
}

/// The environments of a repository, by their environment.yml.
pub fn env_names(repo: &Path) -> Vec<String> {
    let mut names: Vec<String> = fs::read_dir(repo.join("environments"))
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| env_file(repo, n).is_file())
        .collect();
    names.sort();
    names
}

/// A remote's clone directory under the clones: `<host>/<path>` of the URL,
/// without user, scheme and `.git` (`github.com/acme/env-hlab`).
/// One per remote, so two environments of one repository share it (two
/// clones would put each name in two repositories, which the resolver
/// refuses), and its basename is the repository's name, which the resolver
/// picks the operator's identities file by (~/.config/mainbus/identities/
/// <repo>.txt).
pub fn clone_subdir(url: &str) -> PathBuf {
    let (authority, path) = match url.split_once("://") {
        Some((_, rest)) => rest.split_at(rest.find('/').unwrap_or(rest.len())),
        // scp-like: user@host:path.
        None => url.split_once(':').unwrap_or(("", url)),
    };
    let host = authority.rsplit_once('@').map_or(authority, |(_, h)| h);
    let clean = |p: &str| -> String {
        let s: String =
            p.chars().map(|c| if c.is_ascii_alphanumeric() || "._-".contains(c) { c } else { '-' }).collect();
        s.trim_matches('-').to_string()
    };
    let path = path.trim_end_matches('/');
    let path = path.strip_suffix(".git").unwrap_or(path);
    std::iter::once(host)
        .chain(path.split('/'))
        .map(clean)
        .filter(|p| !p.is_empty() && !p.chars().all(|c| c == '.'))
        .collect()
}

pub fn env_repo_dir(paths: &Paths, source: &Source) -> PathBuf {
    match source {
        Source::Local(p) => p.clone(),
        Source::Remote { url, .. } => paths.env_clones.join(clone_subdir(url)),
    }
}

/// A path by its real path when it has one: two spellings of one
/// repository (a symlink) are one repository, as for the resolver.
fn real(p: &Path) -> PathBuf {
    fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf())
}

/// MAINBUS_REPOS for what the CLI runs, when the config file names an
/// environment: the registry's repositories, then the config's, once each
/// (by real path). None without an entry, so the resolver reads its
/// registry as before; and the warnings for stderr.
///
/// An entry whose repository lost its environment (moved, deleted, not
/// cloned yet on this workstation) stops a run of that environment, which
/// would otherwise find another repository than the operator set; `wanted`
/// is the environment the run names, if it names one. Any other run goes
/// on without that entry, with a warning, so a stale entry never blocks a
/// break-glass command of another environment.
pub fn mainbus_repos(
    cfg: &Config,
    paths: &Paths,
    get: Getenv,
    wanted: Option<&str>,
) -> Result<(Option<String>, Vec<String>), String> {
    if cfg.envs.is_empty() {
        return Ok((None, Vec::new()));
    }
    let (mut repos, _) = registry(paths, get);
    let mut warnings = Vec::new();
    for (name, source) in &cfg.envs {
        let dir = env_repo_dir(paths, source);
        if !env_file(&dir, name).is_file() {
            let msg = format!(
                "environment {name}: the config file names {}, which has no environments/{name}/ \
                 (mainbus conf env {name} <dir | remote [ref]> again, or mainbus conf unset env {name})",
                dir.display()
            );
            if wanted == Some(name.as_str()) {
                return Err(msg);
            }
            warnings.push(format!("mainbus: {msg}; left out of this run"));
            continue;
        }
        repos.push(dir);
    }
    let mut seen = BTreeSet::new();
    repos.retain(|r| seen.insert(real(r)));
    for r in &repos {
        config::check_no_colon(&r.to_string_lossy())?;
    }
    Ok((Some(repos.iter().map(|r| r.to_string_lossy()).collect::<Vec<_>>().join(":")), warnings))
}

/// Every repository the resolver would see with this config: the
/// registry's, then the config's.
fn all_repos(cfg: &Config, paths: &Paths, get: Getenv) -> Vec<PathBuf> {
    let (mut repos, _) = registry(paths, get);
    repos.extend(cfg.envs.values().map(|source| env_repo_dir(paths, source)));
    repos
}

/// The names in more than one repository (by real path), each with them.
fn duplicates(repos: &[PathBuf]) -> BTreeMap<String, Vec<PathBuf>> {
    let mut by_name: BTreeMap<String, Vec<PathBuf>> = BTreeMap::new();
    for repo in repos {
        for name in env_names(repo) {
            let v = by_name.entry(name).or_default();
            if !v.iter().any(|r| real(r) == real(repo)) {
                v.push(repo.clone());
            }
        }
    }
    by_name.retain(|_, v| v.len() > 1);
    by_name
}

fn git(dir: Option<&Path>, args: &[&str]) -> Result<String, String> {
    let mut c = Command::new("git");
    if let Some(d) = dir {
        c.arg("-C").arg(d);
    }
    let out = c.args(args).output().map_err(|e| format!("git: {e}"))?;
    if !out.status.success() {
        return Err(format!("git {}: {}", args.join(" "), String::from_utf8_lossy(&out.stderr).trim()));
    }
    Ok(String::from_utf8_lossy(&out.stdout).trim().to_string())
}

/// Refuses a dir that is not a clone of url (its origin), so a run never
/// uses an environment from another remote than the config file names.
fn check_origin(dir: &Path, url: &str) -> Result<(), String> {
    let origin = git(Some(dir), &["remote", "get-url", "origin"])?;
    if origin != url {
        return Err(format!(
            "{} is a clone of {}, not {}: move it away first",
            dir.display(),
            config::redact(&origin),
            config::redact(url)
        ));
    }
    Ok(())
}

/// Clones url into dir when dir is missing; refuses a dir that is a clone
/// of another remote. True when it cloned.
fn clone_if_missing(dir: &Path, url: &str) -> Result<bool, String> {
    if dir.exists() {
        check_origin(dir, url)?;
        return Ok(false);
    }
    if let Some(parent) = dir.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("{}: {e}", parent.display()))?;
    }
    git(None, &["clone", "--quiet", "--", url, &dir.to_string_lossy()])?;
    Ok(true)
}

/// What a clone's HEAD is on: its branch, else the short commit.
fn head_of(dir: &Path) -> Result<String, String> {
    match git(Some(dir), &["symbolic-ref", "--short", "-q", "HEAD"]) {
        Ok(b) if !b.is_empty() => Ok(b),
        _ => git(Some(dir), &["rev-parse", "--short", "HEAD"]),
    }
}

/// Whether a clone's HEAD is on r: its branch is r, or it is at r's commit.
fn on_ref(dir: &Path, r: &str) -> Result<bool, String> {
    if head_of(dir)? == r {
        return Ok(true);
    }
    let head = git(Some(dir), &["rev-parse", "HEAD"])?;
    Ok(git(Some(dir), &["rev-parse", "--verify", "--quiet", &format!("{r}^{{commit}}")]).is_ok_and(|c| c == head))
}

/// An environment repository cloned once, on its ref (a branch is checked
/// out as a branch: the operator commits there). Never moved afterwards:
/// it is the operator's working checkout, with its .secrets/, so a clone
/// that is on another ref is refused, not moved. A fresh clone whose
/// checkout fails is removed. True when it cloned.
fn clone_env_once(dir: &Path, url: &str, git_ref: Option<&str>) -> Result<bool, String> {
    let fresh = clone_if_missing(dir, url)?;
    let Some(r) = git_ref else { return Ok(fresh) };
    if fresh {
        if let Err(e) = git(Some(dir), &["checkout", "--quiet", r]) {
            let _ = fs::remove_dir_all(dir);
            return Err(format!("{e} (the new clone {} is removed)", dir.display()));
        }
    } else if !on_ref(dir, r)? {
        return Err(format!(
            "{} is on {}, not {r}: mainbus never moves an environment's checkout; \
             check out {r} there yourself (git -C {} checkout {r}) and run this again",
            dir.display(),
            head_of(dir)?,
            dir.display()
        ));
    }
    Ok(fresh)
}

/// A source as typed: a remote (with its ref) or a local directory, made
/// absolute against cwd and checked to exist.
fn typed_source(get: Getenv, cwd: &Path, src: &str, git_ref: Option<&str>) -> Result<Source, String> {
    config::check_source_text("source", src)?;
    if config::is_remote(src) {
        config::check_no_secret(src)?;
        if let Some(r) = git_ref {
            config::check_git_ref(r)?;
        }
        return Ok(Source::Remote { url: src.to_string(), git_ref: git_ref.map(String::from) });
    }
    if git_ref.is_some() {
        return Err(format!("{src} is a local directory, used as it is: no ref"));
    }
    let p = expand(get("HOME").as_deref(), src);
    let p = if p.is_absolute() { p } else { cwd.join(p) };
    let p = p.canonicalize().map_err(|e| format!("{src}: {e}"))?;
    if !p.is_dir() {
        return Err(format!("{src} is no directory"));
    }
    config::check_source_text("source", &p.to_string_lossy())?;
    Ok(Source::Local(p))
}

/// mainbus conf env <name> <src> [ref].
pub fn set_env(
    paths: &Paths,
    get: Getenv,
    cwd: &Path,
    name: &str,
    src: &str,
    git_ref: Option<&str>,
) -> Result<String, String> {
    if !config::valid_env_name(name) {
        return Err(format!("{name}: an environment name is ^[a-z][a-z0-9-]{{0,11}}$"));
    }
    let cfg = load(paths)?;
    let source = typed_source(get, cwd, src, git_ref)?;
    let dir = env_repo_dir(paths, &source);
    config::check_no_colon(&dir.to_string_lossy())?;
    let fresh = match &source {
        Source::Remote { url, git_ref } => clone_env_once(&dir, url, git_ref.as_deref())?,
        Source::Local(_) => false,
    };
    // Nothing is saved on a refusal, so a clone made for it goes too.
    let refuse = |msg: String| -> Result<String, String> {
        if fresh {
            let _ = fs::remove_dir_all(&dir);
        }
        Err(msg)
    };
    if !env_file(&dir, name).is_file() {
        return refuse(format!("{} has no environments/{name}/inventory/environment.yml", dir.display()));
    }
    // Every name of this repository must be in no other one the resolver
    // sees: a second copy of a registered repository would make each of its
    // environments a duplicate, not only this one.
    let mut next = cfg.clone();
    next.envs.insert(name.to_string(), source.clone());
    let clashes: Vec<String> = duplicates(&all_repos(&next, paths, get))
        .into_iter()
        .filter(|(_, rs)| rs.iter().any(|r| real(r) == real(&dir)))
        .map(|(n, rs)| {
            let others: Vec<String> =
                rs.iter().filter(|r| real(r) != real(&dir)).map(|r| r.display().to_string()).collect();
            format!("{n} (also in {})", others.join(", "))
        })
        .collect();
    if !clashes.is_empty() {
        return refuse(format!(
            "{} has environments that another repository the resolver reads has too: {}. \
             The resolver refuses a name in two repositories: use that repository (mainbus conf env {name} <it>), \
             or take it out of the registry",
            dir.display(),
            clashes.join("; ")
        ));
    }
    if let Err(e) = save(paths, &next) {
        return refuse(e);
    }
    Ok(format!("env {name}: {} ({})\n", dir.display(), paths.config.display()))
}

/// mainbus conf unset env <name>.
pub fn unset(paths: &Paths, env: &str) -> Result<String, String> {
    let mut cfg = load(paths)?;
    if cfg.envs.remove(env).is_none() {
        return Err(format!("env {env} is not in {}", paths.config.display()));
    }
    save(paths, &cfg)?;
    Ok(format!(
        "env {env}: removed from {}; the registry alone applies again (mainbus conf show)\n",
        paths.config.display()
    ))
}

/// mainbus conf show: every value in effect and where it came from.
pub fn show(paths: &Paths, get: Getenv, checkout: Option<&Path>) -> Result<String, String> {
    let cfg = load(paths)?;
    let mut s = format!(
        "config file  {} ({})\n",
        paths.config.display(),
        if paths.config.is_file() { "read" } else { "absent: only defaults" }
    );
    s.push_str(&format!(
        "checkout     {}\n",
        checkout.map(|c| c.display().to_string()).unwrap_or_else(|| "(none found)".into())
    ));
    let (registered, origin) = registry(paths, get);
    let dups = duplicates(&all_repos(&cfg, paths, get));
    let flag = |name: &str, from: &mut String| {
        if dups.contains_key(name) {
            from.push_str(", and in another repository: the resolver refuses a name in two repositories");
        }
    };
    let mut rows: Vec<(String, String, String)> = Vec::new();
    for (name, source) in &cfg.envs {
        let dir = env_repo_dir(paths, source);
        let mut from = match source {
            Source::Local(_) => "config file".to_string(),
            Source::Remote { url, git_ref } => format!(
                "config file: {url}{}, {}",
                git_ref.as_ref().map(|r| format!(" at {r}")).unwrap_or_default(),
                match head_of(&dir) {
                    Ok(h) if dir.exists() => format!("the clone on {h}"),
                    _ if dir.exists() => "the clone's HEAD unread".to_string(),
                    _ => "not cloned".to_string(),
                }
            ),
        };
        flag(name, &mut from);
        rows.push((name.clone(), dir.display().to_string(), from));
    }
    for repo in &registered {
        for name in env_names(repo) {
            if cfg.envs.get(&name).is_some_and(|src| real(&env_repo_dir(paths, src)) == real(repo)) {
                continue;
            }
            let mut from = format!("registry {origin}");
            flag(&name, &mut from);
            rows.push((name, repo.display().to_string(), from));
        }
    }
    rows.sort();
    if rows.is_empty() {
        s.push_str(&format!("env          (none: none in the config file, none in the registry {origin})\n"));
    }
    for (name, dir, from) in rows {
        s.push_str(&format!("env {name:<12} {dir} ({from})\n"));
    }
    Ok(s)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    struct Tmp(PathBuf);
    impl Tmp {
        fn new(name: &str) -> Tmp {
            let d = std::env::temp_dir().join(format!("mainbus-conf-{name}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&d);
            fs::create_dir_all(&d).unwrap();
            Tmp(d.canonicalize().unwrap())
        }
    }
    impl Drop for Tmp {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn vars(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect()
    }

    fn env_repo(dir: &Path, names: &[&str]) {
        for n in names {
            let f = env_file(dir, n);
            fs::create_dir_all(f.parent().unwrap()).unwrap();
            fs::write(f, "all: {}\n").unwrap();
        }
    }

    #[test]
    fn paths_follow_xdg_and_mainbus_config() {
        let v = vars(&[("HOME", "/h")]);
        let p = Paths::new(&|k| v.get(k).cloned()).unwrap();
        assert_eq!(p.config, PathBuf::from("/h/.config/mainbus/config.toml"));
        assert_eq!(p.registry, PathBuf::from("/h/.config/mainbus/repos"));
        assert_eq!(p.env_clones, PathBuf::from("/h/.local/share/mainbus/envs"));
        let v = vars(&[("HOME", "/h"), ("XDG_CONFIG_HOME", "/x"), ("XDG_DATA_HOME", "relative")]);
        let p = Paths::new(&|k| v.get(k).cloned()).unwrap();
        assert_eq!(p.config, PathBuf::from("/x/mainbus/config.toml"));
        // A relative XDG value is invalid by the spec: the default applies.
        assert_eq!(p.env_clones, PathBuf::from("/h/.local/share/mainbus/envs"));
        let v = vars(&[("HOME", "/h"), ("XDG_CONFIG_HOME", "/x"), ("MAINBUS_CONFIG", "/c.toml")]);
        assert_eq!(Paths::new(&|k| v.get(k).cloned()).unwrap().config, PathBuf::from("/c.toml"));
    }

    #[test]
    fn an_environment_resolves_from_the_config_file_else_the_registry() {
        let t = Tmp::new("envs");
        let home = t.0.join("home");
        let (reg_repo, conf_repo) = (t.0.join("env-local"), t.0.join("env-hlab"));
        env_repo(&reg_repo, &["local"]);
        env_repo(&conf_repo, &["hlab"]);
        fs::create_dir_all(home.join(".config/mainbus")).unwrap();
        fs::write(home.join(".config/mainbus/repos"), format!("# registry\n{}\n", reg_repo.display())).unwrap();
        let v = vars(&[("HOME", home.to_str().unwrap())]);
        let get = |k: &str| v.get(k).cloned();
        let paths = Paths::new(&get).unwrap();

        // No entry: MAINBUS_REPOS is not set, the resolver reads its registry.
        assert_eq!(mainbus_repos(&load(&paths).unwrap(), &paths, &get, None).unwrap(), (None, vec![]));
        let out = show(&paths, &get, None).unwrap();
        assert!(out.contains("absent: only defaults"), "{out}");
        assert!(out.contains(&format!("env local        {} (registry", reg_repo.display())), "{out}");

        // An entry: the registry's repositories, then the config's.
        set_env(&paths, &get, &t.0, "hlab", "env-hlab", None).unwrap();
        let cfg = load(&paths).unwrap();
        assert_eq!(cfg.envs["hlab"], Source::Local(conf_repo.clone()));
        assert_eq!(
            mainbus_repos(&cfg, &paths, &get, None).unwrap().0,
            Some(format!("{}:{}", reg_repo.display(), conf_repo.display()))
        );
        let out = show(&paths, &get, None).unwrap();
        assert!(out.contains(&format!("env hlab         {} (config file)", conf_repo.display())), "{out}");

        // MAINBUS_REPOS, when set, is the base instead of the file.
        let v2 = vars(&[("HOME", home.to_str().unwrap()), ("MAINBUS_REPOS", "")]);
        let get2 = |k: &str| v2.get(k).cloned();
        assert_eq!(mainbus_repos(&cfg, &paths, &get2, None).unwrap().0, Some(conf_repo.display().to_string()));

        // A name the repository does not have is refused, and nothing written.
        assert!(set_env(&paths, &get, &t.0, "pre", "env-hlab", None).unwrap_err().contains("no environments/pre"));
        assert!(set_env(&paths, &get, &t.0, "Bad", "env-hlab", None).is_err());
        assert!(set_env(&paths, &get, &t.0, "hlab", "env-hlab", Some("main")).is_err());
        assert_eq!(load(&paths).unwrap(), cfg);

        // The same name also in the registry: shown as the conflict it is.
        env_repo(&reg_repo, &["hlab"]);
        assert!(show(&paths, &get, None).unwrap().contains("refuses a name in two repositories"));
        fs::remove_dir_all(reg_repo.join("environments/hlab")).unwrap();

        // An entry whose repository lost the environment stops a run of
        // that environment; any other run goes on without it, warned.
        fs::remove_dir_all(conf_repo.join("environments/hlab")).unwrap();
        assert!(mainbus_repos(&cfg, &paths, &get, Some("hlab")).is_err());
        let (repos, warnings) = mainbus_repos(&cfg, &paths, &get, Some("local")).unwrap();
        assert_eq!(repos, Some(reg_repo.display().to_string()));
        assert!(warnings[0].contains("left out of this run"), "{warnings:?}");
        assert!(mainbus_repos(&cfg, &paths, &get, None).is_ok());
        unset(&paths, "hlab").unwrap();
        assert_eq!(mainbus_repos(&load(&paths).unwrap(), &paths, &get, None).unwrap(), (None, vec![]));
    }

    #[test]
    fn a_second_copy_of_a_registered_repository_is_refused() {
        let t = Tmp::new("copy");
        let home = t.0.join("home");
        let (a, b) = (t.0.join("a"), t.0.join("b"));
        env_repo(&a, &["pre", "prod"]);
        env_repo(&b, &["pre", "prod"]);
        fs::create_dir_all(home.join(".config/mainbus")).unwrap();
        fs::write(home.join(".config/mainbus/repos"), format!("{}\n", a.display())).unwrap();
        let v = vars(&[("HOME", home.to_str().unwrap())]);
        let get = |k: &str| v.get(k).cloned();
        let paths = Paths::new(&get).unwrap();
        // pre through b would make prod a duplicate too: refused, nothing written.
        let e = set_env(&paths, &get, &t.0, "pre", "b", None).unwrap_err();
        assert!(e.contains("pre (also in") && e.contains("prod (also in"), "{e}");
        assert!(!paths.config.exists());
        // The registered repository itself, through a symlink too, is fine.
        std::os::unix::fs::symlink(&a, t.0.join("a-link")).unwrap();
        set_env(&paths, &get, &t.0, "pre", "a", None).unwrap();
        // conf show flags every name of a repository that shares names,
        // not only the configured one.
        let mut cfg = load(&paths).unwrap();
        cfg.envs.insert("pre".into(), Source::Local(b.clone()));
        save(&paths, &cfg).unwrap();
        let out = show(&paths, &get, None).unwrap();
        let flagged = out.lines().filter(|l| l.contains("refuses a name in two repositories")).count();
        assert_eq!(flagged, 3, "{out}");
    }

    #[test]
    fn a_colon_in_a_repository_path_is_refused() {
        let t = Tmp::new("colon");
        let repo = t.0.join("env:hlab");
        env_repo(&repo, &["hlab"]);
        let v = vars(&[("HOME", t.0.join("home").to_str().unwrap())]);
        let get = |k: &str| v.get(k).cloned();
        let paths = Paths::new(&get).unwrap();
        assert!(set_env(&paths, &get, &t.0, "hlab", "./env:hlab", None).unwrap_err().contains("colon-separated"));
        let mut cfg = Config::default();
        cfg.envs.insert("hlab".into(), Source::Local(repo));
        assert!(mainbus_repos(&cfg, &paths, &get, None).unwrap_err().contains("colon-separated"));
    }

    #[test]
    fn a_symlinked_config_stays_a_link() {
        let t = Tmp::new("link");
        let real_file = t.0.join("dot/config.toml");
        fs::create_dir_all(real_file.parent().unwrap()).unwrap();
        fs::write(&real_file, "").unwrap();
        let link = t.0.join("config.toml");
        std::os::unix::fs::symlink(&real_file, &link).unwrap();
        let v = vars(&[("HOME", t.0.to_str().unwrap()), ("MAINBUS_CONFIG", link.to_str().unwrap())]);
        let paths = Paths::new(&|k| v.get(k).cloned()).unwrap();
        let mut cfg = Config::default();
        cfg.envs.insert("hlab".into(), Source::Local("/x".into()));
        save(&paths, &cfg).unwrap();
        assert!(fs::symlink_metadata(&link).unwrap().file_type().is_symlink());
        assert_eq!(load(&paths).unwrap(), cfg);
        assert!(fs::read_to_string(&real_file).unwrap().contains("[env.hlab]"));
    }

    fn sh(dir: &Path, script: &str) {
        let ok = Command::new("sh").arg("-ec").arg(script).current_dir(dir).status().unwrap().success();
        assert!(ok, "{script}");
    }

    #[test]
    fn clone_directories_are_one_per_remote_named_as_the_repository() {
        let p = |u: &str| clone_subdir(u).display().to_string();
        assert_eq!(p("git@github.com:acme/env-hlab.git"), "github.com/acme/env-hlab");
        assert_eq!(p("https://github.com/hardstaq/x/"), "github.com/hardstaq/x");
        assert_eq!(p("ssh://git@host:2222/org/repo.git"), "host-2222/org/repo");
        assert_eq!(p("file:///srv/git/../env"), "srv/git/env");
        assert_eq!(p("h:x"), "h/x");
    }

    #[test]
    fn an_environment_clone_is_never_moved_and_never_left_half_made() {
        let t = Tmp::new("envclone");
        let up = t.0.join("upstream");
        fs::create_dir_all(&up).unwrap();
        sh(
            &up,
            "git init -q -b main . && mkdir -p environments/hlab/inventory && \
             echo 'all: {}' > environments/hlab/inventory/environment.yml && \
             git add . && git -c user.name=t -c user.email=t@t commit -qm one && git branch other",
        );
        let v = vars(&[("HOME", t.0.join("home").to_str().unwrap())]);
        let get = |k: &str| v.get(k).cloned();
        let paths = Paths::new(&get).unwrap();
        let remote = format!("file://{}", up.display());
        let dir = paths.env_clones.join(clone_subdir(&remote));
        assert_eq!(dir.file_name().unwrap(), "upstream");
        // A ref that does not check out: the clone is removed, nothing saved.
        assert!(set_env(&paths, &get, &t.0, "hlab", &remote, Some("nope")).unwrap_err().contains("removed"));
        assert!(!dir.exists() && !paths.config.exists());
        set_env(&paths, &get, &t.0, "hlab", &remote, Some("main")).unwrap();
        // Another ref on the existing clone: refused, the clone not moved.
        let e = set_env(&paths, &get, &t.0, "hlab", &remote, Some("other")).unwrap_err();
        assert!(e.contains("is on main, not other"), "{e}");
        assert_eq!(
            load(&paths).unwrap().envs["hlab"],
            Source::Remote { url: remote.clone(), git_ref: Some("main".into()) }
        );
        // A clone of another remote is never reused.
        assert!(check_origin(&dir, "file:///elsewhere").unwrap_err().contains("is a clone of"));
        assert!(check_origin(&dir, &remote).is_ok());
        // conf show says where the clone is, not only what the file says.
        sh(&dir, "git checkout -q other");
        assert!(show(&paths, &get, None).unwrap().contains("at main, the clone on other"));
    }

    #[test]
    fn typed_source_rejects_control_chars_and_leading_dash_git_args() {
        let t = Tmp::new("validate");
        let v = vars(&[("HOME", t.0.join("home").to_str().unwrap())]);
        let get = |k: &str| v.get(k).cloned();
        let paths = Paths::new(&get).unwrap();
        let remote = "https://example.org/acme/env-hlab.git";
        // Control characters in source or ref are refused before anything runs or writes.
        for bad_src in ["dir\n[env.x]", "dir\rx", "dir\0x", "https://github.com/a/b\nref = \"x\""] {
            assert!(set_env(&paths, &get, &t.0, "hlab", bad_src, None).unwrap_err().contains("control characters"));
        }
        // Empty, control-char, or leading-dash refs are refused on remotes.
        for (bad_ref, why) in [
            ("", "must not be empty"),
            ("--detach", "must not start with '-'"),
            ("-b", "must not start with '-'"),
            ("main\n[env.x]", "control characters"),
            ("main\r", "control characters"),
            ("main\0", "control characters"),
        ] {
            let e = set_env(&paths, &get, &t.0, "hlab", remote, Some(bad_ref)).unwrap_err();
            assert!(e.contains(why), "{bad_ref:?}: {e}");
        }
        // A leading-dash scp-like string is never taken as a Git remote.
        assert!(!config::is_remote("--upload-pack=cmd:x"));
        let e = set_env(&paths, &get, &t.0, "hlab", "--upload-pack=cmd:x", None).unwrap_err();
        assert!(!e.contains("git clone"), "{e}");
        assert!(!paths.config.exists());
    }
}
