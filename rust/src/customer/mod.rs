//! Writes customer namespaces to the customer repository and reads how
//! Flux applied them (ADR-0024, "Customer namespaces: self service through
//! Git"; the contract is platform/customer-namespaces/README.md, "What the
//! UI writes").
//!
//! The ValidatingAdmissionPolicies are the authority: the rules here only
//! tell the person early what the policy would refuse anyway.

mod forgejo;
mod kube;
mod quota;

pub use forgejo::{BRANCH, CreateError, Person, Repo};
pub use kube::{Kube, Status};
pub use quota::parse_quota;

use std::collections::BTreeMap;

/// The policy's pattern (platform/customer-namespaces/policy
/// /namespace.yaml): c- and a lowercase DNS label of 1 to 40 characters.
/// The tests check the policy has exactly this, and that `matches_name`
/// agrees with it.
pub const NAME_PATTERN: &str = "^c-[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?$";

/// NAME_PATTERN, by hand (no regular expression engine in the image).
fn matches_name(ns: &str) -> bool {
    let Some(name) = ns.strip_prefix("c-") else {
        return false;
    };
    let b = name.as_bytes();
    let edge = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    !b.is_empty() && b.len() <= 40 && edge(b[0]) && edge(b[b.len() - 1]) && b.iter().all(|&c| edge(c) || c == b'-')
}

/// The policy's platform names, which no customer namespace may take after
/// its c- (the tests check the list is the policy's).
pub const RESERVED: [&str; 28] = [
    "backup",
    "authentik",
    "forgejo",
    "headlamp",
    "mail-relay",
    "monitoring",
    "db",
    "vaultwarden",
    "vpn",
    "kubevirt",
    "cdi",
    "ci",
    "kube-system",
    "kube-public",
    "kube-node-lease",
    "default",
    "flux-system",
    "longhorn-system",
    "cnpg-system",
    "cert-manager",
    "auth",
    "git",
    "ssh-git",
    "console",
    "grafana",
    "pass",
    "ui",
    "api",
];

/// Turns what the person typed (the part after c-) into the namespace's
/// name, or says in plain words why the policy would refuse it.
pub fn namespace_name(input: &str) -> Result<String, String> {
    let name = input.trim();
    let ns = format!("c-{name}");
    if name.is_empty() {
        return Err("Enter a name.".to_string());
    }
    if !matches_name(&ns) {
        return Err("Use lowercase letters, digits and hyphens, 1 to 40 characters, \
                    starting and ending with a letter or digit."
            .to_string());
    }
    if name.starts_with("mainbus") {
        return Err("Names starting with mainbus are the platform's; choose another one.".to_string());
    }
    if RESERVED.contains(&name) {
        return Err("This name is a platform name; choose another one.".to_string());
    }
    Ok(ns)
}

/// What a new namespace gets: environment.yml customer_namespaces (quota
/// and container), through Flux variables into the UI's environment.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Quota {
    pub cpu: String,
    pub memory: String,
    pub storage: String,
    pub container_cpu: String,
    pub container_memory: String,
}

/// A Kubernetes quantity, without the exponent forms nobody writes here:
/// ^[0-9]+(\.[0-9]+)?(m|k|M|G|T|Ki|Mi|Gi|Ti)?$
fn is_quantity(v: &str) -> bool {
    let digits = v.bytes().take_while(u8::is_ascii_digit).count();
    if digits == 0 {
        return false;
    }
    let mut rest = &v[digits..];
    if let Some(frac) = rest.strip_prefix('.') {
        let n = frac.bytes().take_while(u8::is_ascii_digit).count();
        if n == 0 {
            return false;
        }
        rest = &frac[n..];
    }
    matches!(rest, "" | "m" | "k" | "M" | "G" | "T" | "Ki" | "Mi" | "Gi" | "Ti")
}

