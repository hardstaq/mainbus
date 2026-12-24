//! mainbus kubeconfig, the built binary, against a fake authentik on a
//! loopback port (MAINBUS_KUBECONFIG_AUTHENTIK, for the tests only) and a
//! stub resolver: the device code grant through curl, what the person is
//! shown, the file written, its mode, no overwrite without --force, and the
//! endings authentik may give (authorization_pending, access_denied,
//! expired_token; slow_down and the polling's arithmetic are the unit tests'
//! of src/targets/kubeconfig.rs, with a clock that does not wait). With
//! --domain, a copy of the binary alone in an empty directory, the MainBus
//! UI's document from a fake UI (MAINBUS_KUBECONFIG_UI, loopback only):
//! nothing of a checkout, the resolver, the toolchain or kubectl run; an
//! issuer of another host refused; an unreachable UI; and, through openssl
//! s_server with a CA of its own, a --ca that does not match refused and
//! one that does accepted. Never an environment, never a network but the
//! loopback.

use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

const CA_PEM_B64: &str = "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCk1JSUIKLS0tLS1FTkQgQ0VSVElGSUNBVEUtLS0tLQo=";

fn b64url(b: &[u8]) -> String {
    const T: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut s = String::new();
    for c in b.chunks(3) {
        let n =
            (u32::from(c[0]) << 16) | (u32::from(*c.get(1).unwrap_or(&0)) << 8) | u32::from(*c.get(2).unwrap_or(&0));
        for i in 0..=c.len() {
            s.push(T[(n >> (18 - 6 * i) & 63) as usize] as char);
        }
    }
    s
}

/// A fake authentik: the device endpoint, then the token endpoint's answers
/// in turn. Every request's path and form is kept.
struct Authentik {
    url: String,
    seen: Arc<Mutex<Vec<(String, String)>>>,
}

impl Authentik {
    /// `None` in token_answers is the ID token, issued by this server's URL.
    fn start(token_answers: Vec<Option<(u16, String)>>) -> Authentik {
        Authentik::start_groups(token_answers, CUSTOMER_GROUPS)
    }

    /// The same, the ID token's groups claim this JSON array.
    fn start_groups(token_answers: Vec<Option<(u16, String)>>, groups: &'static str) -> Authentik {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let (seen2, base) = (seen.clone(), url.clone());
        std::thread::spawn(move || {
            let mut answers = token_answers.into_iter();
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let mut r = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                r.read_line(&mut line).unwrap();
                let path = line.split_whitespace().nth(1).unwrap_or("").to_string();
                let mut len = 0;
                loop {
                    let mut h = String::new();
                    r.read_line(&mut h).unwrap();
                    if h == "\r\n" || h.is_empty() {
                        break;
                    }
                    if let Some(v) = h.to_ascii_lowercase().strip_prefix("content-length:") {
                        len = v.trim().parse().unwrap();
                    }
                }
                let mut body = vec![0; len];
                r.read_exact(&mut body).unwrap();
                seen2.lock().unwrap().push((path.clone(), String::from_utf8(body).unwrap()));
                let (code, text) = if path == "/application/o/device/" {
                    (
                        200,
                        format!(
                            r#"{{"device_code":"dc-0123","verification_uri":"{base}/device","verification_uri_complete":"{base}/device?code=987654321","user_code":"987654321","expires_in":600,"interval":1}}"#
                        ),
                    )
                } else {
                    match answers.next() {
                        Some(Some(a)) => a,
                        Some(None) => token_answer_groups(&base, groups),
                        None => (500, "{}".into()),
                    }
                };
                let _ = write!(
                    stream,
                    "HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
                    text.len()
                );
            }
        });
        Authentik { url, seen }
    }

    fn seen(&self) -> Vec<(String, String)> {
        self.seen.lock().unwrap().clone()
    }
}

