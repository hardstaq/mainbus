//! The backups pages' HTML: the main part of each
//! page, which pages::content puts between the header and the footer. The
//! conventions of pages.rs: plain HTML, no JavaScript, every value escaped
//! with `esc` (text and attributes) or `url` (a link from the
//! configuration), labels, help and errors tied to their fields, links that
//! leave the UI in a new tab without opener or referrer.
//!
//! The overview reloads itself while something is pending, so it holds no
//! form, input or button; the form pages never reload.

use super::backups::{Action, Form, REFRESH};
use super::pages::{esc, url};
use crate::backups::model::{ARCHIVE_LAG, HEALTHY, QUOTA_KEYS};
use crate::backups::rules::{
    FORM, MAX_SIZE_GI, RESTORE_CLASSES, archive, datetime_local, restorable, source_image, vm_disk_snapshot,
};
use crate::backups::{
    ClaimRow, DatabaseForm, FieldError, NightlyState, OBJECT_STORE, Outcome, Overview, RETENTION_MAX_DAYS,
    SNAPSHOT_QUOTA_KEY, UserInfo, Window, to_yaml,
};
use crate::clock::{age, rfc3339};
use crate::form::query_escape;
use serde_json::Value;

/// What the database form says without the Secret db-backup.
pub const NO_KEY: &str = "This namespace has no Secret db-backup, the key of its archive. Ask the operator for the \
                          backup key and keep it SOPS-encrypted in your repository (ADR-0045); until it exists you \
                          can preview a database but not create it.";

/// The words of a 401 from the API server.
pub const NOT_ACCEPTED: &str = "The Kubernetes API did not accept your sign-in. Sign in again; if it persists, \
                                this installation's API server does not trust the MainBus UI yet: contact support.";

/// A time and how long ago it was.
fn when(t: i64, now: i64) -> String {
    format!("{} ({} ago)", rfc3339(t), age(now - t))
}

/// A link to one of the backups pages: the namespace is a valid name, the
/// value escaped for the query and then for the attribute.
fn page_href(ns: &str, a: Action, key: &str, value: &str) -> String {
    let mut h = format!("/backups/{ns}/{}", a.segment());
    if !key.is_empty() {
        h.push_str(&format!("?{key}={}", query_escape(value)));
    }
    esc(&h)
}

/// A link that leaves the UI: a new tab, without opener and referrer.
fn tab_link(href: &str, text: &str) -> String {
    format!("<a href=\"{}\" target=\"_blank\" rel=\"noopener noreferrer\">{}</a>", url(href), esc(text))
}

/// Sentences that could not be read, as one alert.
fn alerts(errors: &[String]) -> String {
    if errors.is_empty() {
        return String::new();
    }
    let ps: String = errors.iter().map(|e| format!("\n  <p class=\"message\">{}</p>", esc(e))).collect();
    format!("\n<div class=\"alerts\" role=\"alert\">{ps}\n</div>")
}

/// A table in a block that scrolls sideways on a narrow screen.
fn table(head: &[&str], rows: &[String]) -> String {
    let th: String = head.iter().map(|h| format!("<th scope=\"col\">{h}</th>")).collect();
    let body: String = rows.iter().map(|r| format!("\n      <tr>{r}</tr>")).collect();
    format!(
        "\n  <div class=\"scroll\">\n  <table>\n    <thead><tr>{th}</tr></thead>\n    <tbody>{body}\n    </tbody>\n  \
         </table>\n  </div>"
    )
}

/// GET /backups.
pub fn list(me: Option<&UserInfo>, namespaces: &[String], errors: &[String]) -> String {
    let who = match me {
        Some(u) => {
            let display = if u.display != u.username { format!(" ({})", esc(&u.display)) } else { String::new() };
            let groups: Vec<String> = u
                .groups
                .iter()
                .filter(|g| !g.starts_with("system:"))
                .map(|g| format!("<code>{}</code>", esc(g)))
                .collect();
            let groups = if groups.is_empty() { String::new() } else { format!(", in {}", groups.join(", ")) };
            format!(
                "\n<p>Kubernetes knows you as <strong>{}</strong>{display}{groups}. These pages read and act with \
                 that account, as Headlamp and kubectl do: its rights and the namespaces' rules apply.</p>",
                esc(&u.username)
            )
        }
        None => String::new(),
    };
    let list = if namespaces.is_empty() {
        "\n  <p>You may not manage backups in any namespace.</p>".to_string()
    } else {
        let items: String =
            namespaces.iter().map(|n| format!("\n    <li><a href=\"/backups/{0}\">{0}</a></li>", esc(n))).collect();
        format!("\n  <ul class=\"namespaces\">{items}\n  </ul>")
    };
    format!(
        r#"
<h1>Backups</h1>
<p class="lead">Volume snapshots, databases and their archives in your customer namespaces: their state, a snapshot now, a new database, and restores into something new. Nothing existing is changed or deleted here.</p>{who}{errors}
<section class="panel" aria-labelledby="namespaces-heading">
  <h2 id="namespaces-heading">Your namespaces</h2>{list}
</section>
"#,
        errors = alerts(errors)
    )
}

