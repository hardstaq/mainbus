//! The Job of one CI job and the Secret with its runner's token, as the
//! spawner creates them in mainbus-ci (platform/ci-runners/README.md, "The
//! job pod"). The
//! reference copy of the Job, rendered with placeholders, is
//! platform/ci-runners/job-pod.yaml: the test `reference_file` holds this
//! template to it byte for byte, and mainbus test (tests/render/validate.py)
//! checks the file against the ADR's rules. Change one, render the other
//! (`cargo test` prints the new text when they differ).
//!
//! The pod: the `job` container runs `forgejo-runner one-job` for one job
//! attempt (its handle) with the host executor, under RuntimeDefault, no
//! privilege escalation, no capability; rootless BuildKit is a sidecar (an
//! init container that keeps running, so the pod ends with the job, and
//! whose startup probe makes the job wait for it), the only container that
//! names the CI seccomp profile, with procMount Unmasked and the subuid and
//! subgid range of the ConfigMap buildkit-subid inside the pod's own user
//! namespace (hostUsers: false). The pod, not a container, has the SELinux
//! type container_engine_t and an MCS level of its own (mcs_level), so
//! both containers and the pod's emptyDirs share one label. A Job owns the pod, so a drain evicts it and Kubernetes never runs it
//! again (backoffLimit 0).

use serde_json::{Value, json};

/// The CI seccomp profile under the kubelet's seccomp directory
/// (ansible/roles/rke2_server/files).
pub const SECCOMP_PROFILE: &str = "mainbus-ci-buildkit.json";
/// The job pod's SELinux type: container-selinux's type for a container
/// engine inside a container, which may mount the proc of its build steps
/// (under container_t, runc's mount of /proc is denied); still confined,
/// and allowed by Pod Security baseline. Set on the pod with an explicit
/// level (mcs_level), never on a container: given a type without a level,
/// containerd gives every container a random MCS level of its own, so
/// BuildKit could not use the socket's emptyDir. Both containers run as
/// this type, since container_t may not connect to a socket of
/// container_engine_t (ADR-0042).
pub const SELINUX_TYPE: &str = "container_engine_t";
/// The MCS categories a level draws from (c0 to c1023) and the number of
/// pairs of two distinct ones, 1024 * 1023 / 2.
pub const MCS_CATEGORIES: u64 = 1024;
pub const MCS_PAIRS: u64 = MCS_CATEGORIES * (MCS_CATEGORIES - 1) / 2;
/// The PriorityClass of the customer layer (-1000, never preempts).
pub const PRIORITY_CLASS: &str = "mainbus-customer";
/// BuildKit's socket, on an emptyDir both containers mount.
pub const SOCKET_DIR: &str = "/run/ci";
pub const SOCKET: &str = "unix:///run/ci/buildkitd.sock";
/// BuildKit's state, on an emptyDir with a sizeLimit, given as --root: the
/// pod's own path rather than the rootless image's home directory.
pub const STATE_DIR: &str = "/var/lib/ci-buildkit";
/// Where the job container reads its runner token (the Secret).
pub const TOKEN_DIR: &str = "/run/runner";
/// The runner's configuration files (the ConfigMap runner-config): with the
/// shared cache server, or with a cache of the job's own.
pub const CONFIG_SHARED_CACHE: &str = "/etc/runner/config.yaml";
pub const CONFIG_OWN_CACHE: &str = "/etc/runner/config-own-cache.yaml";
/// The label every runner of mainbus-ci registers with: the name customers
/// write in runs-on, and the host executor.
pub const RUNNER_LABEL: &str = "mainbus:host";
/// The objects' labels; the spawner lists its Jobs by the first two.
pub const LABEL_NAME: (&str, &str) = ("app.kubernetes.io/name", "ci-job");
pub const LABEL_MANAGED_BY: (&str, &str) = ("app.kubernetes.io/managed-by", "runner-spawner");
pub const LABEL_PART_OF: (&str, &str) = ("app.kubernetes.io/part-of", "ci-runners");
/// The annotations that tie a Job to its Forgejo job and runner.
pub const ANN_ORG: &str = "mainbus.hardstaq.com/ci-org";
pub const ANN_HANDLE: &str = "mainbus.hardstaq.com/ci-handle";
pub const ANN_RUNNER_ID: &str = "mainbus.hardstaq.com/ci-runner-id";

