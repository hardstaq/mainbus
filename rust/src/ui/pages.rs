//! The UI's pages: plain HTML, one stylesheet, no JavaScript. The Go UI's
//! html/template files, written as Rust: the same elements and text, every
//! value escaped as html/template escaped it (`esc` for text and
//! attributes, `url` for links from the configuration).

use super::cookie::Session;
use super::namespaces::{NsRow, NsView};
use super::{Link, short_sha};
use crate::customer::Developers;

/// What every page gets.
#[derive(Default)]
pub struct Page<'a> {
    pub title: &'a str,
    pub user: Option<&'a Session>,
    pub tools: &'a [Link],
    /// The support repository as people read it (the support page prints it).
    pub support_url: &'a str,
    /// Where the link to it goes (single sign-on start, see Config).
    pub support_signin_url: &'a str,
    /// The fallback mail (ADR-0025).
    pub support_email: &'a str,
    /// The installation's name and stage (ADR-0027), on every page; set by
    /// Server::render.
    pub installation: &'a str,
    pub stage: &'a str,
    pub message: &'a str,
    /// Shows the namespaces page to who may use it.
    pub can_manage: bool,
    /// Shows the backups pages (backups.rs) to who may use them; set by
    /// Server::render for every page.
    pub can_backup: bool,
    /// Shows the command line page (kubectl.rs) to anyone signed in, when
    /// the installation configured it; set by Server::render for every page.
    pub can_kubectl: bool,
    /// Reloads the page after this many seconds (no JavaScript). Only a page
    /// with nothing to type into may: `top` leaves the sign-out button out
    /// of it, so no form is on it at all.
    pub refresh: u32,
    pub ns: Option<&'a NsView>,
    /// The main part of a page built elsewhere (backup_pages.rs), already
    /// escaped: `content` puts it between the header and the footer.
    pub html: &'a str,
}

/// Text or a quoted attribute value: html/template's HTML escaper.
pub fn esc(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '\0' => out.push('\u{FFFD}'),
            '"' => out.push_str("&#34;"),
            '&' => out.push_str("&amp;"),
            '\'' => out.push_str("&#39;"),
            '+' => out.push_str("&#43;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            c => out.push(c),
        }
    }
    out
}

/// A URL in an href: html/template's filter (only http, https and mailto
/// schemes; anything else becomes #ZgotmplZ), its normalizer (characters
/// not allowed in a URL percent-encoded) and the attribute escaper.
pub fn url(s: &str) -> String {
    if let Some(i) = s.find(':')
        && !s[..i].contains('/')
        && !matches!(s[..i].to_ascii_lowercase().as_str(), "http" | "https" | "mailto")
    {
        return "#ZgotmplZ".to_string();
    }
    let mut norm = String::with_capacity(s.len());
    for &b in s.as_bytes() {
        let keep = b.is_ascii_alphanumeric()
            || matches!(
                b,
                b'!' | b'#'
                    | b'$'
                    | b'&'
                    | b'*'
                    | b'+'
                    | b','
                    | b'/'
                    | b':'
                    | b';'
                    | b'='
                    | b'?'
                    | b'@'
                    | b'['
                    | b']'
                    | b'-'
                    | b'.'
                    | b'_'
                    | b'~'
                    | b'%'
            );
        if keep {
            norm.push(b as char);
        } else {
            norm.push_str(&format!("%{b:02x}"));
        }
    }
    esc(&norm)
}

/// The attributes of a link that leaves the UI for a tool (the tiles, the
/// support repository): a new tab, so the UI stays open, without the
/// opener and without the Referer. A link to the UI's own pages has none.
fn tool_link(href: &str) -> String {
    format!("href=\"{}\" target=\"_blank\" rel=\"noopener noreferrer\"", url(href))
}

/// What the header says of a stage other than prod (ADR-0027); None for
/// prod, which is not marked.
fn stage_mark(stage: &str) -> Option<&'static str> {
    match stage {
        "lab" => Some("Lab installation, not production"),
        "pre" => Some("Pre-production installation, not production"),
        _ => None,
    }
}