fn nightly_cell(c: &ClaimRow, state: &NightlyState) -> String {
    let by_class = if *state == NightlyState::Read { "" } else { ", by its class" };
    match c.nightly_group {
        Some(true) => format!("In the nightly group{by_class}"),
        Some(false) => format!("Not in the nightly group{by_class}"),
        None => "Unknown: not a class of the platform".to_string(),
    }
}

fn last_nightly_cell(c: &ClaimRow, state: &NightlyState, now: i64) -> String {
    if *state != NightlyState::Read {
        return "Not shown here".to_string();
    }
    let mut s = match &c.last_nightly {
        Some(f) => {
            let size =
                f.size_bytes.map(|b| format!(", {}", crate::backups::quantity::fmt_bytes(b))).unwrap_or_default();
            format!("{}{size}", when(f.at, now))
        }
        None if c.nightly_group == Some(false) => "None: not in the group".to_string(),
        None => "None yet".to_string(),
    };
    if let Some(t) = c.last_any_at {
        s.push_str(&format!("<br><span class=\"help\">Latest backup of any kind: {}</span>", when(t, now)));
    }
    s
}

fn claims_section(ov: &Overview, now: i64) -> String {
    let ns = &ov.namespace;
    let note = match &ov.nightly {
        NightlyState::Read => String::new(),
        NightlyState::NotAllowed => "\n  <p class=\"help\">The MainBus UI may not read Longhorn's backups yet, so a \
                                     claim's nightly group is told by its class and its last nightly backup is not \
                                     shown here; the Customer backups dashboard shows it.</p>"
            .to_string(),
        NightlyState::Failed(m) => format!("\n  <p class=\"message\" role=\"alert\">{}</p>", esc(m)),
    };
    let body = if ov.claims.is_empty() {
        "\n  <p>No claim in this namespace.</p>".to_string()
    } else {
        let rows: Vec<String> = ov
            .claims
            .iter()
            .map(|c| {
                let act = if ov.may.snapshot && c.phase == "Bound" {
                    format!("<a href=\"{}\">Snapshot now</a>", page_href(ns, Action::Snapshot, "claim", &c.name))
                } else {
                    String::new()
                };
                format!(
                    "<td><code>{}</code></td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{act}</td>",
                    esc(&c.name),
                    esc(&c.size),
                    esc(&c.storage_class),
                    esc(&c.phase),
                    nightly_cell(c, &ov.nightly),
                    last_nightly_cell(c, &ov.nightly, now)
                )
            })
            .collect();
        table(
            &[
                "Claim",
                "Size",
                "Class",
                "State",
                "Nightly backups",
                "Last nightly backup",
                "<span class=\"visually-hidden\">Action</span>",
            ],
            &rows,
        )
    };
    format!(
        r#"
<section class="panel" aria-labelledby="claims-heading">
  <h2 id="claims-heading">Claims</h2>
  <p class="help">The class longhorn is backed up off-site every night; longhorn-nobackup and longhorn-migratable are not.</p>{note}{body}
</section>"#
    )
}

fn snapshots_section(ov: &Overview, now: i64) -> String {
    let ns = &ov.namespace;
    let count = match ov.quota.as_ref().and_then(|q| q.hard.get(SNAPSHOT_QUOTA_KEY)) {
        Some(hard) => {
            let used = ov.quota.as_ref().and_then(|q| q.used.get(SNAPSHOT_QUOTA_KEY)).cloned().unwrap_or_default();
            format!(
                " This namespace may keep {} of them; it has {}.",
                esc(hard),
                esc(if used.is_empty() { "0" } else { &used })
            )
        }
        None => String::new(),
    };
    let body = if ov.snapshots.is_empty() {
        "\n  <p>No volume snapshot in this namespace.</p>".to_string()
    } else {
        let rows: Vec<String> = ov
            .snapshots
            .iter()
            .map(|s| {
                let state = match (&s.error, s.ready) {
                    (Some(e), _) => format!("Failed<p class=\"message\">{}</p>", esc(e)),
                    (None, true) => "Ready".to_string(),
                    (None, false) => "In progress".to_string(),
                };
                let act = if s.ready && ov.may.restore_claim && vm_disk_snapshot(ov, s) {
                    "A virtual machine's disk: restore it with KubeVirt".to_string()
                } else if s.ready && ov.may.restore_claim {
                    format!(
                        "<a href=\"{}\">Restore into a new claim</a>",
                        page_href(ns, Action::RestoreClaim, "snapshot", &s.name)
                    )
                } else {
                    String::new()
                };
                format!(
                    "<td><code>{}</code></td><td><code>{}</code></td><td>{state}</td><td>{}</td><td>{}</td><td>{act}</td>",
                    esc(&s.name),
                    esc(&s.source_claim),
                    esc(&s.restore_size),
                    s.created_at.map(|t| when(t, now)).unwrap_or_default()
                )
            })
            .collect();
        table(
            &["Snapshot", "Of the claim", "State", "Size", "Taken", "<span class=\"visually-hidden\">Action</span>"],
            &rows,
        )
    };
    format!(
        r#"
<section class="panel" aria-labelledby="snapshots-heading">
  <h2 id="snapshots-heading">Volume snapshots</h2>
  <p class="help">Each one is an off-site Longhorn backup of the claim at the time it was taken, kept until it is deleted (with kubectl or Headlamp).{count}</p>{body}
</section>"#
    )
}