/// What one container requests: CPU and memory, and the memory limit (no
/// CPU limit, as elsewhere in MainBus). Ephemeral storage is fixed here:
/// the namespace's quota is computed from these (platform/ci-runners,
/// quota.yaml).
#[derive(Clone, Debug, PartialEq)]
pub struct Sizes {
    pub cpu: String,
    pub memory: String,
    pub memory_limit: String,
}

/// Ephemeral storage, requested and limit, of the job container and of
/// BuildKit; BuildKit's limit covers its state's sizeLimit, since the
/// kubelet evicts a pod whose emptyDirs and containers together pass its
/// containers' limits.
pub const JOB_EPHEMERAL: (&str, &str) = ("1Gi", "4Gi");
pub const BUILDKIT_EPHEMERAL: (&str, &str) = ("2Gi", "12Gi");
pub const BUILDKIT_STATE_LIMIT: &str = "10Gi";

/// What every job pod shares: the installation's values.
#[derive(Clone, Debug)]
pub struct Settings {
    pub namespace: String,
    /// https://git.<domain>: the runner reaches Forgejo through Traefik,
    /// never through Forgejo's in-cluster Service.
    pub forgejo_url: String,
    pub job_image: String,
    pub buildkit_image: String,
    pub job: Sizes,
    pub buildkit: Sizes,
    /// The Job and its pod are deleted this long after the job.
    pub ttl_seconds: i64,
    /// The Job fails after this long, a pod that never started included:
    /// the runner's own job timeout (3 h) and a margin.
    pub deadline_seconds: i64,
}

/// One job attempt to run: its organisation, Forgejo's handle for it, and
/// the ephemeral runner registered for it.
#[derive(Clone, Debug)]
pub struct Request {
    /// The Job's and the Secret's name (name_for).
    pub name: String,
    pub org: String,
    pub handle: String,
    pub runner_id: i64,
    pub runner_uuid: String,
    /// The shared cache server, or a cache of the job's own: the shared one
    /// only while the spawner serves a single organisation (README.md,
    /// "Cache"), since a job can read its secret.
    pub shared_cache: bool,
}

fn hex16(parts: &str) -> String {
    let d = ring::digest::digest(&ring::digest::SHA256, parts.as_bytes());
    d.as_ref()[..8].iter().map(|b| format!("{b:02x}")).collect()
}

/// The name of the Job and its Secret for one try at a job attempt:
/// ci-<16 hex of SHA-256 over the organisation, the handle and the id of
/// the runner registered for the try>. A handle is opaque and an
/// organisation name may hold characters a Kubernetes name may not, so
/// neither is used as it is; the runner's id (Forgejo never reuses one)
/// makes every try's name new, so a try never meets the leftovers of the
/// one before.
pub fn name_for(org: &str, handle: &str, runner_id: i64) -> String {
    format!("ci-{}", hex16(&format!("{org}\n{handle}\n{runner_id}")))
}

/// The pod's MCS level, s0:cA,cB with A < B, two distinct categories of c0
/// to c1023: one of the 523,776 pairs, drawn from SHA-256 over the Job's
/// name (new for every try, name_for) behind a prefix of its own, so a Job
/// always gets the same level and two Jobs almost always different ones.
/// The digest's first 8 bytes modulo the number of pairs (a bias below 1 in
/// 10^13) are the pair's index in lexicographic order. Two pods may still
/// draw the same pair (about 1 in 523,776 for any two), and then only their
/// user namespaces separate them.
pub fn mcs_level(name: &str) -> String {
    let d = ring::digest::digest(&ring::digest::SHA256, format!("mcs-level\n{name}").as_bytes());
    let (a, b) = mcs_pair(u64::from_be_bytes(d.as_ref()[..8].try_into().expect("8 bytes")) % MCS_PAIRS);
    format!("s0:c{a},c{b}")
}