fn pending() -> Option<(u16, String)> {
    Some((400, r#"{"error":"authorization_pending","error_description":"wait"}"#.into()))
}

fn error(code: &str) -> Option<(u16, String)> {
    Some((400, format!(r#"{{"error":"{code}","error_description":"x"}}"#)))
}

const CUSTOMER_GROUPS: &str = r#"["customer-developers","mainbus-vpn-users"]"#;

fn token_answer(issuer_base: &str) -> (u16, String) {
    token_answer_groups(issuer_base, CUSTOMER_GROUPS)
}

fn token_answer_groups(issuer_base: &str, groups: &str) -> (u16, String) {
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
    let claims = format!(
        r#"{{"iss":"{issuer_base}/application/o/kubernetes-device/","aud":"kubernetes-device","sub":"5f3c9a","iat":{now},"exp":{},"preferred_username":"dev1","groups":{groups}}}"#,
        now + 86_400
    );
    let jwt = format!("eyJhbGciOiJSUzI1NiJ9.{}.c2lnbmF0dXJl", b64url(claims.as_bytes()));
    (200, format!(r#"{{"access_token":"at","token_type":"Bearer","expires_in":86400,"id_token":"{jwt}"}}"#))
}

/// A throwaway checkout whose resolver (a stub uv) gives the environment
/// hlab: its domain, its administrator kubeconfig, its CA.
struct Checkout {
    dir: PathBuf,
}

impl Checkout {
    fn new(name: &str) -> Checkout {
        let dir = std::env::temp_dir().join(format!("mainbus-cli-kubeconfig-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("cli")).unwrap();
        fs::create_dir_all(dir.join("scripts")).unwrap();
        fs::create_dir_all(dir.join("bin")).unwrap();
        fs::create_dir_all(dir.join("stub")).unwrap();
        fs::create_dir_all(dir.join("env/.secrets")).unwrap();
        fs::create_dir_all(dir.join("work")).unwrap();
        fs::create_dir_all(dir.join("home/.kube")).unwrap();
        let dir = dir.canonicalize().unwrap();
        fs::write(dir.join("cli/Cargo.toml"), "").unwrap();
        fs::write(dir.join("scripts/mainbus_locate.py"), "").unwrap();
        fs::write(dir.join("bin/mainbus"), "#!/bin/sh\nexit 99\n").unwrap();
        fs::set_permissions(dir.join("bin/mainbus"), fs::Permissions::from_mode(0o755)).unwrap();
        let admin = dir.join("env/.secrets/kubeconfig");
        fs::write(
            &admin,
            format!(
                "apiVersion: v1\nclusters:\n- cluster:\n    certificate-authority-data: {CA_PEM_B64}\n    server: https://10.17.3.10:6443\n  name: mainbus-hlab\nusers:\n- name: mainbus-hlab\n  user:\n    client-certificate-data: Q0VSVA==\n    client-key-data: S0VZ\n"
            ),
        )
        .unwrap();
        let uv = format!(
            "#!/bin/sh\nprintf '%s\\n' lab.example {} {}\n",
            admin.display(),
            dir.join("env/.secrets/mainbus-ca.crt").display()
        );
        fs::write(dir.join("stub/uv"), uv).unwrap();
        fs::set_permissions(dir.join("stub/uv"), fs::Permissions::from_mode(0o755)).unwrap();
        Checkout { dir }
    }

    fn run(&self, authentik: &str, args: &[&str]) -> Output {
        Command::new(env!("CARGO_BIN_EXE_mainbus"))
            .arg("kubeconfig")
            .args(args)
            .current_dir(self.dir.join("work"))
            .env("MAINBUS_ROOT", &self.dir)
            .env("PATH", format!("{}:/usr/bin:/bin", self.dir.join("stub").display()))
            .env("HOME", self.dir.join("home"))
            .env("MAINBUS_CONFIG", self.dir.join("home/config.toml"))
            .env("MAINBUS_KUBECONFIG_AUTHENTIK", authentik)
            .env_remove("KUBECONFIG")
            .env_remove("XDG_CONFIG_HOME")
            .env_remove("MAINBUS_REPOS")
            .env_remove("MAINBUS_ENV")
            .output()
            .unwrap()
    }

    fn out(&self) -> PathBuf {
        self.dir.join("work/mainbus-hlab.kubeconfig")
    }
}

impl Drop for Checkout {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

fn text(b: &[u8]) -> String {
    String::from_utf8_lossy(b).into_owned()
}

#[test]
fn signs_in_with_the_device_code_and_writes_a_private_kubeconfig() {
    let c = Checkout::new("ok");
    let ak = Authentik::start(vec![pending(), pending(), None]);
    let o = c.run(&ak.url, &["-e", "hlab"]);
    let (so, se) = (text(&o.stdout), text(&o.stderr));
    assert!(o.status.success(), "{se}\n{so}");
    // What the person is shown: the URL, the code, the complete URL; then who
    // Kubernetes takes them for, and until when.
    assert!(so.contains(&format!("open      {}/device\n", ak.url)), "{so}");
    assert!(so.contains("and type  987654321\n"), "{so}");
    assert!(so.contains(&format!("{}/device?code=987654321", ak.url)), "{so}");
    assert!(so.contains("user    oidc:5f3c9a (dev1)"), "{so}");
    assert!(so.contains("groups  oidc:customer-developers, oidc:mainbus-vpn-users"), "{so}");
    assert!(so.contains("(24 hours); not refreshed"), "{so}");
    assert!(se.contains("for the tests"), "{se}");
    // The requests: the device code request, then the polls, the device code
    // in the form (curl's stdin), never on a command line.
    let seen = ak.seen();
    assert_eq!(
        seen[0],
        ("/application/o/device/".into(), "client_id=kubernetes-device&scope=openid+profile+email".into())
    );
    assert_eq!(seen.len(), 4, "{seen:?}");
    assert!(seen[1..].iter().all(|(p, f)| p == "/application/o/token/"
        && f == "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code&device_code=dc-0123&client_id=kubernetes-device"));
    // The file: 0600, the cluster of the administrator's kubeconfig, the
    // person's token, nothing of the administrator's credentials.
    let k = fs::read_to_string(c.out()).unwrap();
    assert_eq!(fs::metadata(c.out()).unwrap().permissions().mode() & 0o777, 0o600);
    assert!(k.contains("    server: \"https://10.17.3.10:6443\"\n"), "{k}");
    assert!(k.contains(&format!("    certificate-authority-data: \"{CA_PEM_B64}\"\n")), "{k}");
    assert!(k.contains("    token: \"eyJhbGciOiJSUzI1NiJ9."), "{k}");
    assert!(!k.contains("Q0VSVA==") && !k.contains("S0VZ"), "{k}");
    assert!(k.ends_with("current-context: mainbus-hlab-token\n"));
}

#[test]
fn an_existing_file_is_replaced_only_with_force() {
    let c = Checkout::new("force");
    fs::write(c.out(), "mine\n").unwrap();
    let ak = Authentik::start(vec![]);
    let o = c.run(&ak.url, &["-e", "hlab"]);
    assert_eq!(o.status.code(), Some(2), "{}", text(&o.stderr));
    assert!(text(&o.stderr).contains("exists: --force replaces it"), "{}", text(&o.stderr));
    assert_eq!(fs::read_to_string(c.out()).unwrap(), "mine\n");
    assert!(ak.seen().is_empty(), "refused before any sign-in");
    // A token of another issuer than the authentik asked is refused, and
    // the file is kept.
    let ak = Authentik::start(vec![Some(token_answer("http://127.0.0.1:1"))]);
    let o = c.run(&ak.url, &["-e", "hlab", "--force"]);
    assert_eq!(o.status.code(), Some(1));
    assert!(text(&o.stderr).contains("issuer"), "{}", text(&o.stderr));
    assert_eq!(fs::read_to_string(c.out()).unwrap(), "mine\n");
    let ak3 = Authentik::start(vec![None]);
    let o = c.run(&ak3.url, &["-e", "hlab", "--force"]);
    assert!(o.status.success(), "{}", text(&o.stderr));
    assert!(fs::read_to_string(c.out()).unwrap().contains("token:"));
    assert_eq!(fs::metadata(c.out()).unwrap().permissions().mode() & 0o777, 0o600);
}

#[test]
fn access_denied_and_expired_token_write_nothing() {
    for (answer, says) in [
        (error("access_denied"), "the sign-in was refused"),
        (error("expired_token"), "the code expired"),
        (error("invalid_grant"), "invalid_grant"),
    ] {
        let c = Checkout::new("refused");
        let ak = Authentik::start(vec![pending(), answer]);
        let o = c.run(&ak.url, &["-e", "hlab"]);
        assert_eq!(o.status.code(), Some(1), "{}", text(&o.stderr));
        assert!(text(&o.stderr).contains(says), "{}", text(&o.stderr));
        assert!(!c.out().exists());
    }
}

#[test]
fn never_into_the_default_or_the_administrators_kubeconfig() {
    let c = Checkout::new("forbidden");
    let ak = Authentik::start(vec![]);
    let admin = c.dir.join("env/.secrets/kubeconfig");
    let before = fs::read_to_string(&admin).unwrap();
    let o = c.run(&ak.url, &["-e", "hlab", "--force", "--output", &admin.display().to_string()]);
    assert_eq!(o.status.code(), Some(2));
    assert!(text(&o.stderr).contains("administrator kubeconfig"), "{}", text(&o.stderr));
    let o = c.run(&ak.url, &["-e", "hlab", "--force", "--output", "../home/.kube/config"]);
    assert_eq!(o.status.code(), Some(2));
    assert!(text(&o.stderr).contains("default kubeconfig"), "{}", text(&o.stderr));
    assert_eq!(fs::read_to_string(&admin).unwrap(), before);
    assert!(!c.dir.join("home/.kube/config").exists());
    assert!(ak.seen().is_empty());
}

// --- --domain: the binary alone, the installation from its MainBus UI -----

const PEM: &str = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n";
/// sha256 of MIIB's bytes, as openssl x509 -fingerprint -sha256 writes it.
const PEM_SHA256: &str =
    "CC:F7:23:80:A6:2A:23:5F:BF:54:74:C2:A8:5F:6F:68:D0:A1:39:8F:2D:AD:A1:B1:9D:F3:7E:10:D4:AE:A7:23";

/// The MainBus UI's /kubectl/cluster document, its issuer as given.
fn cluster_doc(issuer: &str) -> String {
    format!(
        r#"{{"installation":"acme","server":"https://203.0.113.10:6443","certificate_authority":"{}","issuer":"{issuer}","client_id":"kubernetes-device"}}"#,
        PEM.replace('\n', "\\n")
    )
}

/// A fake MainBus UI on a loopback port: every GET gets this answer; the
/// paths asked are kept.
struct Ui {
    url: String,
    seen: Arc<Mutex<Vec<String>>>,
}

impl Ui {
    fn start(code: u16, body: String) -> Ui {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://127.0.0.1:{}", listener.local_addr().unwrap().port());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let seen2 = seen.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let mut r = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                r.read_line(&mut line).unwrap();
                loop {
                    let mut h = String::new();
                    r.read_line(&mut h).unwrap();
                    if h == "\r\n" || h.is_empty() {
                        break;
                    }
                }
                seen2.lock().unwrap().push(line.trim().to_string());
                let _ = write!(
                    stream,
                    "HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
            }
        });
        Ui { url, seen }
    }

    fn seen(&self) -> Vec<String> {
        self.seen.lock().unwrap().clone()
    }
}

/// A directory with nothing of MainBus in it but a copy of the binary:
/// what someone who installed only the mainbus binary has. A uv and a
/// kubectl on PATH write a mark when run, so a test sees that neither is.
struct Bare {
    dir: PathBuf,
}

impl Bare {
    fn new(name: &str) -> Bare {
        let dir = std::env::temp_dir().join(format!("mainbus-cli-kubeconfig-bare-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        for d in ["bin", "work", "home/.kube"] {
            fs::create_dir_all(dir.join(d)).unwrap();
        }
        let dir = dir.canonicalize().unwrap();
        // A hard link, so no test thread ever holds the binary open for
        // writing: a copy's descriptor, inherited by a child another
        // thread forks before it execs, made exec fail with ETXTBSY ("Text
        // file busy"). A copy only where the link cannot be made.
        let bin = dir.join("bin/mainbus");
        if fs::hard_link(env!("CARGO_BIN_EXE_mainbus"), &bin).is_err() {
            fs::copy(env!("CARGO_BIN_EXE_mainbus"), &bin).unwrap();
        }
        for tool in ["uv", "kubectl", "cargo"] {
            let f = dir.join("bin").join(tool);
            fs::write(&f, format!("#!/bin/sh\ntouch {}/ran-{tool}\nexit 99\n", dir.display())).unwrap();
            fs::set_permissions(&f, fs::Permissions::from_mode(0o755)).unwrap();
        }
        Bare { dir }
    }

    fn run(&self, ui: &str, authentik: &str, args: &[&str]) -> Output {
        Command::new(self.dir.join("bin/mainbus"))
            .arg("kubeconfig")
            .args(args)
            .current_dir(self.dir.join("work"))
            .env_clear()
            .env("PATH", format!("{}:/usr/bin:/bin", self.dir.join("bin").display()))
            .env("HOME", self.dir.join("home"))
            .env("MAINBUS_KUBECONFIG_UI", ui)
            .env("MAINBUS_KUBECONFIG_AUTHENTIK", authentik)
            .output()
            .unwrap()
    }

    fn out(&self) -> PathBuf {
        self.dir.join("work/mainbus-acme.kubeconfig")
    }

    /// Neither the resolver, nor the toolchain, nor kubectl ran.
    fn ran_nothing_of_mainbus(&self) {
        for tool in ["uv", "kubectl", "cargo"] {
            assert!(!self.dir.join(format!("ran-{tool}")).exists(), "{tool} ran");
        }
    }
}

impl Drop for Bare {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

#[test]
fn domain_needs_only_the_binary_and_writes_the_uis_cluster() {
    let b = Bare::new("ok");
    let ak = Authentik::start(vec![pending(), None]);
    let ui = Ui::start(200, cluster_doc(&format!("{}/application/o/kubernetes-device/", ak.url)));
    let o = b.run(&ui.url, &ak.url, &["--domain", "acme.example"]);
    let (so, se) = (text(&o.stdout), text(&o.stderr));
    assert!(o.status.success(), "{se}\n{so}");
    assert_eq!(ui.seen(), ["GET /kubectl/cluster HTTP/1.1"]);
    assert!(so.contains("Sign in to MainBus (acme)"), "{so}");
    assert!(so.contains("and type  987654321\n"), "{so}");
    assert!(so.contains("user    oidc:5f3c9a (dev1)"), "{so}");
    // The API server and its CA, the UI's, shown before the sign-in and
    // again with the file: a UI that lied would show another.
    let shown = format!("  API server  https://203.0.113.10:6443\n  its CA      SHA256 {PEM_SHA256}\n");
    let sign_in = so.find("Sign in to MainBus").unwrap();
    let first = so.find(&shown).unwrap_or_else(|| panic!("{so}"));
    assert!(first < sign_in, "{so}");
    assert!(so[sign_in..].contains(&shown), "{so}");
    assert!(so[..sign_in].contains("from the MainBus UI at http://127.0.0.1:"), "{so}");
    assert!(so.contains("not refreshed: run mainbus kubeconfig --domain acme.example again then."), "{so}");
    assert!(se.contains("the MainBus UI at http://127.0.0.1:") && se.contains("for the tests"), "{se}");
    let seen = ak.seen();
    assert_eq!(
        seen[0],
        ("/application/o/device/".into(), "client_id=kubernetes-device&scope=openid+profile+email".into())
    );
    // The file: 0600, named after the installation, the UI's cluster.
    let k = fs::read_to_string(b.out()).unwrap();
    assert_eq!(fs::metadata(b.out()).unwrap().permissions().mode() & 0o777, 0o600);
    assert!(k.starts_with("# mainbus kubeconfig --domain acme.example: a personal token"), "{k}");
    assert!(k.contains("- name: mainbus-acme\n  cluster:\n    server: \"https://203.0.113.10:6443\"\n"), "{k}");
    assert!(k.contains(&format!("    certificate-authority-data: \"{CA_PEM_B64}\"\n")), "{k}");
    assert!(k.contains("    token: \"eyJhbGciOiJSUzI1NiJ9."), "{k}");
    assert!(k.ends_with("current-context: mainbus-acme-token\n"));
    b.ran_nothing_of_mainbus();
    // Again: the file is there, so nothing without --force, not even a
    // device code.
    let asked = ak.seen().len();
    let o = b.run(&ui.url, &ak.url, &["--domain", "acme.example"]);
    assert_eq!(o.status.code(), Some(2), "{}", text(&o.stderr));
    assert!(text(&o.stderr).contains("exists: --force replaces it"), "{}", text(&o.stderr));
    assert_eq!(ak.seen().len(), asked);
    // -e still needs a checkout; this binary alone has none.
    let o = b.run(&ui.url, &ak.url, &["-e", "acme"]);
    assert_eq!(o.status.code(), Some(2));
    assert!(text(&o.stderr).contains("no MainBus checkout"), "{}", text(&o.stderr));
}

/// An operator's token comes only from -e <env>: with --domain, the
/// cluster is a web page's, so a token of mainbus-admins or mainbus-viewers
/// is not written, after the sign-in and before any file.
#[test]
fn domain_never_writes_an_operators_token() {
    for groups in [r#"["mainbus-admins"]"#, r#"["mainbus-viewers","mainbus-vpn-users"]"#] {
        let b = Bare::new("operator");
        let ak = Authentik::start_groups(vec![None], groups);
        let ui = Ui::start(200, cluster_doc(&format!("{}/application/o/kubernetes-device/", ak.url)));
        let o = b.run(&ui.url, &ak.url, &["--domain", "acme.example"]);
        let se = text(&o.stderr);
        assert_eq!(o.status.code(), Some(1), "{groups}: {se}");
        assert!(se.contains("mainbus kubeconfig: error: your account is in mainbus-"), "{se}");
        assert!(
            se.contains("Operator accounts cannot use --domain due to security risks; nothing was written."),
            "{se}"
        );
        assert!(
            se.contains("Run mainbus kubeconfig -e <env> instead (requires your own environment repository)."),
            "{se}"
        );
        assert!(!b.out().exists(), "{groups}: a file was written");
    }
}

#[test]
fn with_env_an_operators_token_is_written() {
    let c = Checkout::new("operator");
    let ak = Authentik::start_groups(vec![None], r#"["mainbus-admins"]"#);
    let o = c.run(&ak.url, &["-e", "hlab"]);
    assert!(o.status.success(), "{}", text(&o.stderr));
    assert!(text(&o.stdout).contains("groups  oidc:mainbus-admins"), "{}", text(&o.stdout));
    assert!(fs::read_to_string(c.out()).unwrap().contains("token:"));
}

#[test]
fn domain_refuses_an_issuer_of_another_host() {
    for issuer in [
        "https://evil.example/application/o/kubernetes-device/".to_string(),
        "http://127.0.0.1:1/application/o/kubernetes-device/".to_string(),
    ] {
        let b = Bare::new("issuer");
        let ak = Authentik::start(vec![None]);
        let ui = Ui::start(200, cluster_doc(&issuer));
        let o = b.run(&ui.url, &ak.url, &["--domain", "acme.example"]);
        let se = text(&o.stderr);
        assert_eq!(o.status.code(), Some(1), "{se}");
        assert!(se.contains("is not authentik's at http://127.0.0.1:") && se.contains("refused"), "{se}");
        assert!(ak.seen().is_empty(), "{issuer}: authentik was asked");
        assert!(!b.out().exists());
    }
}

#[test]
fn domain_says_when_the_ui_cannot_be_read() {
    let b = Bare::new("unreachable");
    let ak = Authentik::start(vec![]);
    // A port nothing listens on.
    let closed = {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        format!("http://127.0.0.1:{}", l.local_addr().unwrap().port())
    };
    let o = b.run(&closed, &ak.url, &["--domain", "acme.example"]);
    let se = text(&o.stderr);
    assert_eq!(o.status.code(), Some(1), "{se}");
    assert!(se.contains("cannot read the installation from") && se.contains("trusting the system's CAs"), "{se}");
    assert!(se.contains("through the VPN"), "{se}");
    // A UI without the document (the page off, or older).
    let ui = Ui::start(404, "not found".into());
    let o = b.run(&ui.url, &ak.url, &["--domain", "acme.example"]);
    assert_eq!(o.status.code(), Some(1));
    assert!(text(&o.stderr).contains("answered 404"), "{}", text(&o.stderr));
    // Something else answering 200.
    let ui = Ui::start(200, "<html>".into());
    let o = b.run(&ui.url, &ak.url, &["--domain", "acme.example"]);
    assert_eq!(o.status.code(), Some(1));
    assert!(text(&o.stderr).contains("JSON"), "{}", text(&o.stderr));
    assert!(ak.seen().is_empty());
    assert!(!b.out().exists());
    b.ran_nothing_of_mainbus();
}

/// openssl s_server as the MainBus UI over TLS, its certificate for
/// 127.0.0.1 from a CA of its own, the document a file (-WWW).
struct TlsUi {
    url: String,
    dir: PathBuf,
    child: std::process::Child,
}

fn openssl(dir: &std::path::Path, args: &[&str]) {
    let o = Command::new("openssl").args(args).current_dir(dir).output().expect("openssl on PATH");
    assert!(o.status.success(), "openssl {args:?}: {}", text(&o.stderr));
}

impl TlsUi {
    fn start(name: &str, doc: &str) -> TlsUi {
        let dir = std::env::temp_dir().join(format!("mainbus-cli-kubeconfig-tls-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("www/kubectl")).unwrap();
        let ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1"];
        for ca in ["ca", "other"] {
            let (key, pem, subj) = (format!("{ca}.key"), format!("{ca}.pem"), format!("/CN={ca}"));
            let mut a = vec!["req", "-x509"];
            a.extend(ec);
            a.extend(["-keyout", &key, "-out", &pem, "-subj", &subj]);
            openssl(&dir, &a);
        }
        let mut a = vec!["req", "-x509", "-CA", "ca.pem", "-CAkey", "ca.key"];
        a.extend(ec);
        a.extend(["-keyout", "srv.key", "-out", "srv.pem", "-subj", "/CN=127.0.0.1"]);
        a.extend(["-addext", "subjectAltName=IP:127.0.0.1"]);
        openssl(&dir, &a);
        fs::write(dir.join("www/kubectl/cluster"), doc).unwrap();
        let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        let child = Command::new("openssl")
            .args(["s_server", "-quiet", "-WWW", "-cert", "../srv.pem", "-key", "../srv.key"])
            .arg("-accept")
            .arg(format!("127.0.0.1:{port}"))
            .current_dir(dir.join("www"))
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .unwrap();
        for _ in 0..100 {
            if std::net::TcpStream::connect(("127.0.0.1", port)).is_ok() {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        TlsUi { url: format!("https://127.0.0.1:{port}"), dir, child }
    }

    fn ca(&self, name: &str) -> String {
        self.dir.join(format!("{name}.pem")).display().to_string()
    }
}

impl Drop for TlsUi {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = fs::remove_dir_all(&self.dir);
    }
}

#[test]
fn domain_trusts_only_the_ca_named() {
    let ak = Authentik::start(vec![None]);
    let tls = TlsUi::start("ca", &cluster_doc(&format!("{}/application/o/kubernetes-device/", ak.url)));
    let b = Bare::new("ca");
    // Another CA than the UI's certificate's: curl refuses the handshake.
    let o = b.run(&tls.url, &ak.url, &["--domain", "acme.example", "--ca", &tls.ca("other")]);
    let se = text(&o.stderr);
    assert_eq!(o.status.code(), Some(1), "{se}");
    assert!(se.contains(&format!("trusting only {}", tls.ca("other"))), "{se}");
    assert!(se.contains("certificate") && se.contains("--ca <file>"), "{se}");
    assert!(ak.seen().is_empty());
    assert!(!b.out().exists());
    // Not a certificate at all: refused before anything is asked.
    let o =
        b.run(&tls.url, &ak.url, &["--domain", "acme.example", "--ca", &tls.dir.join("ca.key").display().to_string()]);
    assert_eq!(o.status.code(), Some(2));
    assert!(text(&o.stderr).contains("no PEM certificate"), "{}", text(&o.stderr));
    // The UI's own CA: the document is read, the sign-in done.
    let o = b.run(&tls.url, &ak.url, &["--domain", "acme.example", "--ca", &tls.ca("ca")]);
    assert!(o.status.success(), "{}\n{}", text(&o.stderr), text(&o.stdout));
    assert!(fs::read_to_string(b.out()).unwrap().contains("server: \"https://203.0.113.10:6443\""));
    b.ran_nothing_of_mainbus();
}