/// A recovery window in words, as a sentence's start (capital) or inside
/// one.
fn window_words(w: Option<Window>, now: i64, capital: bool) -> String {
    let (none, from) = if capital { ("None", "From") } else { ("none", "from") };
    match w {
        None => format!("{none} yet: the archive holds no base backup of it"),
        Some(w) if w.until_now => {
            format!("{from} {} to about {}, moving on while archiving works", rfc3339(w.first), rfc3339(w.end(now)))
        }
        Some(w) => format!("{from} {} to about {}", rfc3339(w.first), rfc3339(w.end(now))),
    }
}

fn window_text(w: Option<Window>, now: i64) -> String {
    window_words(w, now, true)
}

fn pitr_link(ov: &Overview, store: &str, server: &str, w: Option<Window>) -> String {
    if w.is_none() || store.is_empty() || !ov.may.restore_database {
        return String::new();
    }
    format!(
        "<a href=\"{}\">Restore to a point in time</a>",
        page_href(&ov.namespace, Action::RestoreDatabase, "source", &format!("{store}/{server}"))
    )
}

fn databases_section(ov: &Overview, now: i64) -> String {
    let mut s = String::new();
    for st in &ov.stores {
        s.push_str(&format!(
            "\n  <p>Archive <code>{}</code>: retention {}, at <code>{}</code>.</p>",
            esc(&st.name),
            esc(if st.retention.is_empty() { "not set" } else { &st.retention }),
            esc(&st.destination)
        ));
    }
    if ov.key_present == Some(false) {
        s.push_str(&format!("\n  <p class=\"notice\" role=\"status\">{NO_KEY}</p>"));
    }
    if ov.databases.is_empty() {
        s.push_str("\n  <p>No database in this namespace.</p>");
    }
    for d in &ov.databases {
        let archiving = match &d.archiving {
            Some(c) => {
                let since = c.since.map(|t| format!(", since {}", when(t, now))).unwrap_or_default();
                let message = if c.message.is_empty() {
                    String::new()
                } else {
                    format!("<br><span class=\"message\">{}</span>", esc(&c.message))
                };
                let word = if c.status == "True" { "Working" } else { "Not working" };
                let why = if c.reason.is_empty() { &c.status } else { &c.reason };
                format!("{word} ({}){since}{message}", esc(why))
            }
            None if d.store.is_empty() => "None: this database does not archive".to_string(),
            None => "Not reported yet".to_string(),
        };
        let base = match &d.last_base_backup {
            Some(b) => {
                let t = b.stopped_at.or(b.started_at).map(|t| format!(", {}", when(t, now))).unwrap_or_default();
                format!("<code>{}</code>: {}{t}", esc(&b.name), esc(&b.phase))
            }
            None => "None yet".to_string(),
        };
        let schedules = if d.schedules.is_empty() {
            "None".to_string()
        } else {
            d.schedules.iter().map(|n| format!("<code>{}</code>", esc(n))).collect::<Vec<_>>().join(", ")
        };
        let archive = if d.store.is_empty() {
            "None".to_string()
        } else {
            format!("<code>{}</code>, as <code>{}</code>", esc(&d.store), esc(&d.server))
        };
        let state = if d.phase.is_empty() { "Not reported yet".to_string() } else { esc(&d.phase) };
        let moving = if d.phase != HEALTHY { " (in progress)" } else { "" };
        let link = pitr_link(ov, &d.store, &d.server, d.window);
        let link = if link.is_empty() { String::new() } else { format!("\n  <p>{link}</p>") };
        s.push_str(&format!(
            r#"
  <h3><code>{name}</code></h3>
  <dl class="facts">
    <dt>Instances</dt><dd>{ready} of {instances} ready</dd>
    <dt>State</dt><dd>{state}{moving}</dd>
    <dt>Storage</dt><dd>{size} per instance, class {class}</dd>
    <dt>WAL archiving</dt><dd>{archiving}</dd>
    <dt>Last base backup</dt><dd>{base}</dd>
    <dt>Daily base backup</dt><dd>{schedules}</dd>
    <dt>Archive</dt><dd>{archive}</dd>
    <dt>Recovery window</dt><dd>{window}</dd>
  </dl>{link}"#,
            name = esc(&d.name),
            ready = d.ready_instances,
            instances = d.instances,
            size = esc(&d.size),
            class = esc(&d.storage_class),
            window = window_text(d.window, now),
        ));
    }
    let create = if ov.may.create_database {
        format!("\n  <p><a href=\"{}\">Create a database</a></p>", page_href(&ov.namespace, Action::Database, "", ""))
    } else {
        String::new()
    };
    format!(
        r#"
<section class="panel" aria-labelledby="databases-heading">
  <h2 id="databases-heading">Databases</h2>
  <p class="help">PostgreSQL run by CloudNativePG. Each archives its WAL continuously and gets a daily base backup; it can be restored to any point of its recovery window, into a new database.</p>{s}{create}
</section>"#
    )
}