/// The pair (A, B), A < B, at index k (below MCS_PAIRS) of all pairs in
/// lexicographic order: (0, 1), (0, 2) ... (0, 1023), (1, 2) ... (1022, 1023).
fn mcs_pair(mut k: u64) -> (u64, u64) {
    let mut a = 0;
    // The pairs that start with A: one for every larger category.
    while k >= MCS_CATEGORIES - 1 - a {
        k -= MCS_CATEGORIES - 1 - a;
        a += 1;
    }
    (a, a + 1 + k)
}

/// The name of the runner registered for a job attempt (every try's):
/// mainbus-ci-<16 hex of SHA-256 over the organisation and the handle>.
pub fn runner_name_for(org: &str, handle: &str) -> String {
    format!("{}{}", crate::ci::RUNNER_PREFIX, hex16(&format!("{org}\n{handle}")))
}

fn labels() -> Value {
    json!({
        LABEL_NAME.0: LABEL_NAME.1,
        LABEL_MANAGED_BY.0: LABEL_MANAGED_BY.1,
        LABEL_PART_OF.0: LABEL_PART_OF.1,
    })
}

fn resources(s: &Sizes, ephemeral: (&str, &str)) -> Value {
    json!({
        "requests": {"cpu": s.cpu, "memory": s.memory, "ephemeral-storage": ephemeral.0},
        "limits": {"memory": s.memory_limit, "ephemeral-storage": ephemeral.1},
    })
}