fn top(p: &Page) -> String {
    let mark = stage_mark(p.stage);
    // The tab names the installation, and the stage unless prod, so several
    // installations open side by side stay apart.
    let title = match (p.installation.is_empty(), mark.is_some()) {
        (true, _) => p.title.to_string(),
        (false, false) => format!("{} ({})", p.title, p.installation),
        (false, true) => format!("{} ({}, {})", p.title, p.installation, p.stage),
    };
    let installation = if p.installation.is_empty() {
        String::new()
    } else {
        format!("\n    <span class=\"installation\">Installation <strong>{}</strong></span>", esc(p.installation))
    };
    let stage = mark.map(|m| format!("\n    <strong class=\"stage\">{m}</strong>")).unwrap_or_default();
    let refresh = if p.refresh > 0 {
        format!("\n<meta http-equiv=\"refresh\" content=\"{}\">", p.refresh)
    } else {
        String::new()
    };
    let manage = if p.can_manage { "\n    <a href=\"/namespaces\">Namespaces</a>" } else { "" };
    let backups = if p.can_backup { "\n    <a href=\"/backups\">Backups</a>" } else { "" };
    let kubectl = if p.can_kubectl { "\n    <a href=\"/kubectl\">Command line</a>" } else { "" };
    // The user name (preferred_username) is the account's identity; the real
    // name only when there is none. While the page reloads itself there is
    // no form on it, the sign-out button included.
    let user = match p.user {
        Some(u) => {
            let sign_out = if p.refresh == 0 {
                "\n    <form method=\"post\" action=\"/logout\"><button type=\"submit\">Sign out</button></form>"
            } else {
                ""
            };
            format!(
                "\n    <span class=\"who\">Signed in as <strong>{}</strong></span>{sign_out}",
                esc(if u.username.is_empty() { &u.name } else { &u.username })
            )
        }
        None => String::new(),
    };
    format!(
        r##"<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>{refresh}
<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
<link rel="stylesheet" href="/static/style.css">
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="bar">
  <div class="where">
    <a class="brand" href="/"><picture><source media="(prefers-color-scheme: dark)" srcset="/static/logo-dark.svg"><img src="/static/logo-light.svg" alt="MainBus" width="138" height="40"></picture></a>{installation}{stage}
  </div>
  <nav aria-label="Main">{manage}{backups}{kubectl}
    <a href="/support">Support</a>{user}
  </nav>
</header>
<main id="main">
"##,
        title = esc(&title)
    )
}

const BOTTOM: &str = r#"
</main>
<footer class="foot">MainBus, operated by Hardstaq</footer>
</body>
</html>
"#;

/// A page whose main part is p.html (the backups pages).
pub fn content(p: &Page) -> String {
    format!("{}{}{BOTTOM}", top(p), p.html)
}

pub fn error(p: &Page) -> String {
    format!(
        r#"{top}
<h1>{title}</h1>
<p class="lead" role="alert">{message}</p>
<p><a href="/">Back to the home page</a> or <a href="/support">get support</a>.</p>
{BOTTOM}"#,
        top = top(p),
        title = esc(p.title),
        message = esc(p.message)
    )
}

pub fn home(p: &Page) -> String {
    let mut tools = String::new();
    for t in p.tools {
        let vpn = if t.vpn { "\n      <span class=\"access\">VPN</span>" } else { "" };
        tools.push_str(&format!(
            r#"
  <li class="tool">
    <a {}>
      <span class="name">{}</span>
      <span class="function">{}</span>{vpn}
    </a>
  </li>"#,
            tool_link(&t.url),
            esc(t.tool.name),
            esc(t.tool.function)
        ));
    }
    // Per tool, from its exposure (ADR-0026): the sentence promises the VPN
    // only for the tools that need it.
    let reach = match (p.tools.iter().all(|t| t.vpn), p.tools.iter().any(|t| t.vpn)) {
        (true, true) => " They open only while your VPN is connected.",
        (false, true) => " Those marked VPN open only while your VPN is connected.",
        _ => "",
    };
    let manage = if p.can_manage {
        r#"
<section class="panel" aria-labelledby="namespaces-heading">
  <h2 id="namespaces-heading">Namespaces</h2>
  <p>Create a Kubernetes namespace for your applications and follow how it is applied:
    <a href="/namespaces">manage namespaces</a>.</p>
</section>
"#
    } else {
        ""
    };
    let backups = if p.can_backup {
        r#"
<section class="panel" aria-labelledby="backups-heading">
  <h2 id="backups-heading">Backups</h2>
  <p>Snapshot a volume, create a database, and restore a snapshot or a database to a point in time into something
    new, in your customer namespaces: <a href="/backups">manage backups</a>.</p>
</section>
"#
    } else {
        ""
    };
    let kubectl = if p.can_kubectl {
        r#"
<section class="panel" aria-labelledby="kubectl-heading">
  <h2 id="kubectl-heading">Command line</h2>
  <p>Use kubectl with your own account: <a href="/kubectl">get a kubeconfig with the mainbus tool</a>.</p>
</section>
"#
    } else {
        ""
    };
    format!(
        r#"{top}
<h1>Your tools</h1>
<p class="lead">Every tool of this installation, each signed in with your MainBus account.{reach}</p>
<ul class="tools">{tools}
</ul>
{manage}{backups}{kubectl}
<section class="panel" aria-labelledby="support-heading">
  <h2 id="support-heading">Support</h2>
  <p>Questions, problems and requests go to the support repository, as an issue:
    <a {support}>open the support repository</a>.
    More on the <a href="/support">support page</a>.</p>
</section>
{BOTTOM}"#,
        top = top(p),
        support = tool_link(p.support_signin_url)
    )
}