fn archives_section(ov: &Overview, now: i64) -> String {
    let gone: Vec<_> = ov.archives.iter().filter(|a| !a.running).collect();
    if gone.is_empty() {
        return String::new();
    }
    let rows: Vec<String> = gone
        .iter()
        .map(|a| {
            format!(
                "<td><code>{}</code></td><td><code>{}</code></td><td>{}</td><td>{}</td>",
                esc(&a.store),
                esc(&a.server),
                window_text(a.window, now),
                pitr_link(ov, &a.store, &a.server, a.window)
            )
        })
        .collect();
    format!(
        r#"
<section class="panel" aria-labelledby="archives-heading">
  <h2 id="archives-heading">Archives without a running database</h2>
  <p class="help">A deleted database's archive stays until its retention ends: it can still be restored into a new database, up to about its last base backup.</p>{}
</section>"#,
        table(&["Archive", "Database", "Recovery window", "<span class=\"visually-hidden\">Action</span>"], &rows)
    )
}

fn quota_section(ov: &Overview) -> String {
    let Some(q) = &ov.quota else {
        return String::new();
    };
    let rows: Vec<String> = QUOTA_KEYS
        .iter()
        .filter(|k| q.hard.contains_key(**k) || q.used.contains_key(**k))
        .map(|k| {
            let v = |m: &std::collections::BTreeMap<String, String>| esc(m.get(*k).map(String::as_str).unwrap_or(""));
            format!("<td><code>{}</code></td><td>{}</td><td>{}</td>", esc(k), v(&q.used), v(&q.hard))
        })
        .collect();
    if rows.is_empty() {
        return String::new();
    }
    format!(
        r#"
<section class="panel" aria-labelledby="quota-heading">
  <h2 id="quota-heading">Quota</h2>
  <p class="help">What the namespace's quota allows and what is in use. A database needs, per instance, its storage, 110m CPU and 576Mi memory requested and 768Mi memory limit; to raise the quota, contact support.</p>{}
</section>"#,
        table(&["Quota", "Used", "Allowed"], &rows)
    )
}

/// GET /backups/<ns>. With refresh it reloads itself, and holds no form,
/// no input and no button (the layout leaves the sign-out button out).
pub fn overview(
    ov: &Overview,
    now: i64,
    dashboard: Option<&str>,
    applied: &[(String, String)],
    refresh: u32,
) -> String {
    let ns = esc(&ov.namespace);
    let applied = if applied.is_empty() {
        String::new()
    } else {
        let names: Vec<String> = applied.iter().map(|(k, n)| format!("{} <code>{}</code>", esc(k), esc(n))).collect();
        format!("\n<p class=\"notice\" role=\"status\">Applied: {}. Its state is shown below.</p>", names.join(", "))
    };
    let pending = if refresh > 0 {
        format!(
            "\n<p class=\"notice\" role=\"status\">Something is still in progress. This page reloads every {REFRESH} \
             seconds until it is done.</p>"
        )
    } else {
        String::new()
    };
    let dashboard = match dashboard {
        Some(d) => format!(
            "\n<p>Backups over time, and the nightly backups of every claim: the {}.</p>",
            tab_link(d, "Customer backups dashboard")
        ),
        None => String::new(),
    };
    format!(
        r#"
<h1>Backups of {ns}</h1>
<p class="lead">The namespace's claims, volume snapshots, databases and archives, as your Kubernetes account sees them. Every action makes something new; nothing existing is changed or deleted.</p>{applied}{pending}{errors}{dashboard}
{claims}
{snapshots}
{databases}
{archives}
{quota}
<p><a href="/backups">All your namespaces</a></p>
"#,
        errors = alerts(&ov.errors),
        claims = claims_section(ov, now),
        snapshots = snapshots_section(ov, now),
        databases = databases_section(ov, now),
        archives = archives_section(ov, now),
        quota = quota_section(ov),
    )
}