/// The Job of one job attempt.
pub fn job(s: &Settings, r: &Request) -> Value {
    let job_args = json!([
        "one-job",
        "--config",
        if r.shared_cache { CONFIG_SHARED_CACHE } else { CONFIG_OWN_CACHE },
        "--url",
        s.forgejo_url,
        "--uuid",
        r.runner_uuid,
        "--token-url",
        format!("file://{TOKEN_DIR}/token"),
        "--handle",
        r.handle,
        "--label",
        RUNNER_LABEL,
    ]);
    // mainbus-ca, for Forgejo and its registry at git.<domain>: Go reads
    // every file of SSL_CERT_DIR; the job image's entrypoint adds the same
    // file to the bundle git, curl and Node.js read.
    let ca_mount = json!({"name": "mainbus-ca", "mountPath": "/run/mainbus-ca", "readOnly": true});
    // The shared cache's secret only with the shared cache.
    let mut job_mounts = vec![
        json!({"name": "socket", "mountPath": SOCKET_DIR}),
        json!({"name": "token", "mountPath": TOKEN_DIR, "readOnly": true}),
        json!({"name": "config", "mountPath": "/etc/runner", "readOnly": true}),
    ];
    let mut volumes = vec![
        json!({"name": "socket", "emptyDir": {"sizeLimit": "1Mi"}}),
        json!({"name": "state", "emptyDir": {"sizeLimit": BUILDKIT_STATE_LIMIT}}),
        json!({"name": "subid", "configMap": {"name": "buildkit-subid"}}),
        json!({"name": "token", "secret": {"secretName": r.name, "defaultMode": 0o444}}),
        json!({"name": "config", "configMap": {"name": "runner-config"}}),
    ];
    if r.shared_cache {
        job_mounts.push(json!({"name": "cache", "mountPath": "/run/runner-cache", "readOnly": true}));
        volumes.push(json!({"name": "cache", "secret": {
            "secretName": "runner-cache",
            "defaultMode": 0o444,
            "items": [{"key": "secret", "path": "secret"}],
        }}));
    }
    job_mounts.push(ca_mount.clone());
    volumes.push(json!({"name": "mainbus-ca", "secret": {
        "secretName": "ci-runners-tls",
        "items": [{"key": "ca.crt", "path": "ca.crt"}],
    }}));
    json!({
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": r.name,
            "namespace": s.namespace,
            "labels": labels(),
            "annotations": {ANN_ORG: r.org, ANN_HANDLE: r.handle, ANN_RUNNER_ID: r.runner_id.to_string()},
        },
        "spec": {
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": s.ttl_seconds,
            "activeDeadlineSeconds": s.deadline_seconds,
            "template": {
                "metadata": {"labels": labels()},
                "spec": {
                    "restartPolicy": "Never",
                    "hostUsers": false,
                    "automountServiceAccountToken": false,
                    "enableServiceLinks": false,
                    "priorityClassName": PRIORITY_CLASS,
                    "securityContext": {
                        "seLinuxOptions": {"type": SELINUX_TYPE, "level": mcs_level(&r.name)},
                    },
                    "initContainers": [{
                        "name": "buildkit",
                        "image": s.buildkit_image,
                        "restartPolicy": "Always",
                        "args": ["--addr", SOCKET, "--root", STATE_DIR],
                        "env": [{"name": "SSL_CERT_DIR", "value": "/etc/ssl/certs:/run/mainbus-ca"}],
                        "startupProbe": {
                            "exec": {"command": ["buildctl", "--addr", SOCKET, "debug", "workers"]},
                            "periodSeconds": 2,
                            "failureThreshold": 60,
                        },
                        "securityContext": {
                            "runAsUser": 1000,
                            "runAsGroup": 1000,
                            "procMount": "Unmasked",
                            "seccompProfile": {"type": "Localhost", "localhostProfile": SECCOMP_PROFILE},
                        },
                        "resources": resources(&s.buildkit, BUILDKIT_EPHEMERAL),
                        "volumeMounts": [
                            {"name": "socket", "mountPath": SOCKET_DIR},
                            {"name": "state", "mountPath": STATE_DIR},
                            {"name": "subid", "mountPath": "/etc/subuid", "subPath": "subid", "readOnly": true},
                            {"name": "subid", "mountPath": "/etc/subgid", "subPath": "subid", "readOnly": true},
                            ca_mount,
                        ],
                    }],
                    "containers": [{
                        "name": "job",
                        "image": s.job_image,
                        "args": job_args,
                        "env": [{"name": "BUILDKIT_HOST", "value": SOCKET}],
                        "securityContext": {
                            "runAsUser": 1000,
                            "runAsGroup": 1000,
                            "allowPrivilegeEscalation": false,
                            "capabilities": {"drop": ["ALL"]},
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "resources": resources(&s.job, JOB_EPHEMERAL),
                        "volumeMounts": job_mounts,
                    }],
                    "volumes": volumes,
                },
            },
        },
    })
}

/// The Secret with the runner's token, owned by its Job (uid), so the
/// garbage collector deletes it with the Job. Created after the Job: its
/// pod waits for the volume until it exists.
pub fn secret(s: &Settings, r: &Request, job_uid: &str, token: &str) -> Value {
    json!({
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": r.name,
            "namespace": s.namespace,
            "labels": labels(),
            "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job", "name": r.name, "uid": job_uid}],
        },
        "type": "Opaque",
        "stringData": {"token": token},
    })
}