pub fn support(p: &Page) -> String {
    format!(
        r#"{top}
<h1>Support</h1>
<p class="lead">How to reach the people who run this installation.</p>
<section class="panel" aria-labelledby="tickets">
  <h2 id="tickets">Open an issue</h2>
  <p>Every request is an issue in the support repository, where you can follow it and add to it:
    <a {support_url}>{support_text}</a>.</p>
  <p>Pick the form that fits: an incident when something is broken, a request for a change, a question otherwise.</p>
</section>
<section class="panel" aria-labelledby="fallback">
  <h2 id="fallback">When you cannot sign in</h2>
  <p>If the sign-in, the VPN or the support repository is not working, write to
    <a href="{mailto}">{email}</a>.</p>
</section>
<p class="note">This page is a first version: tickets, status and changes in progress will show here later.</p>
{BOTTOM}"#,
        top = top(p),
        support_url = tool_link(p.support_signin_url),
        support_text = esc(p.support_url),
        mailto = url(&format!("mailto:{}", p.support_email)),
        email = esc(p.support_email)
    )
}

/// The status page of a namespace (empty: of the repository as a whole).
/// `ns` is a valid customer namespace name or empty, never the raw query.
fn status_href(ns: &str) -> String {
    if ns.is_empty() { "/namespaces/status".to_string() } else { format!("/namespaces/status?ns={}", esc(ns)) }
}

fn rows_table(rows: &[&NsRow]) -> String {
    let mut body = String::new();
    for r in rows {
        body.push_str(&format!("\n      <tr><td><code>{}</code></td><td>{}</td></tr>", esc(&r.name), esc(&r.state)));
    }
    format!(
        r#"
  <table>
    <thead><tr><th scope="col">Namespace</th><th scope="col">State</th></tr></thead>
    <tbody>{body}
    </tbody>
  </table>"#
    )
}

/// What Flux reports, and whether it has applied the latest commit; `more`
/// follows the sentence that says it has not.
fn flux_facts(v: &NsView, more: &str) -> String {
    if v.flux_error {
        return "\n  <p role=\"alert\">Flux's status cannot be read right now. Your namespaces are not affected.</p>"
            .to_string();
    }
    let mut s = String::new();
    if let Some(f) = &v.flux {
        let reason = if f.reason.is_empty() { String::new() } else { format!(" ({})", esc(&f.reason)) };
        let message = if f.message.is_empty() {
            String::new()
        } else {
            format!("\n    <dt>Message</dt><dd class=\"message\">{}</dd>", esc(&f.message))
        };
        let applied = if f.applied_revision.is_empty() {
            "none yet".to_string()
        } else {
            format!("<code>{}</code>", esc(&short_sha(&f.applied_revision)))
        };
        s.push_str(&format!(
            r#"
  <dl class="facts">
    <dt>Ready</dt><dd>{ready}{reason}</dd>{message}
    <dt>Last applied commit</dt><dd>{applied}</dd>
  </dl>"#,
            ready = esc(&f.ready)
        ));
    }
    if !v.head.is_empty() {
        let head = esc(&short_sha(&v.head));
        if v.up_to_date {
            s.push_str(&format!("\n  <p>Flux has applied the latest commit (<code>{head}</code>).</p>"));
        } else {
            s.push_str(&format!(
                "\n  <p>The latest commit is <code>{head}</code>; Flux has not applied it yet.{more}</p>"
            ));
        }
    }
    s
}