/// aria-describedby (and aria-invalid) of a field, and its error.
fn described(name: &str, errors: &[FieldError]) -> (String, String) {
    let mine: Vec<String> = errors.iter().filter(|e| e.field == name).map(|e| esc(&e.message)).collect();
    if mine.is_empty() {
        (format!(" aria-describedby=\"{name}-help\""), String::new())
    } else {
        (
            format!(" aria-describedby=\"{name}-help {name}-error\" aria-invalid=\"true\""),
            format!("\n    <p id=\"{name}-error\" class=\"error\" role=\"alert\">{}</p>", mine.join(" ")),
        )
    }
}

/// An input with its label, help (trusted HTML) and error.
fn input(name: &str, label: &str, kind: &str, value: &str, extra: &str, help: &str, errors: &[FieldError]) -> String {
    let (attrs, error) = described(name, errors);
    format!(
        "\n    <label for=\"{name}\">{label}</label>\n    <input id=\"{name}\" name=\"{name}\" type=\"{kind}\" \
         value=\"{}\"{extra}{attrs}>\n    <p id=\"{name}-help\" class=\"help\">{help}</p>{error}",
        esc(value)
    )
}

/// A select of (value, text) options, value preselected.
fn select(
    name: &str,
    label: &str,
    value: &str,
    options: &[(String, String)],
    help: &str,
    errors: &[FieldError],
) -> String {
    let (attrs, error) = described(name, errors);
    let opts: String = options
        .iter()
        .map(|(v, t)| {
            let sel = if v == value { " selected" } else { "" };
            format!("\n      <option value=\"{}\"{sel}>{}</option>", esc(v), esc(t))
        })
        .collect();
    format!(
        "\n    <label for=\"{name}\">{label}</label>\n    <select id=\"{name}\" name=\"{name}\"{attrs}>{opts}\n    \
         </select>\n    <p id=\"{name}-help\" class=\"help\">{help}</p>{error}"
    )
}

fn instances_options() -> Vec<(String, String)> {
    vec![
        ("1".to_string(), "1: restarts during maintenance".to_string()),
        ("2".to_string(), "2: stays up during maintenance".to_string()),
        ("3".to_string(), "3".to_string()),
    ]
}

const NAME_EXTRA: &str = " required autocomplete=\"off\" spellcheck=\"false\"";

fn size_extra() -> String {
    format!(" required min=\"1\" max=\"{MAX_SIZE_GI}\" step=\"1\"")
}

/// What a quota key has left, for a help text; "" without a limit.
fn left(ov: &Overview, key: &str) -> String {
    let Some(q) = &ov.quota else {
        return String::new();
    };
    match (q.hard.get(key), q.used.get(key)) {
        (Some(h), Some(u)) => format!(" The namespace uses {} of its {} ({}).", esc(u), esc(h), esc(key)),
        (Some(h), None) => format!(" The namespace may request {} ({}).", esc(h), esc(key)),
        _ => String::new(),
    }
}

fn windows_text(ov: &Overview, now: i64) -> String {
    let parts: Vec<String> = ov
        .archives
        .iter()
        .filter(|a| a.window.is_some())
        .map(|a| format!("<code>{}</code>: {}", esc(&a.server), window_words(a.window, now, false)))
        .collect();
    if parts.is_empty() { String::new() } else { format!(" The archives hold: {}.", parts.join("; ")) }
}