impl Quota {
    /// Refuses a value that is not a plain quantity, so nothing but a
    /// quantity ever lands in the YAML the UI writes.
    pub fn check(&self) -> Result<(), String> {
        for (k, v) in [
            ("cpu", &self.cpu),
            ("memory", &self.memory),
            ("storage", &self.storage),
            ("container cpu", &self.container_cpu),
            ("container memory", &self.container_memory),
        ] {
            if !is_quantity(v) {
                return Err(format!("quota {k} {v:?} is not a quantity"));
            }
        }
        Ok(())
    }
}

/// What the customer's developers may do in a new namespace (the form's
/// select): deploy, the default, or only read (Kubernetes' view, which
/// shows no Secrets).
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub enum Developers {
    #[default]
    Deploy,
    ReadOnly,
}

impl Developers {
    /// The form's value: nothing means the default; anything but the two
    /// values is an error, never a silent "deploy".
    pub fn from_form(v: &str) -> Result<Developers, String> {
        match v {
            "" | "deploy" => Ok(Developers::Deploy),
            "readonly" => Ok(Developers::ReadOnly),
            _ => Err("Choose what developers may do: can deploy, or read only.".to_string()),
        }
    }

    /// The built-in ClusterRole the customer-developers binding names. A
    /// RoleBinding's roleRef cannot be changed, so the binding's name
    /// carries the role: customer-developers-<role>.
    fn role(self) -> &'static str {
        match self {
            Developers::Deploy => "edit",
            Developers::ReadOnly => "view",
        }
    }
}