/// The page that follows a namespace until Flux has applied or refused it.
/// It reloads itself (Page.refresh, set by the route while `pending`) and so
/// holds no form and no input: only text and links.
pub fn ns_status(p: &Page) -> String {
    let Some(v) = p.ns else {
        return format!("{}{BOTTOM}", top(p));
    };
    let row = v.rows.iter().find(|r| r.name == v.created);
    let (heading, what) = if v.created.is_empty() {
        ("Namespace status".to_string(), String::new())
    } else {
        (format!("Status of {}", esc(&v.created)), format!("<strong>{}</strong> ", esc(&v.created)))
    };
    let summary = if v.repo_error {
        "The customer repository cannot be read right now.".to_string()
    } else if v.flux_error {
        "Flux's status cannot be read right now, so this page cannot tell.".to_string()
    } else if !v.created.is_empty() && row.is_none() {
        format!("{what}is not in the customer repository.")
    } else if row.is_some_and(|r| r.applied) {
        format!("{what}is applied: Flux has created it.")
    } else if v.flux.as_ref().is_some_and(|f| f.ready == "False") {
        if v.created.is_empty() {
            "Flux has not applied the latest commit and reports a problem; its message is below.".to_string()
        } else {
            format!("Flux has not applied {what}and reports a problem; its message is below.")
        }
    } else if p.refresh > 0 {
        // Without a followed namespace nothing was saved by this visitor.
        let subject = if v.created.is_empty() {
            "Flux has not applied the latest commit yet.".to_string()
        } else {
            format!("{what}was saved and Flux has not applied it yet.")
        };
        format!(
            "{subject} This page reloads every {} seconds and stops when Flux has applied or refused it.",
            p.refresh
        )
    } else if v.up_to_date {
        "Flux has applied the latest commit.".to_string()
    } else {
        "Flux has not applied the latest commit yet.".to_string()
    };
    let again = if p.refresh == 0 && !row.is_some_and(|r| r.applied) {
        format!(" <a href=\"{}\">Check again</a>.", status_href(&v.created))
    } else {
        String::new()
    };
    let list = match (row, v.created.is_empty()) {
        (Some(r), _) => rows_table(&[r]),
        (None, true) if !v.rows.is_empty() => rows_table(&v.rows.iter().collect::<Vec<_>>()),
        _ => String::new(),
    };
    format!(
        r#"{top}
<h1>{heading}</h1>
<p class="lead">{summary}{again}</p>
<section class="panel" aria-labelledby="state-heading">
  <h2 id="state-heading">State</h2>{list}
</section>

<section class="panel" aria-labelledby="flux-heading">
  <h2 id="flux-heading">Flux</h2>{flux}
</section>
<p><a href="/namespaces">Back to the namespaces</a></p>
{BOTTOM}"#,
        top = top(p),
        flux = flux_facts(v, "")
    )
}