/// The fields of a form, with its values and errors.
fn fields(f: &Form, errors: &[FieldError], ov: &Overview, now: i64) -> (String, String) {
    match f {
        Form::Snapshot(v) => {
            let claims: Vec<(String, String)> = ov
                .claims
                .iter()
                .filter(|c| c.phase == "Bound")
                .map(|c| (c.name.clone(), format!("{} ({}, {})", c.name, c.size, c.storage_class)))
                .collect();
            let intro = "A volume snapshot of a claim, now. It becomes an off-site Longhorn backup: the first one \
                         of a volume uploads all its data, later ones what changed. It lives until it is deleted \
                         (with kubectl or Headlamp) and counts against the namespace's snapshots.";
            let none = if claims.is_empty() {
                "\n    <p class=\"notice\">No claim of this namespace is bound to a volume yet.</p>"
            } else {
                ""
            };
            let fields = format!(
                "{none}{}{}",
                select(
                    "claim",
                    "Claim",
                    &v.claim,
                    &claims,
                    "Only a claim bound to a volume can be snapshotted.",
                    errors
                ),
                input(
                    "name",
                    "Name",
                    "text",
                    &v.name,
                    &format!("{NAME_EXTRA} maxlength=\"63\""),
                    "Lowercase letters, digits and hyphens, up to 63 characters; a name no snapshot of this \
                     namespace has.",
                    errors
                )
            );
            (intro.to_string(), fields)
        }
        Form::RestoreClaim(v) => {
            let snaps: Vec<(String, String)> = ov
                .snapshots
                .iter()
                .filter(|s| restorable(ov, s))
                .map(|s| (s.name.clone(), format!("{} (of {}, {})", s.name, s.source_claim, s.restore_size)))
                .collect();
            let classes: Vec<(String, String)> = RESTORE_CLASSES
                .iter()
                .map(|c| {
                    let what = if *c == "longhorn" { "backed up off-site every night" } else { "no nightly backups" };
                    (c.to_string(), format!("{c}: {what}"))
                })
                .collect();
            let intro = "A new claim with the data of a ready volume snapshot. Nothing existing changes: the claim \
                         the snapshot was taken of stays as it is.";
            let none = if snaps.is_empty() {
                "\n    <p class=\"notice\">No volume snapshot of this namespace is ready.</p>"
            } else {
                ""
            };
            let fields = format!(
                "{none}{}{}{}{}",
                select(
                    "snapshot",
                    "Volume snapshot",
                    &v.snapshot,
                    &snaps,
                    "Only a ready snapshot can be restored, and not a virtual machine's disk's (a block volume: \
                     KubeVirt restores those).",
                    errors
                ),
                input(
                    "name",
                    "Name of the new claim",
                    "text",
                    &v.name,
                    &format!("{NAME_EXTRA} maxlength=\"63\""),
                    "Lowercase letters, digits and hyphens, up to 63 characters; a name no claim of this namespace \
                     has.",
                    errors
                ),
                select(
                    "storage_class",
                    "Storage class",
                    &v.storage_class,
                    &classes,
                    "Whether the new claim is backed up every night.",
                    errors
                ),
                input(
                    "size",
                    "Size in GiB",
                    "number",
                    &v.size_gi,
                    &size_extra(),
                    &format!("At least the snapshot's size.{}", left(ov, "requests.storage")),
                    errors
                )
            );
            (intro.to_string(), fields)
        }
        Form::Database(v) => {
            let intro = "A PostgreSQL database run by CloudNativePG. It archives its WAL continuously and takes a \
                         daily base backup at 00:30 UTC, into this namespace's archive through the customer backup \
                         gateway.";
            let key = if DatabaseForm::apply_allowed(ov) {
                String::new()
            } else {
                format!("\n    <p class=\"notice\" role=\"status\">{NO_KEY}</p>")
            };
            let retention = if DatabaseForm::store_exists(ov) {
                let r = ov.stores.iter().find(|s| s.name == OBJECT_STORE).map(|s| s.retention.as_str()).unwrap_or("");
                format!(
                    "\n    <p class=\"help\">Archive retention: {} (the ObjectStore {OBJECT_STORE}'s; it applies to \
                     every database of this namespace).</p>",
                    esc(r)
                )
            } else {
                input(
                    "retention",
                    "Archive retention in days",
                    "number",
                    &v.retention_days,
                    &format!(" required min=\"1\" max=\"{RETENTION_MAX_DAYS}\" step=\"1\""),
                    &format!(
                        "1 to {RETENTION_MAX_DAYS} days, 7 recommended. This database brings the namespace's \
                         archive, the ObjectStore {OBJECT_STORE}; its retention applies to every database of this \
                         namespace."
                    ),
                    errors,
                )
            };
            let fields = format!(
                "{key}{}{}{}{retention}\n    <p class=\"help\">Each instance requests 100m CPU and 512Mi memory (limit \
                 512Mi), and its Barman sidecar 10m CPU and 64Mi memory (limit 256Mi).</p>",
                input(
                    "name",
                    "Name",
                    "text",
                    &v.name,
                    &format!("{NAME_EXTRA} maxlength=\"40\""),
                    "Lowercase letters, digits and hyphens, up to 40 characters, starting with a letter; a name no \
                     database or archive of this namespace has. Its daily backup is called &lt;name&gt;-daily.",
                    errors
                ),
                select(
                    "instances",
                    "Instances",
                    &v.instances,
                    &instances_options(),
                    "Two or three keep the database up while a node is maintained; one restarts then.",
                    errors
                ),
                input(
                    "size",
                    "Storage per instance in GiB",
                    "number",
                    &v.size_gi,
                    &size_extra(),
                    &format!("On longhorn-nobackup: the archive is the backup.{}", left(ov, "requests.storage")),
                    errors
                )
            );
            (intro.to_string(), fields)
        }
        Form::Pitr(v) => {
            let sources: Vec<(String, String)> = ov
                .archives
                .iter()
                .filter(|a| a.window.is_some())
                .map(|a| {
                    let running = if a.running { "" } else { ", deleted" };
                    (format!("{}/{}", a.store, a.server), format!("{} (archive {}{running})", a.server, a.store))
                })
                .collect();
            let intro = "A new database restored from an archive to a point in time. The database it comes from \
                         keeps running unchanged; the new one has its own name and its own archive.";
            let none = if sources.is_empty() {
                "\n    <p class=\"notice\">No archive of this namespace holds a point in time to restore to yet.</p>"
            } else {
                ""
            };
            let checked = if v.daily_backup { " checked" } else { "" };
            let (attrs, error) = described("daily_backup", errors);
            // Which PostgreSQL the new database runs: the source's while it
            // runs; a deleted database's cannot be told.
            let image = match archive(ov, &v.source) {
                Some(a) if a.running => format!(
                    " The new database runs the same PostgreSQL as <code>{}</code>: {}.",
                    esc(&a.server),
                    esc(&source_image(ov, a).describe())
                ),
                _ => " A deleted database's archive is restored with CloudNativePG's default PostgreSQL major \
                      version, the one every database these pages create runs. An archive written by another \
                      major version does not start with it: take the preview's YAML, add that version's imageName, \
                      and apply it with kubectl."
                    .to_string(),
            };
            let fields = format!(
                "{none}{}{}{}{}{}\n    <div class=\"check\"><input id=\"daily_backup\" name=\"daily_backup\" \
                 type=\"checkbox\" value=\"on\"{checked}{attrs}> <label for=\"daily_backup\">Back it up \
                 daily</label></div>\n    <p id=\"daily_backup-help\" class=\"help\">A daily base backup at 00:30 \
                 UTC, as for a new database. Without it the new database has no base backup of its own and the \
                 alert MainBusCustomerDatabaseBackupTooOld fires after 26 hours.</p>{error}",
                select(
                    "source",
                    "Restore from",
                    &v.source,
                    &sources,
                    &format!("The database's archive: a deleted database's too.{image}"),
                    errors
                ),
                input(
                    "name",
                    "Name of the new database",
                    "text",
                    &v.name,
                    &format!("{NAME_EXTRA} maxlength=\"40\""),
                    "Lowercase letters, digits and hyphens, up to 40 characters, starting with a letter; a name no \
                     database or archive of this namespace has.",
                    errors
                ),
                input(
                    "target_time",
                    "Point in time (UTC)",
                    "datetime-local",
                    &v.target_time,
                    " required step=\"1\"",
                    &format!(
                        "Read as UTC, for example {}. It must lie in the archive's recovery window.{} While \
                         archiving works the window ends about 7 minutes ago: PostgreSQL archives its WAL at the \
                         latest every 5 minutes, then uploads it. A time is reached only once a later commit is \
                         archived, so on a quiet database choose a time before its last write.",
                        datetime_local(now - ARCHIVE_LAG),
                        windows_text(ov, now)
                    ),
                    errors
                ),
                select(
                    "instances",
                    "Instances",
                    &v.instances,
                    &instances_options(),
                    "One is enough to read the data back; two or three keep it up while a node is maintained.",
                    errors
                ),
                input(
                    "size",
                    "Storage per instance in GiB",
                    "number",
                    &v.size_gi,
                    &size_extra(),
                    &format!("At least what the database holds.{}", left(ov, "requests.storage")),
                    errors
                ),
            );
            (intro.to_string(), fields)
        }
    }
}