#[cfg(test)]
pub(crate) fn placeholder_settings() -> Settings {
    Settings {
        namespace: "mainbus-ci".into(),
        forgejo_url: "https://git.<domain>".into(),
        job_image: "git.<domain>/mainbus-operator/ci-job:<version>@<digest>".into(),
        buildkit_image: "docker.io/moby/buildkit:<toolchain.buildkit>-rootless@<digest>".into(),
        job: Sizes { cpu: "500m".into(), memory: "1Gi".into(), memory_limit: "2Gi".into() },
        buildkit: Sizes { cpu: "500m".into(), memory: "1Gi".into(), memory_limit: "3Gi".into() },
        ttl_seconds: 600,
        deadline_seconds: 11700,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const REFERENCE: &str = include_str!("../../../platform/ci-runners/job-pod.yaml");
    /// The reference file's own comment, above the rendered Job.
    const HEADER_END: &str = "\n---\n";

    fn placeholder_request() -> Request {
        Request {
            name: "ci-<16 hex>".into(),
            org: "<org>".into(),
            handle: "<handle>".into(),
            runner_id: 0,
            runner_uuid: "<uuid>".into(),
            shared_cache: true,
        }
    }

    /// platform/ci-runners/job-pod.yaml is this template, rendered with
    /// placeholders, under its comment.
    #[test]
    fn reference_file() {
        let rendered = crate::backups::yaml::to_yaml(&[job(&placeholder_settings(), &placeholder_request())]);
        let body = REFERENCE.split_once(HEADER_END).map(|(_, b)| format!("---\n{b}")).unwrap_or_default();
        assert!(
            body == rendered,
            "platform/ci-runners/job-pod.yaml is not the template; below its comment it should be:\n{rendered}"
        );
    }

    #[test]
    fn names_are_stable_short_and_valid() {
        let a = name_for("acme", "h-1", 7);
        assert_eq!(a, name_for("acme", "h-1", 7));
        assert_ne!(a, name_for("acme", "h-2", 7));
        assert_ne!(a, name_for("acme", "h-1", 8), "every try its own name");
        assert_ne!(a, name_for("acm", "e\nh-1", 7));
        assert_eq!(a.len(), 19);
        assert!(a.starts_with("ci-") && a[3..].bytes().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
        let r = runner_name_for("acme", "h-1");
        assert_eq!(r, runner_name_for("acme", "h-1"));
        assert_ne!(r, runner_name_for("acme", "h-2"));
        assert!(r.starts_with(crate::ci::RUNNER_PREFIX) && r.len() == crate::ci::RUNNER_PREFIX.len() + 16);
    }

    /// The categories of a level: (A, B) from s0:cA,cB, digits only, no
    /// leading zero.
    fn categories(level: &str) -> (u64, u64) {
        let (a, b) = level.strip_prefix("s0:c").and_then(|l| l.split_once(",c")).expect(level);
        for n in [a, b] {
            assert!(!n.is_empty() && n.bytes().all(|c| c.is_ascii_digit()), "{level}");
            assert!(n == "0" || !n.starts_with('0'), "{level}");
        }
        (a.parse().unwrap(), b.parse().unwrap())
    }

    /// Every Job's level: stable, s0:cA,cB with A < B <= 1023, its own for
    /// almost every name, and spread over the categories.
    #[test]
    fn mcs_levels() {
        let l = mcs_level("ci-0123456789abcdef");
        assert_eq!(l, mcs_level("ci-0123456789abcdef"));
        assert_ne!(l, mcs_level("ci-0123456789abcdee"));
        let mut seen = std::collections::HashSet::new();
        let (mut low, mut high) = (u64::MAX, 0);
        for i in 0..20000 {
            let name = name_for("acme", &format!("h-{i}"), i);
            let level = mcs_level(&name);
            assert_eq!(level, mcs_level(&name));
            let (a, b) = categories(&level);
            assert!(a < b && b < MCS_CATEGORIES, "{level}");
            low = low.min(a);
            high = high.max(b);
            seen.insert(level);
        }
        // 20,000 draws of 523,776 pairs: about 380 collide.
        assert!(seen.len() > 19000, "{}", seen.len());
        assert!(low < 10 && high > 1013, "{low} {high}");
        // Every index its own pair, in order, from (0, 1) to (1022, 1023).
        assert_eq!(MCS_PAIRS, 523_776);
        assert_eq!(mcs_pair(0), (0, 1));
        assert_eq!(mcs_pair(1022), (0, 1023));
        assert_eq!(mcs_pair(1023), (1, 2));
        assert_eq!(mcs_pair(MCS_PAIRS - 1), (1022, 1023));
        let mut prev = mcs_pair(0);
        for k in (1..MCS_PAIRS).step_by(997) {
            let p = mcs_pair(k);
            assert!(p > prev && p.0 < p.1 && p.1 < MCS_CATEGORIES, "{k} {p:?}");
            prev = p;
        }
    }

    /// Serving more than one organisation: no shared cache, so nothing of
    /// its secret in the pod, and the runner's configuration without it.
    #[test]
    fn a_cache_of_its_own() {
        let s = placeholder_settings();
        let r = Request { shared_cache: false, ..placeholder_request() };
        let j = job(&s, &r);
        let spec = &j["spec"]["template"]["spec"];
        let text = j.to_string();
        assert!(!text.contains("runner-cache"), "{text}");
        let args = spec["containers"][0]["args"].as_array().unwrap();
        assert_eq!(args[2], CONFIG_OWN_CACHE);
        let shared = job(&s, &placeholder_request());
        assert_eq!(shared["spec"]["template"]["spec"]["containers"][0]["args"][2], CONFIG_SHARED_CACHE);
        // Apart from the cache, the same pod.
        let names = |v: &Value| -> Vec<String> {
            v.as_array().unwrap().iter().map(|m| m["name"].as_str().unwrap().to_string()).collect()
        };
        assert_eq!(names(&spec["volumes"]), ["socket", "state", "subid", "token", "config", "mainbus-ca"]);
        assert_eq!(
            names(&shared["spec"]["template"]["spec"]["volumes"]),
            ["socket", "state", "subid", "token", "config", "cache", "mainbus-ca"]
        );
    }

    #[test]
    fn the_pod_follows_adr_0042() {
        let s = placeholder_settings();
        let j = job(&s, &placeholder_request());
        let spec = &j["spec"]["template"]["spec"];
        assert_eq!(j["spec"]["backoffLimit"], 0);
        assert_eq!(spec["hostUsers"], false);
        assert_eq!(spec["automountServiceAccountToken"], false);
        assert_eq!(spec["priorityClassName"], PRIORITY_CLASS);
        // The pod's security context: its SELinux type and level alone, no
        // pod-wide seccomp profile.
        let r = placeholder_request();
        assert_eq!(
            spec["securityContext"],
            json!({"seLinuxOptions": {"type": "container_engine_t", "level": mcs_level(&r.name)}})
        );
        let bk = &spec["initContainers"][0];
        assert_eq!(bk["restartPolicy"], "Always");
        assert_eq!(bk["securityContext"]["seccompProfile"]["localhostProfile"], SECCOMP_PROFILE);
        assert_eq!(bk["securityContext"]["procMount"], "Unmasked");
        let jc = &spec["containers"][0];
        assert_eq!(jc["securityContext"]["seccompProfile"]["type"], "RuntimeDefault");
        assert_eq!(jc["securityContext"]["allowPrivilegeEscalation"], false);
        assert_eq!(jc["securityContext"]["capabilities"]["drop"], json!(["ALL"]));
        for c in [bk, jc] {
            assert!(c["securityContext"].get("seLinuxOptions").is_none(), "only the pod's: {c}");
        }
        for v in spec["volumes"].as_array().unwrap() {
            if let Some(e) = v.get("emptyDir") {
                assert!(e.get("sizeLimit").is_some(), "{v}");
            }
        }
        for c in [bk, jc] {
            assert!(c["resources"]["requests"].get("ephemeral-storage").is_some());
            assert!(c["resources"]["limits"].get("ephemeral-storage").is_some());
            assert!(c["resources"]["limits"].get("cpu").is_none(), "no CPU limit");
        }
    }

    #[test]
    fn the_secret_belongs_to_its_job() {
        let s = placeholder_settings();
        let r = placeholder_request();
        let sec = secret(&s, &r, "uid-1", "tok");
        assert_eq!(sec["metadata"]["ownerReferences"][0]["uid"], "uid-1");
        assert_eq!(sec["metadata"]["ownerReferences"][0]["kind"], "Job");
        assert_eq!(sec["stringData"]["token"], "tok");
        assert_eq!(
            sec["metadata"]["name"],
            job(&s, &r)["spec"]["template"]["spec"]["volumes"][3]["secret"]["secretName"]
        );
    }
}