/// The five files of a new namespace, by their path in the repository. ns
/// must come from namespace_name and q must pass check. access.yaml (the
/// customer-admins binding) is the same whatever the developers may do; the
/// developers' and viewers' bindings are the separate team-access.yaml, so
/// that no later change rewrites access.yaml.
pub fn files(ns: &str, q: &Quota, developers: Developers) -> BTreeMap<String, String> {
    let dir = format!("namespaces/{ns}/");
    let mut out = BTreeMap::new();
    out.insert(
        format!("{dir}namespace.yaml"),
        format!(
            r#"---
# Written by the MainBus UI (platform/customer-namespaces/README.md).
apiVersion: v1
kind: Namespace
metadata:
  name: {ns}
  labels:
    mainbus.hardstaq.com/layer: customer
    pod-security.kubernetes.io/enforce: baseline
    pod-security.kubernetes.io/warn: restricted
  annotations:
    # Removing the directory from Git never deletes the namespace.
    kustomize.toolkit.fluxcd.io/prune: disabled
"#
        ),
    );
    out.insert(
        format!("{dir}quota.yaml"),
        format!(
            r#"---
apiVersion: v1
kind: ResourceQuota
metadata:
  name: customer-quota
  namespace: {ns}
spec:
  hard:
    requests.cpu: "{cpu}"
    requests.memory: "{mem}"
    limits.memory: "{mem}"
    requests.storage: "{storage}"
    services.loadbalancers: "0"
    services.nodeports: "0"
"#,
            cpu = q.cpu,
            mem = q.memory,
            storage = q.storage
        ),
    );
    out.insert(
        format!("{dir}limits.yaml"),
        format!(
            r#"---
apiVersion: v1
kind: LimitRange
metadata:
  name: customer-limits
  namespace: {ns}
spec:
  limits:
    - type: Container
      defaultRequest:
        cpu: "{cpu}"
        memory: "{mem}"
      default:
        memory: "{mem}"
"#,
            cpu = q.container_cpu,
            mem = q.container_memory
        ),
    );
    out.insert(
        format!("{dir}access.yaml"),
        format!(
            r#"---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-admins
  namespace: {ns}
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-admins
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: admin
"#
        ),
    );
    let role = developers.role();
    out.insert(
        format!("{dir}team-access.yaml"),
        format!(
            r#"---
# Who works in the namespace besides its administrators: the authentik group
# customer-developers (Kubernetes' built-in {role}) and customer-viewers
# (view, which shows no Secrets and allows no exec). The bindings'
# names carry the role, because a RoleBinding's roleRef cannot change. To
# keep developers out of this namespace, the operator commits this file
# without the first binding; MainBus never rewrites it.
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-developers-{role}
  namespace: {ns}
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-developers
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: {role}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: customer-viewers-view
  namespace: {ns}
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: oidc:customer-viewers
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: view
"#
        ),
    );
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The repository's root, for the files the tests compare with.
    fn repo_file(path: &str) -> String {
        let p = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(path);
        std::fs::read_to_string(&p).unwrap_or_else(|e| panic!("{}: {e}", p.display()))
    }

    #[test]
    fn namespace_names() {
        let forty = "a".repeat(40);
        for (input, want) in [
            ("shop", "c-shop".to_string()),
            ("a", "c-a".to_string()),
            ("web-2", "c-web-2".to_string()),
            ("  shop ", "c-shop".to_string()),
            (forty.as_str(), format!("c-{forty}")),
        ] {
            assert_eq!(namespace_name(input), Ok(want), "{input:?}");
        }
        let forty_one = "a".repeat(41);
        for input in [
            "",
            "Shop",
            "-shop",
            "shop-",
            "a_b",
            "a.b",
            forty_one.as_str(),
            "mainbus",
            "mainbus-x",
            "ui",
            "kube-system",
            "forgejo",
            "api",
            "c-",
        ] {
            assert!(namespace_name(input).is_err(), "{input:?} was accepted");
        }
    }

    /// The policy is the authority; the UI must refuse exactly what it
    /// refuses, so the person learns it before the commit.
    #[test]
    fn rules_match_the_policy() {
        let policy = repo_file("platform/customer-namespaces/policy/namespace.yaml");
        assert!(
            policy.contains(&format!("matches('{NAME_PATTERN}')")),
            "the policy's name pattern is not {NAME_PATTERN}"
        );
        let list = policy
            .split("substring(2) in [")
            .nth(1)
            .and_then(|s| s.split(']').next())
            .expect("no reserved list in the policy");
        let mut from_policy: Vec<&str> = list.split('\'').skip(1).step_by(2).collect();
        let mut ours: Vec<&str> = RESERVED.to_vec();
        from_policy.sort();
        ours.sort();
        assert_eq!(from_policy, ours, "reserved names differ");
    }

    /// matches_name is NAME_PATTERN: the pattern's edges, one by one.
    #[test]
    fn matches_name_is_the_pattern() {
        for ok in ["c-a", "c-0", "c-a-b", "c-a--b", "c-9z"] {
            assert!(matches_name(ok), "{ok}");
        }
        let long = format!("c-{}", "a".repeat(41));
        for bad in ["c-", "c--a", "c-a-", "c-A", "x-a", "c-a_b", "c-é", long.as_str(), "cc-a"] {
            assert!(!matches_name(bad), "{bad}");
        }
    }

    fn test_quota() -> Quota {
        Quota {
            cpu: "2".into(),
            memory: "4Gi".into(),
            storage: "20Gi".into(),
            container_cpu: "50m".into(),
            container_memory: "128Mi".into(),
        }
    }

    fn strip_comments(s: &str) -> String {
        s.lines()
            .filter(|l| {
                let t = l.trim();
                !(t.is_empty() || t.starts_with('#') || t == "---")
            })
            .collect::<Vec<_>>()
            .join("\n")
    }

    /// The UI writes what the lab's example is (platform/forgejo
    /// /customer-objects/example), the contract in
    /// platform/customer-namespaces/README.md.
    #[test]
    fn files_match_the_example() {
        let files = files("c-example", &test_quota(), Developers::Deploy);
        assert_eq!(files.len(), 5);
        let vars = [
            ("${customer_quota_cpu}", "2"),
            ("${customer_quota_memory}", "4Gi"),
            ("${customer_quota_storage}", "20Gi"),
            ("${customer_container_cpu}", "50m"),
            ("${customer_container_memory}", "128Mi"),
        ];
        for f in ["namespace.yaml", "quota.yaml", "limits.yaml", "access.yaml", "team-access.yaml"] {
            let mut want = repo_file(&format!("platform/forgejo/customer-objects/example/{f}"));
            for (k, v) in vars {
                want = want.replace(k, v);
            }
            let got = files.get(&format!("namespaces/c-example/{f}")).unwrap_or_else(|| panic!("no file {f}"));
            assert_eq!(strip_comments(got), strip_comments(&want), "{f}");
        }
    }

    /// "Developers: read only" changes the developers' binding and nothing
    /// else: view instead of edit (so no Secrets), under
    /// the name that says so (a RoleBinding's roleRef cannot change, so the
    /// name carries the role). access.yaml is the same for both.
    #[test]
    fn read_only_developers_get_view() {
        let deploy = files("c-web", &test_quota(), Developers::Deploy);
        let read = files("c-web", &test_quota(), Developers::ReadOnly);
        assert_eq!(deploy.len(), 5);
        assert_eq!(read.len(), 5);
        for f in ["namespace.yaml", "quota.yaml", "limits.yaml", "access.yaml"] {
            let k = format!("namespaces/c-web/{f}");
            assert_eq!(deploy[&k], read[&k], "{f} depends on the developers' choice");
        }
        let d = &deploy["namespaces/c-web/team-access.yaml"];
        let r = &read["namespaces/c-web/team-access.yaml"];
        for (text, dev_name, dev_role) in
            [(d, "customer-developers-edit", "edit"), (r, "customer-developers-view", "view")]
        {
            assert_eq!(
                role_bindings(text),
                vec![
                    (dev_name.to_string(), "oidc:customer-developers".to_string(), dev_role.to_string()),
                    ("customer-viewers-view".to_string(), "oidc:customer-viewers".to_string(), "view".to_string()),
                ],
                "{text}"
            );
            assert_eq!(text.matches("namespace: c-web\n").count(), 2, "{text}");
        }
        assert!(!r.contains("edit") && !r.contains("customer-developers-edit"), "read only still names edit: {r}");
    }

    /// (name, subject, role) of every RoleBinding in a file the UI writes,
    /// read by hand (no YAML engine in the image).
    fn role_bindings(text: &str) -> Vec<(String, String, String)> {
        text.split("\n---\n")
            .filter(|d| d.contains("kind: RoleBinding"))
            .map(|d| {
                let value = |key: &str| {
                    d.lines()
                        .find_map(|l| l.trim().strip_prefix(key))
                        .unwrap_or_else(|| panic!("no {key} in {d}"))
                        .trim()
                        .to_string()
                };
                // The subject's name is the one under subjects:, the role's
                // the last name: in the document.
                let subject =
                    d.split("subjects:").nth(1).and_then(|s| s.lines().find_map(|l| l.trim().strip_prefix("name:")));
                (
                    value("name:"),
                    subject.expect("subject").trim().to_string(),
                    d.rsplit("name:").next().unwrap().trim().to_string(),
                )
            })
            .collect()
    }

    #[test]
    fn developers_choice_from_the_form() {
        assert_eq!(Developers::from_form(""), Ok(Developers::Deploy));
        assert_eq!(Developers::from_form("deploy"), Ok(Developers::Deploy));
        assert_eq!(Developers::from_form("readonly"), Ok(Developers::ReadOnly));
        for bad in ["edit", "Deploy", "read only", "none", "admin"] {
            assert!(Developers::from_form(bad).is_err(), "{bad:?} was accepted");
        }
    }

    #[test]
    fn quota_check() {
        test_quota().check().expect("check");
        let mut q = test_quota();
        q.cpu = String::new();
        assert!(q.check().is_err());
        let mut q = test_quota();
        q.cpu = "2\"\nx: y".into();
        assert!(q.check().is_err());
        let mut q = test_quota();
        q.memory = "4 Gi".into();
        assert!(q.check().is_err());
        for (v, ok) in [("1.5", true), ("500m", true), ("1.", false), (".5", false), ("1e3", false), ("2Pi", false)] {
            assert_eq!(is_quantity(v), ok, "{v}");
        }
    }
}