fn form_action(ns: &str, a: Action) -> String {
    format!("/backups/{}/{}", esc(ns), a.segment())
}

/// A form page: the form with its values, the errors of its last check.
pub fn form(f: &Form, errors: &[FieldError], ov: &Overview, now: i64) -> String {
    let a = f.action();
    let (intro, fields) = fields(f, errors, ov, now);
    let general: Vec<String> = errors.iter().filter(|e| e.field == FORM).map(|e| esc(&e.message)).collect();
    let general = if general.is_empty() {
        String::new()
    } else {
        format!("\n    <p id=\"form-error\" class=\"error\" role=\"alert\">{}</p>", general.join(" "))
    };
    format!(
        r#"
<h1>{title}</h1>
<p class="lead">{intro}</p>
<section class="panel" aria-labelledby="form-heading">
  <h2 id="form-heading">In {ns}</h2>
  <form method="post" action="{action}" class="create">{general}{fields}
    <p class="help">Preview shows the YAML and the cluster's verdict on it, a dry run with your account; nothing is created before you apply it.</p>
    <button type="submit" name="step" value="preview">Preview</button>
  </form>
</section>
<p><a href="/backups/{ns}">Back to the backups of {ns}</a></p>
"#,
        title = esc(a.title()),
        ns = esc(&ov.namespace),
        action = form_action(&ov.namespace, a),
    )
}

/// The values of a form as hidden fields.
fn hidden(f: &Form) -> String {
    f.pairs()
        .iter()
        .filter(|(_, v)| !v.is_empty())
        .map(|(k, v)| format!("\n    <input type=\"hidden\" name=\"{k}\" value=\"{}\">", esc(v)))
        .collect()
}