pub fn namespaces(p: &Page) -> String {
    let Some(v) = p.ns else {
        return format!("{}{BOTTOM}", top(p));
    };

    // The page with the form never reloads itself: what Flux has done is
    // read again when the person asks (a plain GET of this page), or on the
    // status page, which has no form and does reload.
    let check = if v.created.is_empty() {
        "/namespaces".to_string()
    } else if v.commit.is_empty() {
        format!("/namespaces?created={}", esc(&v.created))
    } else {
        format!("/namespaces?created={}&amp;commit={}", esc(&v.created), esc(&v.commit))
    };
    let follow = status_href(&v.created);
    let ways = format!(
        "<a href=\"{check}\">Check again</a> when you want to see the state, or \
         <a href=\"{follow}\">follow it on a page that updates itself</a>"
    );

    let created = if v.created.is_empty() {
        String::new()
    } else {
        let commit = if v.commit.is_empty() { String::new() } else { format!(" (commit {})", esc(&v.commit)) };
        let tail = if v.follow_pending() {
            format!(" Flux applies it within a minute or two; this page does not reload while you type, so {ways}.")
        } else {
            " Its state is shown below.".to_string()
        };
        format!(
            "\n<p class=\"notice\" role=\"status\"><strong>{}</strong> was saved{commit}.{tail}</p>\n",
            esc(&v.created)
        )
    };

    let list = if v.repo_error {
        "\n  <p role=\"alert\">The customer repository cannot be read right now. Try again in a minute; if it \
         persists, contact support.</p>"
            .to_string()
    } else if v.rows.is_empty() {
        "\n  <p>No namespace yet.</p>".to_string()
    } else {
        rows_table(&v.rows.iter().collect::<Vec<_>>())
    };

    // Under a notice that already says how to follow it, no second pair of
    // links.
    let pending_links = if v.created.is_empty() && v.pending() { format!(" You can {ways}.") } else { String::new() };
    let flux = flux_facts(v, &pending_links);

    let (describedby, invalid, error) = if v.error.is_empty() {
        ("name-help", "", String::new())
    } else {
        (
            "name-help name-error",
            " aria-invalid=\"true\"",
            format!("\n    <p id=\"name-error\" class=\"error\" role=\"alert\">{}</p>", esc(&v.error)),
        )
    };

    format!(
        r#"{top}
<h1>Namespaces</h1>
<p class="lead">Your Kubernetes namespaces. A new one is saved in the customer repository and applied by Flux within a minute or two; the cluster's rules check it when it is applied.</p>
{created}
<section class="panel" aria-labelledby="list-heading">
  <h2 id="list-heading">In the customer repository</h2>{list}
</section>

<section class="panel" aria-labelledby="flux-heading">
  <h2 id="flux-heading">Flux</h2>{flux}
</section>

<section class="panel" aria-labelledby="create-heading">
  <h2 id="create-heading">Create a namespace</h2>
  <form method="post" action="/namespaces" class="create">
    <label for="name">Name</label>
    <div class="prefixed"><span aria-hidden="true">c-</span><input id="name" name="name" value="{input}" required maxlength="40"
      autocomplete="off" spellcheck="false" aria-describedby="{describedby}"{invalid}></div>
    <p id="name-help" class="help">The namespace is called c-&lt;name&gt;: lowercase letters, digits and hyphens, up to 40 characters. Platform names are reserved.</p>{error}
    <label for="developers">Developers</label>
    <select id="developers" name="developers" aria-describedby="developers-help">
      <option value="deploy"{deploy_selected}>can deploy</option>
      <option value="readonly"{readonly_selected}>read only</option>
    </select>
    <p id="developers-help" class="help">Members of customer-developers work in the namespace: "can deploy" lets them deploy and read its Secrets (Kubernetes' edit); "read only" lets them look at everything but its Secrets (view). Members of customer-viewers can always look, without Secrets. The two bindings are saved in team-access.yaml; to change the choice later, ask support.</p>
    <p class="help">It gets the installation's default quota: {cpu} CPU, {memory} memory, {storage} storage. Members of customer-admins administer it. To delete a namespace or raise its quota, contact support.</p>
    <button type="submit">Create</button>
  </form>
</section>
{BOTTOM}"#,
        top = top(p),
        input = esc(&v.input),
        deploy_selected = if v.developers == Developers::Deploy { " selected" } else { "" },
        readonly_selected = if v.developers == Developers::ReadOnly { " selected" } else { "" },
        cpu = esc(&v.quota.cpu),
        memory = esc(&v.quota.memory),
        storage = esc(&v.quota.storage)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escapes_like_html_template() {
        assert_eq!(esc("<a href='x'>&\"+\0"), "&lt;a href=&#39;x&#39;&gt;&amp;&#34;&#43;\u{FFFD}");
        assert_eq!(
            url("https://git.example.test/mainbus-support/support"),
            "https://git.example.test/mainbus-support/support"
        );
        assert_eq!(url("javascript:alert(1)"), "#ZgotmplZ");
        assert_eq!(url("https://x/a b?c=1&d=\"2\""), "https://x/a%20b?c=1&amp;d=%222%22");
        assert_eq!(url("/relative:path"), "/relative:path");
    }

    fn session(name: &str, username: &str) -> Session {
        Session { name: name.into(), username: username.into(), ..Default::default() }
    }

    #[test]
    fn the_header_prefers_the_user_name() {
        for (name, username, shown) in [
            ("Grace Hopper", "ghopper", "ghopper"),
            ("", "ghopper", "ghopper"),
            ("Grace Hopper", "", "Grace Hopper"),
            ("A <b>", "", "A &lt;b&gt;"),
        ] {
            let u = session(name, username);
            let page = error(&Page { title: "x", user: Some(&u), ..Default::default() });
            assert!(page.contains(&format!("Signed in as <strong>{shown}</strong>")), "{name:?}, {username:?}: {page}");
            if !username.is_empty() && !name.is_empty() {
                assert!(!page.contains(name), "the real name is in the page:\n{page}");
            }
        }
    }

    /// A page that reloads itself holds nothing a person could be typing
    /// into, and not even the sign-out button: the layout guarantees it
    /// for any page, whatever it adds.
    #[test]
    fn a_refreshing_page_has_no_form() {
        let u = session("Grace Hopper", "ghopper");
        let still = error(&Page { title: "x", user: Some(&u), ..Default::default() });
        assert!(still.contains("<form method=\"post\" action=\"/logout\">") && !still.contains("http-equiv"));
        let moving = error(&Page { title: "x", user: Some(&u), refresh: 10, ..Default::default() });
        assert!(moving.contains("<meta http-equiv=\"refresh\" content=\"10\">"), "{moving}");
        for tag in ["<form", "<input", "<select", "<textarea", "<button"] {
            assert!(!moving.contains(tag), "a refreshing page holds {tag}:\n{moving}");
        }
        assert!(moving.contains("Signed in as <strong>ghopper</strong>"), "{moving}");
    }
}