/// One object's verdict: dry is a dry run's.
fn outcome_item(o: &Outcome, dry: bool) -> String {
    let what = format!("{} <code>{}</code>", esc(&o.kind), esc(&o.name));
    match &o.result {
        Some(Ok(())) if dry => format!("\n    <li>{what}: accepted by the dry run.</li>"),
        Some(Ok(())) => format!("\n    <li>{what}: created.</li>"),
        Some(Err(e)) => {
            format!(
                "\n    <li>{what}: refused.\n      <p class=\"message\" role=\"alert\">{}</p></li>",
                esc(&e.to_string())
            )
        }
        None => format!("\n    <li>{what}: not sent, an object before it was refused.</li>"),
    }
}

fn yaml_section(objects: &[Value]) -> String {
    format!(
        r#"
<section class="panel" aria-labelledby="yaml-heading">
  <h2 id="yaml-heading">YAML</h2>
  <pre class="yaml" tabindex="0" aria-labelledby="yaml-heading"><code>{}</code></pre>
  <p class="help">One document per object, keys in alphabetical order. If Flux manages this namespace, keep it in your repository.</p>
</section>"#,
        esc(&to_yaml(objects))
    )
}

/// The preview: the YAML, each object's dry-run verdict, and Apply (only
/// when everything passed and the objects may be sent) and Change.
pub fn preview(f: &Form, objects: &[Value], verdicts: &[Outcome], allowed: bool) -> String {
    let a = f.action();
    let ns = objects.first().and_then(|o| o["metadata"]["namespace"].as_str()).unwrap_or("");
    let all_ok = verdicts.iter().all(|o| matches!(o.result, Some(Ok(()))));
    let items: String = verdicts.iter().map(|o| outcome_item(o, true)).collect();
    let (summary, apply) = match (allowed, all_ok) {
        (false, _) => (format!("\n  <p class=\"notice\" role=\"status\">{NO_KEY}</p>"), String::new()),
        (true, false) => (
            "\n  <p>Apply is not offered while the cluster refuses an object: change the values and preview \
             again.</p>"
                .to_string(),
            String::new(),
        ),
        (true, true) => (
            "\n  <p>Apply creates these objects as you, in this order; nothing existing is changed.</p>".to_string(),
            "\n    <button type=\"submit\" name=\"step\" value=\"apply\">Apply</button>".to_string(),
        ),
    };
    format!(
        r#"
<h1>Preview: {title}</h1>
<p class="lead">What Apply sends to the Kubernetes API in {ns_text}, with your account. The cluster has checked it with a dry run (its RBAC, admission policies and quota); nothing is created yet.</p>
<section class="panel" aria-labelledby="verdict-heading">
  <h2 id="verdict-heading">The cluster's verdict</h2>
  <ul class="outcomes">{items}
  </ul>{summary}
</section>
{yaml}
<form method="post" action="{action}" class="actions">{hidden}{apply}
    <button type="submit" name="step" value="edit">Change</button>
</form>
"#,
        title = esc(a.title()),
        ns_text = esc(ns),
        yaml = yaml_section(objects),
        action = form_action(ns, a),
        hidden = hidden(f),
    )
}

/// After an apply the cluster refused: what was created, what was refused
/// (its message verbatim) and what was not sent.
pub fn refused(f: &Form, objects: &[Value], outcomes: &[Outcome]) -> String {
    let a = f.action();
    let ns = objects.first().and_then(|o| o["metadata"]["namespace"].as_str()).unwrap_or("");
    let created = outcomes.iter().any(|o| matches!(o.result, Some(Ok(()))));
    let (title, lead) = if created {
        (
            "Partly applied",
            "The cluster refused an object, and nothing after it was sent. What was created before it stays; \
             delete it with kubectl or Headlamp if you do not want it.",
        )
    } else {
        ("Not applied", "The cluster refused it, so nothing was created.")
    };
    let items: String = outcomes.iter().map(|o| outcome_item(o, false)).collect();
    format!(
        r#"
<h1>{title}</h1>
<p class="lead">{lead}</p>
<section class="panel" aria-labelledby="outcome-heading">
  <h2 id="outcome-heading">{what}</h2>
  <ul class="outcomes">{items}
  </ul>
</section>
{yaml}
<form method="post" action="{action}" class="actions">{hidden}
    <button type="submit" name="step" value="edit">Change</button>
</form>
<p><a href="/backups/{ns}">Back to the backups of {ns}</a></p>
"#,
        what = esc(a.title()),
        yaml = yaml_section(objects),
        action = form_action(ns, a),
        hidden = hidden(f),
        ns = esc(ns),
    )
}

/// The API server did not accept the person's token.
pub fn unauthorized(ns: &str) -> String {
    let next = if ns.is_empty() { "/backups".to_string() } else { format!("/backups/{ns}") };
    format!(
        r#"
<h1>Not accepted by Kubernetes</h1>
<p class="lead" role="alert">{NOT_ACCEPTED}</p>
<p><a href="/login?next={}">Sign in again</a> or <a href="/support">get support</a>.</p>
"#,
        esc(&query_escape(&next))
    )
}
