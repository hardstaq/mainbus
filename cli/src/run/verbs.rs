//! bin/mainbus's verbs, each as it was: its arguments, its checks before
//! the lock (so a run that would be refused never asks for a code or a
//! hardware key touch), the lock, the code, the playbook.

use std::path::Path;
use std::process::Stdio;

use super::marker::{Markers, Phase};
use super::stage::reason_extra;
use super::{Exit, Run, Step, fail, interrupted};

/// The provider of the environment (ADR-0038, ADR-0046): hcloud with an
/// hcloud section, aws with an aws section, libvirt otherwise; more than one
/// is refused. A file that names neither hcloud nor aws: is libvirt without
/// starting Python.
const PROVIDER: &str = r#"
import sys, yaml
with open(sys.argv[1]) as f:
    doc = yaml.safe_load(f) or {}
env = ((doc.get("all") or {}).get("vars") or {}).get("mainbus_env") or {}
if env.get("libvirt") and env.get("hcloud"):
    sys.exit(f"{sys.argv[1]} has both a libvirt and an hcloud section: one provider per environment (ADR-0038).")
given = [p for p in ("libvirt", "hcloud", "aws") if env.get(p)]
if len(given) > 1:
    sys.exit(f"{sys.argv[1]} has more than one provider section ({', '.join(given)}): one provider per environment,"
             " libvirt, hcloud or aws (ADR-0038, ADR-0046).")
print("hcloud" if env.get("hcloud") else "aws" if env.get("aws") else "libvirt")
"#;

/// The URI and VM prefix the playbooks use, from the environment's libvirt
/// section.
const LIBVIRT: &str = r#"
import sys, yaml
with open(sys.argv[1]) as f:
    doc = yaml.safe_load(f) or {}
lv = ((doc.get("all") or {}).get("vars") or {}).get("mainbus_env", {}).get("libvirt")
if not lv:
    sys.exit(f"{sys.argv[1]} has no libvirt section: the nodes of this environment are not VMs here.")
print(lv["uri"], lv["vm_prefix"], sep="\t")
"#;

/// For test-full, separated by \x1f: the stage (a missing key is prod),
/// yes when the nodes are VMs here, the ref Flux reads the code at, the
/// release, and the last host of rke2_servers, its groups resolved the way
/// Ansible nests them.
const FACTS: &str = r#"
import sys, yaml
with open(sys.argv[1]) as f:
    top = (yaml.safe_load(f) or {}).get("all") or {}
env = (top.get("vars") or {}).get("mainbus_env") or {}
groups = {}
def walk(children):
    for name, group in (children or {}).items():
        group = group or {}
        entry = groups.setdefault(name, {"hosts": [], "children": []})
        entry["hosts"] += [h for h in (group.get("hosts") or {}) if h not in entry["hosts"]]
        entry["children"] += [c for c in (group.get("children") or {}) if c not in entry["children"]]
        walk(group.get("children"))
walk(top.get("children"))
def hosts(name, seen=()):
    if name in seen or name not in groups:
        return []
    out = list(groups[name]["hosts"])
    for child in groups[name]["children"]:
        out += [h for h in hosts(child, seen + (name,)) if h not in out]
    return out
servers = hosts("rke2_servers")
print(env.get("stage") or "prod", "yes" if env.get("libvirt") else "no",
      (env.get("code") or {}).get("ref", ""), env.get("release", ""),
      servers[-1] if servers else "", sep="\x1f")
"#;

/// A host name, as it goes into -e.
pub fn node_name(s: &str) -> bool {
    let mut b = s.bytes();
    b.next().is_some_and(|c| c.is_ascii_alphanumeric())
        && b.all(|c| c.is_ascii_alphanumeric() || c == b'.' || c == b'-')
}

/// A branch name as test-full --ref takes it (before git's check).
fn branch_shape(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_alphanumeric() || b"._/-".contains(&b))
}

/// Shell export lines for `eval "$(mainbus env ...)"`, POSIX-quoted so paths
/// with spaces or shell metacharacters cannot break eval or run commands.
fn env_export_lines(kubeconfig: &str, bin: &str) -> String {
    let mut out = format!("export KUBECONFIG={}\n", crate::shell_quote(kubeconfig));
    if !bin.is_empty() {
        out.push_str(&format!("export PATH={}:$PATH\n", crate::shell_quote(bin)));
    }
    out
}

fn strs(v: &[&str]) -> Vec<String> {
    v.iter().map(|s| (*s).to_string()).collect()
}

/// What `mainbus purge --logs-bucket` is asked, for its refusals (frame form:
/// `down <env> --purge --logs-bucket [--logs-bucket-pre]`).
pub struct LogsBucketAsk<'a> {
    pub env: &'a str,
    pub provider: &'a str,
    /// The environment's stage as the resolver reads it: a missing or
    /// unknown one counts as prod.
    pub stage: &'a str,
    pub purge: bool,
    pub logs_bucket: bool,
    pub logs_bucket_pre: bool,
    pub force: bool,
}

/// The first reason the logs bucket is not deleted, judged before the lock
/// and the typed code, so a refused run asks nothing and decrypts nothing.
/// The order is the order of the messages: the flags, the provider, --force,
/// stage prod (and any stage but lab or pre), stage pre without its flag.
pub fn logs_bucket_refusal(a: &LogsBucketAsk) -> Option<String> {
    let env = a.env;
    if a.logs_bucket && !a.purge {
        return Some("--logs-bucket only goes with --purge".to_string());
    }
    if a.logs_bucket_pre && !a.logs_bucket {
        return Some("--logs-bucket-pre only goes with --logs-bucket".to_string());
    }
    if !a.logs_bucket {
        return None;
    }
    if a.provider != "hcloud" {
        return Some(format!(
            "mainbus purge --logs-bucket is for Hetzner Cloud only, and environment {env} has no hcloud section: on libvirt the logs bucket is in the lab's own Garage VM. Nothing was changed."
        ));
    }
    if a.force {
        return Some(
            "mainbus purge: --force does not go with --logs-bucket: the code is asked after the bucket's name, objects and size are shown. Nothing was changed."
                .to_string(),
        );
    }
    match a.stage {
        "lab" => None,
        "pre" if a.logs_bucket_pre => None,
        "pre" => Some(format!(
            "mainbus purge --logs-bucket on stage pre also needs --logs-bucket-pre: mainbus purge -e {env} --logs-bucket --logs-bucket-pre. Nothing was changed."
        )),
        _ => Some(format!(
            "mainbus purge --logs-bucket is refused on stage prod: environment {env}'s logs bucket is deleted only by hand ({}/hcloud.html#the-buckets). Nothing was changed.",
            crate::DOCS_URL
        )),
    }
}

/// The two permissions of the logs bucket, as extra vars, given to every down.yml
/// run: `false` unless the flag was given (`mainbus_purge_logs_bucket_pre` only
/// with `--logs-bucket-pre`, which the refusals made sure goes with the other).
pub fn logs_permission_args(logs_bucket: bool, logs_bucket_pre: bool) -> Vec<String> {
    strs(&[
        "-e",
        &format!("mainbus_purge_logs_bucket={logs_bucket}"),
        "-e",
        &format!("mainbus_purge_logs_bucket_pre={}", logs_bucket && logs_bucket_pre),
    ])
}

/// What the typed code of `down` and `purge` says is destroyed. With the
/// logs bucket the servers are gone already (the run refuses otherwise), and
/// the bucket is the one the facts playbook showed above the question.
pub fn down_what(hcloud: bool, delete_age_key: bool, purge: bool, logs_bucket: bool) -> String {
    let logs = " THE LOGS BUCKET shown above, every object in it (never the backup bucket)";
    match (hcloud, delete_age_key, purge, logs_bucket) {
        (true, true, _, true) => {
            format!("its Hetzner addresses, Load Balancer, Network, Firewall, snapshot, secrets, THE AGE KEY AND{logs}")
        }
        (true, false, true, true) => format!(
            "its Hetzner addresses, Load Balancer, Network, Firewall, snapshot and secrets (the age key is kept) AND{logs}"
        ),
        (true, true, _, false) => "its Hetzner servers, Volumes, addresses, Load Balancer, Network, Firewall, snapshot, secrets AND THE AGE KEY (never the backup bucket)".to_string(),
        (true, false, true, false) => "its Hetzner servers, Volumes, addresses, Load Balancer, Network, Firewall, snapshot and secrets (the age key and the backup bucket are kept)".to_string(),
        (true, false, false, _) => "its Hetzner servers and Volumes, so every workload and its data (addresses, Load Balancer, Network and snapshot are kept)".to_string(),
        (false, true, _, _) => "its VMs, disks, network, pool, image, secrets AND THE AGE KEY".to_string(),
        (false, false, true, _) => "its VMs, disks, network, pool, image and secrets (the age key is kept)".to_string(),
        (false, false, false, _) => "its VMs and their disks, so every workload and its data".to_string(),
    }
}

/// What the typed code of `down` and `purge` says is destroyed on AWS
/// (ADR-0046): never a bucket.
pub fn aws_down_what(delete_age_key: bool, purge: bool) -> String {
    let stack =
        "its CloudFormation stack (VPC, subnets, security groups, addresses, network interfaces, load balancer)";
    match (delete_age_key, purge) {
        (true, _) => format!(
            "its EC2 instances and their EBS volumes, {stack}, its AMIs and their snapshots, secrets AND THE AGE KEY (never a bucket)"
        ),
        (false, true) => format!(
            "its EC2 instances and their EBS volumes, {stack}, its AMIs and their snapshots and secrets (the age key and the buckets are kept)"
        ),
        (false, false) => "its EC2 instances and their EBS volumes, so every workload and its data (the stack, its addresses and the AMI are kept)".to_string(),
    }
}

/// The way `mainbus backup` and `mainbus restore` name on aws (ADR-0046).
/// Their scripts are for Longhorn and the backup gateway; on aws a restore
/// would have to purge an archive in a bucket with Object Lock.
const AWS_BACKUP_BY_HAND: &str = "follow the steps by hand of https://docs.hardstaq.com/mainbus/backups.html, and rehearse them on a non-production installation first";

/// A verb AWS does not have (ADR-0046), with what to use instead: refused
/// before the lock, the code and any decryption.
fn not_on_aws(cmd: &str, instead: &str) -> String {
    format!("mainbus {cmd} is not available on AWS: {instead}. Nothing was changed.")
}

impl Run {
    fn environment_provider(&self) -> Step<String> {
        let file = format!("{}/environment.yml", self.inventory);
        if !std::fs::read_to_string(&file).is_ok_and(|t| t.contains("hcloud") || t.contains("aws:")) {
            return Ok("libvirt".to_string());
        }
        self.python(PROVIDER, &[&file])
    }

    fn hcloud_only(&self) -> Step {
        if self.provider != "hcloud" {
            return fail(format!(
                "mainbus {} runs only on Hetzner Cloud, and environment {} has no hcloud section (ADR-0038).",
                self.cmd, self.env
            ));
        }
        Ok(())
    }

    fn aws_only(&self) -> Step {
        if self.provider != "aws" {
            return fail(format!(
                "mainbus {} runs only on AWS, and environment {} has no aws section (ADR-0046).",
                self.cmd, self.env
            ));
        }
        Ok(())
    }

    /// An AWS verb's checks before the lock: its playbook is there, its
    /// kinds are stored (aws.rs, the verb table).
    fn aws_ready(&self, playbook: &str) -> Step {
        self.aws_playbook(playbook)?;
        self.aws_need(super::aws::kinds(&self.cmd))
    }

    fn confirm_down(&self, st: &super::stage::Stage, what: &str) -> Step {
        let whom = if st.production.is_empty() { format!("environment {}", self.env) } else { st.production.clone() };
        self.confirm_destroy(st, &format!("mainbus down DESTROYS {whom}: {what}."), "mainbus down")
    }
}

pub fn dispatch(run: &mut Run, args: Vec<String>) -> Step {
    if matches!(
        run.cmd.as_str(),
        "up" | "down"
            | "stop"
            | "start"
            | "status"
            | "maintain"
            | "rebuild"
            | "drill"
            | "reserve"
            | "node-image"
            | "failover"
            | "drift"
            | "hcloud-smoke"
            | "hcloud-sweep"
            | "aws-smoke"
    ) {
        run.provider = run.environment_provider()?;
    }
    let hcloud = run.provider == "hcloud";
    let aws = run.provider == "aws";
    // The Hetzner tokens each verb gets (ADR-0038, "Projects and tokens"):
    // the Write token as HCLOUD_TOKEN for every verb that changes Hetzner
    // objects, for up and rebuild also the servers' failover token; the
    // Read token for status and drift; none for maintain and drill.
    match run.cmd.clone().as_str() {
        "up" => {
            if aws {
                run.aws_ready("up.yml")?;
            }
            if hcloud {
                run.hcloud_need(&["cluster_write=HCLOUD_TOKEN", "cluster_failover=MAINBUS_HCLOUD_FAILOVER_TOKEN"])?;
            }
            run.playbook("up.yml", &args)
        }
        "down" => down(run, args),
        "stop" | "start" => {
            if aws {
                return fail(not_on_aws(
                    &run.cmd,
                    "use mainbus down and mainbus up, which keep the addresses but not the data",
                ));
            }
            if hcloud {
                eprintln!(
                    "mainbus {}: refused on Hetzner Cloud: Hetzner bills stopped servers as running ones (ADR-0038).",
                    run.cmd
                );
                return fail("mainbus down removes the servers and keeps the addresses; mainbus up brings them back.");
            }
            let name = format!("{}.yml", run.cmd);
            run.playbook(&name, &args)
        }
        "status" => status(run, args),
        "maintain" => {
            // --reason TEXT: why this run goes outside the maintenance
            // window; every other argument goes to the playbook as it is.
            let mut extra = Vec::new();
            let mut it = args.into_iter();
            while let Some(a) = it.next() {
                if a == "--reason" {
                    let Some(text) = it.next() else { return fail("maintain: --reason needs a value") };
                    extra.push("-e".to_string());
                    extra.push(reason_extra(&run.cmd, &text)?);
                } else {
                    extra.push(a);
                }
            }
            run.playbook("50-maintain.yml", &extra)
        }
        "rebuild" if aws => fail(not_on_aws(
            &run.cmd,
            "use mainbus down and mainbus up, then a restore by hand. This deletes every node with its data, so check the backups first",
        )),
        "rebuild" => rebuild(run, args),
        "drill" => drill(run, args),
        "test-full" => {
            if run.environment_provider()? == "aws" {
                return fail(not_on_aws(
                    &run.cmd,
                    "the full cycle runs on a local environment only, on VMs of this workstation",
                ));
            }
            test_full(run, args)
        }
        // Not available on aws: refused, with nothing changed and before the
        // lock, as the backup verbs refuse (exit 2).
        "backup" | "restore" => {
            if run.environment_provider().map_err(|e| if e == Exit(1) { Exit(2) } else { e })? == "aws" {
                eprintln!("{}", not_on_aws(&run.cmd, AWS_BACKUP_BY_HAND));
                return Err(Exit(2));
            }
            if run.cmd == "backup" { super::backup::backup(run, args) } else { super::backup::restore(run, args) }
        }
        "hcloud-smoke" => {
            run.hcloud_only()?;
            run.hcloud_smoke(&args)
        }
        "hcloud-sweep" => {
            run.hcloud_only()?;
            let mut a = strs(&["-e", "hcloud_smoke_mode=sweep"]);
            a.extend(args);
            run.hcloud_smoke(&a)
        }
        "aws-smoke" => {
            // Identity and DryRun probes of every kind: creates nothing, so
            // no lock.
            run.aws_only()?;
            run.aws_ready("aws-smoke.yml")?;
            run.read_only = true;
            run.playbook("aws-smoke.yml", &args)
        }
        "reserve" | "node-image" if aws => {
            let name = if run.cmd == "reserve" { "05-aws-reserve.yml" } else { "07-aws-node-image.yml" };
            run.aws_ready(name)?;
            run.playbook(name, &args)
        }
        "reserve" | "node-image" => {
            run.hcloud_only()?;
            run.hcloud_need(&["cluster_write=HCLOUD_TOKEN"])?;
            let name = if run.cmd == "reserve" { "05-reserve.yml" } else { "07-node-image.yml" };
            run.playbook(name, &args)
        }
        "failover" => {
            // Break-glass: moves the VPN Floating IP to the node given, or
            // to the first running server that does not hold it.
            if !aws {
                run.hcloud_only()?;
            }
            let mut args = args;
            let to = if args.is_empty() { String::new() } else { args.remove(0) };
            if !to.is_empty() && !node_name(&to) {
                return fail(format!("failover: '{to}' is not a node name"));
            }
            let mut a = Vec::new();
            if !to.is_empty() {
                a = vec!["-e".to_string(), format!("mainbus_failover_to={to}")];
            }
            a.extend(args);
            if aws {
                // The Failover key: moves the VPN address, nothing else.
                run.aws_ready("aws-failover.yml")?;
                return run.playbook("aws-failover.yml", &a);
            }
            run.hcloud_playbook(
                "failover.yml",
                "the servers move the VPN address themselves; if they cannot, assign the Floating IP in the Hetzner Console",
            )?;
            run.hcloud_need(&["cluster_write=HCLOUD_TOKEN"])?;
            run.playbook("failover.yml", &a)
        }
        "drift" if aws => {
            // The stack's change set and drift detection with the Read key:
            // changes nothing, so no lock.
            run.aws_ready("aws-drift.yml")?;
            run.read_only = true;
            run.playbook("aws-drift.yml", &args)
        }
        "drift" => {
            // The provider plays in check mode with the Read token: changes
            // nothing, so no lock.
            run.hcloud_only()?;
            run.hcloud_playbook(
                "drift.yml",
                "run mainbus reserve again: it puts the reserved objects back, or says what to change by hand",
            )?;
            run.hcloud_need(&["cluster_read=HCLOUD_TOKEN"])?;
            run.read_only = true;
            run.playbook("drift.yml", &args)
        }
        "vpn-import" => super::vpn::import(run),
        "vpn-up" => super::vpn::up(run),
        "vpn-down" => super::vpn::down(run),
        "env" => {
            let kubeconfig = run.loc.get("kubeconfig");
            if !Path::new(kubeconfig).is_file() {
                eprintln!("No kubeconfig for {0} yet: mainbus up -e {0} writes it.", run.env);
            }
            // The pinned kubectl and sops of the environment's release,
            // first on PATH.
            let bin = run.loc.get("bin_dir");
            if bin.is_empty() {
                eprintln!("No release in {}/environment.yml: no pinned tools for {}.", run.inventory, run.env);
            } else if !Path::new(bin).is_dir() {
                eprintln!("No pinned tools in {bin} yet: mainbus tools -e {}.", run.env);
            }
            print!("{}", env_export_lines(kubeconfig, bin));
            Ok(())
        }
        other => fail(format!("Unknown command: {other}")),
    }
}

fn down(run: &mut Run, args: Vec<String>) -> Step {
    // Its flags only: the purge, the age key and the confirmation reach
    // down.yml through them, the prod guard and the question, never as an
    // -e of the operator's.
    let (mut purge, mut delete_age_key, mut force) = (false, false, false);
    let (mut logs_bucket, mut logs_bucket_pre) = (false, false);
    for a in args {
        match a.as_str() {
            "--purge" => purge = true,
            "--delete-age-key" => delete_age_key = true,
            "--logs-bucket" => logs_bucket = true,
            "--logs-bucket-pre" => logs_bucket_pre = true,
            "--force" => force = true,
            _ => return fail(format!("Unknown argument to down: {a}")),
        }
    }
    let mut extra = Vec::new();
    if purge {
        extra.extend(strs(&["-e", "mainbus_purge=true"]));
    }
    // The age key survives --purge unless this is given too.
    if delete_age_key {
        if !purge {
            return fail("--delete-age-key only goes with --purge");
        }
        extra.extend(strs(&["-e", "mainbus_purge_age_key=true"]));
    }
    // AWS: MainBus never deletes a bucket there (ADR-0046).
    let aws = run.provider == "aws";
    if aws && (logs_bucket || logs_bucket_pre) {
        return fail(not_on_aws(
            "purge --logs-bucket",
            "empty and delete the logs bucket in the S3 console (https://docs.hardstaq.com/mainbus/aws.html#mainbus-down-and-mainbus-purge)",
        ));
    }
    // Stage prod: the code is always asked, and deleting the age key also
    // needs MAINBUS_CONFIRM_PROD=<env>, checked first, so a refused run
    // asks for nothing.
    let st = run.read_stage();
    let env = run.env.clone();
    // The logs bucket (Hetzner Cloud only, never prod, stage pre only with
    // its own flag, never with --force): refused before the lock and the
    // code, like every refusal here.
    let ask = LogsBucketAsk {
        env: &env,
        provider: &run.provider,
        stage: &st.stage,
        purge,
        logs_bucket,
        logs_bucket_pre,
        force,
    };
    if let Some(msg) = logs_bucket_refusal(&ask) {
        return fail(msg);
    }
    // Both permissions of the logs bucket are stated on EVERY run, true only
    // with the flag: an extra var beats a group_vars, host_vars or inventory
    // entry, which would otherwise supply the value when nothing is passed
    // (a stray `mainbus_purge_logs_bucket: true` would delete the bucket on a
    // plain purge, with no facts and no code). They go to `all`, not `extra`:
    // the KEPT and DELETED age key text depends on `extra` alone.
    let logs_permissions = logs_permission_args(logs_bucket, logs_bucket_pre);
    if !st.production.is_empty() && delete_age_key && super::var("MAINBUS_CONFIRM_PROD").as_deref() != Some(&env) {
        eprintln!(
            "mainbus down: refused: --delete-age-key on {} makes every secret encrypted to its age key, and its root CA, unreadable for good unless there is a backup ({}/secrets.html#back-up-the-key).",
            st.production,
            crate::DOCS_URL
        );
        return fail(format!(
            "If that is meant: MAINBUS_CONFIRM_PROD={env} mainbus purge -e {env} --delete-age-key (the code is asked as well). Nothing was changed."
        ));
    }
    run.prod_ignores_force(&st, &mut force);
    // The collection's and the token's checks, then the lock, so a run that
    // would be refused never asks for the code; the decryption only after it.
    run.need_collection()?;
    let hcloud = run.provider == "hcloud";
    if hcloud {
        run.hcloud_need(&["cluster_write=HCLOUD_TOKEN"])?;
    }
    if aws {
        run.aws_ready("aws-down.yml")?;
    }
    run.lock_environment()?;
    // The logs bucket's facts first, under the lock and before the code, so
    // the code is asked after the bucket's name, objects and size are shown.
    // That playbook only speaks S3 with the logs key: it gets no Hetzner
    // token (keys taken out, so the run still decrypts the token file once,
    // for down.yml: one hardware key PIN and touch), and no kept remote files.
    // Neither playbook's exit code is the proof: ansible-playbook exits 0 having
    // run no task. Each is handed the path of a marker (marker.rs) that only its
    // own last task writes, and the code is asked only after the facts' marker
    // is there, the purge reported done only after the delete's.
    let markers = if logs_bucket { Some(Markers::new()?) } else { None };
    let mut facts_marker = None;
    if let Some(m) = &markers {
        let mut pre_args = strs(&["-e", &format!("mainbus_purge_logs_bucket_pre={logs_bucket_pre}")]);
        pre_args.extend(m.extra(Phase::Facts));
        let keys = std::mem::take(&mut run.hcloud.keys);
        let facts = run.playbook("logs-bucket.yml", &pre_args);
        run.hcloud.keys = keys;
        facts?;
        facts_marker = Some(m.read(Phase::Facts, &env, &run.inventory, None)?);
        // Never skipped (--force is refused above): the code follows facts a person read.
        let headline =
            format!("mainbus purge DESTROYS environment {env}: {}.", down_what(hcloud, delete_age_key, purge, true));
        run.confirm_code(&headline, "")?;
    } else if !force && aws {
        run.confirm_down(&st, &aws_down_what(delete_age_key, purge))?;
    } else if !force {
        run.confirm_down(&st, &down_what(hcloud, delete_age_key, purge, false))?;
    }
    // On Hetzner Cloud the role lifts delete protection and deletes only
    // with this, which only a typed code or --force sets.
    // So does aws_teardown on AWS, which never touches a bucket: no logs
    // permissions there.
    let mut all = extra.clone();
    if !aws {
        all.extend(logs_permissions);
    }
    if hcloud || aws {
        all.extend(strs(&["-e", "mainbus_down_confirmed=true"]));
    }
    if let Some(m) = &markers {
        all.extend(m.extra(Phase::Delete));
    }
    run.playbook(if aws { "aws-down.yml" } else { "down.yml" }, &all)?;
    // What happened to the logs bucket, said from the marker the delete wrote.
    if let (Some(m), Some(facts)) = (&markers, &facts_marker) {
        let done = m.read(Phase::Delete, &env, &run.inventory, Some(&facts.bucket))?;
        if done.state == "deleted" {
            eprintln!("DELETED the logs bucket {}: emptied, then deleted with the logs-store key.", done.bucket);
        } else {
            eprintln!("The logs bucket {} was already absent: nothing to delete there.", done.bucket);
        }
    } else if hcloud && purge {
        eprintln!(
            "The logs bucket was left as it was: mainbus purge --logs-bucket deletes it ({}/hcloud.html#the-buckets).",
            crate::DOCS_URL
        );
    } else if aws && purge {
        eprintln!(
            "The logs and backup buckets were left as they were: MainBus never deletes a bucket on AWS ({}/aws.html#mainbus-down-and-mainbus-purge).",
            crate::DOCS_URL
        );
    }
    // Said once, here, so it is the last thing a purge prints.
    let age_key = format!("{}/age.key", run.secrets_dir);
    let clusters = format!("{}/clusters/{}/", run.data_root, run.env);
    if !extra.is_empty() && Path::new(&age_key).is_file() {
        println!("KEPT the age key {age_key}.");
        println!("It decrypts every *.sops.yaml under {clusters} and the next `up` hands it to Flux again.");
        println!("KEPT the root CA (mainbus-ca.crt, mainbus-ca.key.age): the next `up` signs with the same CA.");
        println!("Back it up. To delete it too: --purge --delete-age-key (mainbus purge --delete-age-key).");
    } else if !extra.is_empty() {
        eprintln!("DELETED the age key {age_key} (or there was none).");
        eprintln!("Unless you have a backup, every *.sops.yaml under {clusters} is now unreadable,");
        eprintln!("and the root CA with it: the next `up` makes a new CA, trusted again with mainbus trust-ca.");
        eprintln!("The next `up` stops until the key is restored, or until .sops.yaml is reset to the");
        eprintln!("placeholder and those secrets are re-created.");
    }
    Ok(())
}

fn status(run: &mut Run, args: Vec<String>) -> Step {
    // On AWS: the stack, the instances, the VPN address's holder, the
    // targets' health and CloudTrail's last events, with the Read key;
    // changes nothing, so no lock.
    if run.provider == "aws" {
        run.aws_ready("aws-status.yml")?;
        run.read_only = true;
        return run.playbook("aws-status.yml", &args);
    }
    // On Hetzner Cloud: the provider's view with the Read token; changes
    // nothing, so no lock.
    if run.provider == "hcloud" {
        run.hcloud_playbook("hcloud-status.yml", "use kubectl get nodes and the Hetzner Console")?;
        run.hcloud_need(&["cluster_read=HCLOUD_TOKEN"])?;
        run.read_only = true;
        return run.playbook("hcloud-status.yml", &args);
    }
    let file = format!("{}/environment.yml", run.inventory);
    let lv = run.python(LIBVIRT, &[&file])?;
    let (uri, prefix) = lv.split_once('\t').unwrap_or((&lv, &lv));
    let out = run
        .command("virsh")
        .args(["--connect", uri, "list", "--all"])
        .stderr(Stdio::inherit())
        .output()
        .or_else(|e| fail(format!("mainbus status: cannot run virsh: {e}")))?;
    interrupted(out.status)?;
    // awk -v prefix=... 'NR<=2 || index($2, prefix) == 1'
    for (i, line) in String::from_utf8_lossy(&out.stdout).lines().enumerate() {
        if i < 2 || line.split_whitespace().nth(1).is_some_and(|n| n.starts_with(prefix)) {
            println!("{line}");
        }
    }
    if out.status.success() { Ok(()) } else { Err(Exit(super::code(out.status))) }
}

fn rebuild(run: &mut Run, args: Vec<String>) -> Step {
    // The node, then --force, --reason TEXT and -e VAR=VALUE (the
    // preflight's own). Its checks against the inventory and the cluster
    // are the playbook's; here only that it is a host name.
    let mut it = args.into_iter().peekable();
    // A first argument that is a flag is no node: the node is missing.
    let node = it.next_if(|a| !a.starts_with('-')).unwrap_or_default();
    let mut force = false;
    let mut extra = Vec::new();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--force" => force = true,
            "--reason" | "-e" => {
                let Some(v) = it.next() else { return fail(format!("rebuild: {a} needs a value")) };
                extra.push("-e".to_string());
                extra.push(if a == "--reason" { reason_extra(&run.cmd, &v)? } else { v });
            }
            _ => return fail(format!("Unknown argument to rebuild: {a}")),
        }
    }
    if node.is_empty() {
        return fail(format!(
            "rebuild needs a node: bin/mainbus rebuild {0} <node> (mainbus rebuild -e {0} --node <node>)",
            run.env
        ));
    }
    if !node_name(&node) {
        return fail(format!("rebuild: '{node}' is not a node name"));
    }
    let st = run.read_stage();
    run.prod_ignores_force(&st, &mut force);
    run.need_collection()?;
    let mut what = "its VM and both disks";
    if run.provider == "hcloud" {
        // In place: the Write token for the server and the VPN Floating
        // IP, and the failover token node_base writes to the rebuilt server.
        run.hcloud_need(&["cluster_write=HCLOUD_TOKEN", "cluster_failover=MAINBUS_HCLOUD_FAILOVER_TOKEN"])?;
        what = "its disk and Volumes, in place on the same server";
    }
    run.lock_environment()?;
    if !force {
        let whom = if st.production.is_empty() { format!("environment {}", run.env) } else { st.production.clone() };
        run.confirm_destroy(
            &st,
            &format!("mainbus rebuild DESTROYS node {node} of {whom}: {what}, then creates it again."),
            "mainbus rebuild",
        )?;
    }
    let mut all = vec!["-e".to_string(), format!("mainbus_rebuild_node={node}")];
    all.extend(extra);
    run.playbook("rebuild.yml", &all)
}

fn drill(run: &mut Run, args: Vec<String>) -> Step {
    // pitr, etcd-restore, all or health, then --force (no typed code),
    // --keep (a failed PITR copy left for a look) and -e VAR=VALUE for the
    // preflight, before this verb's own -e, which so win.
    let mut it = args.into_iter();
    let drill = it.next().unwrap_or_default();
    let mut force = false;
    let mut extra: Vec<String> = Vec::new();
    let mut given = Vec::new();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--force" => force = true,
            "--keep" => extra = strs(&["-e", "release_drill_keep=true"]),
            "-e" => {
                let Some(v) = it.next() else { return fail("drill: -e needs a value") };
                given.push("-e".to_string());
                given.push(v);
            }
            _ => return fail(format!("Unknown argument to drill: {a}")),
        }
    }
    if !matches!(drill.as_str(), "pitr" | "etcd-restore" | "all" | "health") {
        return fail(format!(
            "drill needs one of pitr, etcd-restore, all, health: mainbus drill {} <drill> (mainbus drill --drill <drill>)",
            run.env
        ));
    }
    // The stages each drill runs on (ADR-0027), as release_drill_stages in
    // ansible/roles/release_drill/vars/main.yml, the playbook's second gate.
    let stages = if matches!(drill.as_str(), "etcd-restore" | "all") { "lab or pre" } else { "lab, pre or prod" };
    let st = run.read_stage();
    if !matches!(st.stage.as_str(), "lab" | "pre" | "prod") || (st.stage == "prod" && !stages.ends_with("prod")) {
        return fail(format!(
            "drill: refused, environment {} is stage '{}' (ADR-0027); drill {drill} runs only on {stages}.",
            run.env, st.stage
        ));
    }
    if drill == "pitr" {
        run.prod_ignores_force(&st, &mut force);
    }
    run.need_collection()?;
    run.lock_environment()?;
    if !st.production.is_empty() && drill == "pitr" {
        run.confirm_code(
            &format!(
                "mainbus drill pitr on {}: marker rows in a scratch database on its platform database, and a NEW database cluster recovered from its backups next to it, both removed at the end; the platform's own data is only read.",
                st.production
            ),
            "",
        )?;
        // The playbook's guard lets pitr run on prod only with this.
        extra.extend(strs(&["-e", "release_drill_prod_confirmed=true"]));
    } else if !force && drill != "pitr" && drill != "health" {
        run.confirm_code(
            &format!(
                "mainbus drill {drill} STOPS RKE2 on every server of environment {} and restores etcd from a new snapshot: the API is down for minutes and any change made meanwhile is lost.",
                run.env
            ),
            "mainbus drill",
        )?;
    }
    let mut all = given;
    all.extend(["-e".to_string(), format!("mainbus_drill={drill}")]);
    all.extend(extra);
    run.playbook("drill.yml", &all)
}

fn test_full(run: &mut Run, args: Vec<String>) -> Step {
    // --target local (the only one built), --keep, --ref <branch> (Flux
    // reads the code at that pushed branch for every phase), --force (no
    // typed code; the GitHub workflow passes it).
    let (mut target, mut keep, mut r, mut force) = ("local".to_string(), "no", String::new(), false);
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--target" | "--ref" => {
                let Some(v) = it.next() else { return fail(format!("test-full: {a} needs a value")) };
                if a == "--target" {
                    target = v;
                } else {
                    r = v;
                }
            }
            "--keep" => keep = "yes",
            "--force" => force = true,
            _ => return fail(format!("Unknown argument to test-full: {a}")),
        }
    }
    if target != "local" {
        return fail(format!("test-full: target '{target}' is not available; the only target is local."));
    }
    let file = format!("{}/environment.yml", run.inventory);
    let facts = run.python(FACTS, &[&file])?;
    let mut f = facts.splitn(5, '\x1f').map(str::to_string);
    let mut next = || f.next().unwrap_or_default();
    let (stage, has_libvirt, env_flux_ref, release, last_node) = (next(), next(), next(), next(), next());
    if stage != "lab" && stage != "pre" {
        return fail(format!(
            "test-full: refused, environment {} is stage '{stage}' (ADR-0027); the full cycle destroys it, so it runs only on lab or pre.",
            run.env
        ));
    }
    if has_libvirt != "yes" {
        return fail(format!(
            "test-full: --target local needs VMs on this workstation, and {file} has no libvirt section."
        ));
    }
    if last_node.is_empty() {
        return fail(format!("test-full: {file} lists no host in rke2_servers: nothing to rebuild."));
    }
    let (mut flux_ref, mut flux_source) = (env_flux_ref.clone(), "environment.yml");
    if !r.is_empty() {
        let branch = r.strip_prefix("refs/heads/").unwrap_or(&r).to_string();
        let git = run
            .command("git")
            .args(["check-ref-format", "--branch", &branch])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        if !git.is_ok_and(|s| s.success()) || !branch_shape(&branch) {
            return fail(format!("test-full: REF must be a branch name: '{branch}'"));
        }
        flux_ref = format!("refs/heads/{branch}");
        flux_source = "REF";
        if flux_ref != env_flux_ref {
            run.export("MAINBUS_CODE_REF", flux_ref.clone());
        }
    }
    // The lock first, so a run that would be refused never asks for the code.
    run.lock_environment()?;
    if !force {
        let end =
            if keep == "yes" { "--keep leaves it up at the end" } else { "at the end a down removes its VMs again" };
        run.confirm_code(
            &format!(
                "mainbus test-full DESTROYS environment {}: a down, an install from scratch, drills that stop the API and a rebuild of {last_node}; {end}.",
                run.env
            ),
            "mainbus test-full",
        )?;
    }
    let mut c = run.command("scripts/test-full.sh");
    c.env("TEST_FULL_ENV", &run.env).env("TEST_FULL_TARGET", &target).env("TEST_FULL_KEEP", keep);
    c.env("TEST_FULL_STAGE", &stage).env("TEST_FULL_RELEASE", &release).env("TEST_FULL_FLUX_REF", &flux_ref);
    c.env("TEST_FULL_FLUX_SOURCE", flux_source).env("TEST_FULL_LAST_NODE", &last_node);
    // Its own exit status, a cancelled cycle's 130 included.
    super::stopped()?;
    let st = c.status().or_else(|e| fail(format!("mainbus test-full: cannot run scripts/test-full.sh: {e}")))?;
    match super::code(st) {
        0 => Ok(()),
        n => Err(Exit(n)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ask<'a>(provider: &'a str, stage: &'a str) -> LogsBucketAsk<'a> {
        LogsBucketAsk {
            env: "hlab",
            provider,
            stage,
            purge: true,
            logs_bucket: true,
            logs_bucket_pre: false,
            force: false,
        }
    }

    #[test]
    fn both_permissions_of_the_logs_bucket_are_always_stated() {
        let args = |a: bool, b: bool| logs_permission_args(a, b).join(" ");
        let no = "-e mainbus_purge_logs_bucket=false -e mainbus_purge_logs_bucket_pre=false";
        assert_eq!(args(false, false), no);
        // The pre flag alone is refused before this; it never states a pre permission without the option.
        assert_eq!(args(false, true), no);
        assert_eq!(args(true, false), "-e mainbus_purge_logs_bucket=true -e mainbus_purge_logs_bucket_pre=false");
        assert_eq!(args(true, true), "-e mainbus_purge_logs_bucket=true -e mainbus_purge_logs_bucket_pre=true");
    }

    #[test]
    fn the_logs_bucket_is_for_hcloud_lab_and_pre_only() {
        assert_eq!(logs_bucket_refusal(&ask("hcloud", "lab")), None);
        assert_eq!(logs_bucket_refusal(&LogsBucketAsk { logs_bucket_pre: true, ..ask("hcloud", "pre") }), None);
        // Not asked at all: nothing to judge, whatever the stage.
        assert_eq!(logs_bucket_refusal(&LogsBucketAsk { logs_bucket: false, ..ask("hcloud", "prod") }), None);
        let pre = logs_bucket_refusal(&ask("hcloud", "pre")).unwrap();
        assert!(pre.contains("--logs-bucket-pre") && pre.contains("mainbus purge -e hlab"), "{pre}");
        for stage in ["prod", "", "Lab", "staging", "prod "] {
            let m = logs_bucket_refusal(&ask("hcloud", stage)).unwrap();
            assert!(m.contains("refused on stage prod") && m.ends_with("Nothing was changed."), "{stage:?} {m}");
            // The pre flag does not open prod.
            assert!(logs_bucket_refusal(&LogsBucketAsk { logs_bucket_pre: true, ..ask("hcloud", stage) }).is_some());
        }
        let lv = logs_bucket_refusal(&ask("libvirt", "lab")).unwrap();
        assert!(lv.contains("Hetzner Cloud only") && lv.contains("Garage VM"), "{lv}");
        let f = logs_bucket_refusal(&LogsBucketAsk { force: true, ..ask("hcloud", "lab") }).unwrap();
        assert!(f.contains("--force does not go with --logs-bucket"), "{f}");
    }

    #[test]
    fn the_logs_bucket_flags_go_together() {
        let no_purge = LogsBucketAsk { purge: false, ..ask("hcloud", "lab") };
        assert_eq!(logs_bucket_refusal(&no_purge).unwrap(), "--logs-bucket only goes with --purge");
        let pre_alone = LogsBucketAsk { logs_bucket: false, logs_bucket_pre: true, ..ask("hcloud", "lab") };
        assert_eq!(logs_bucket_refusal(&pre_alone).unwrap(), "--logs-bucket-pre only goes with --logs-bucket");
        // The flags' own message first, then the provider, --force, the stage.
        let all = LogsBucketAsk { purge: false, force: true, ..ask("libvirt", "prod") };
        assert!(logs_bucket_refusal(&all).unwrap().contains("only goes with --purge"));
        let all = LogsBucketAsk { force: true, ..ask("libvirt", "prod") };
        assert!(logs_bucket_refusal(&all).unwrap().contains("Hetzner Cloud only"));
        let all = LogsBucketAsk { force: true, ..ask("hcloud", "prod") };
        assert!(logs_bucket_refusal(&all).unwrap().contains("--force does not go"));
    }

    #[test]
    fn what_the_code_says() {
        // Without the logs bucket, as before.
        assert!(down_what(true, false, true, false).ends_with("(the age key and the backup bucket are kept)"));
        assert!(down_what(true, true, true, false).ends_with("AND THE AGE KEY (never the backup bucket)"));
        assert!(down_what(true, false, false, false).starts_with("its Hetzner servers and Volumes"));
        assert!(down_what(false, false, false, false).starts_with("its VMs and their disks"));
        for age in [false, true] {
            let w = down_what(true, age, true, true);
            assert!(w.contains("THE LOGS BUCKET shown above, every object in it (never the backup bucket)"), "{w}");
            assert_eq!(w.contains("THE AGE KEY"), age, "{w}");
        }
    }

    #[test]
    fn what_the_code_says_on_aws() {
        assert!(aws_down_what(false, false).starts_with("its EC2 instances and their EBS volumes, so every workload"));
        assert!(aws_down_what(false, true).ends_with("(the age key and the buckets are kept)"));
        assert!(aws_down_what(true, true).ends_with("AND THE AGE KEY (never a bucket)"));
        for (age, purge) in [(false, false), (false, true), (true, true)] {
            let w = aws_down_what(age, purge);
            assert!(!w.contains("Hetzner") && !w.contains("LOGS BUCKET"), "{w}");
        }
        let refusal = not_on_aws("stop", "use another");
        assert_eq!(refusal, "mainbus stop is not available on AWS: use another. Nothing was changed.");
    }

    #[test]
    fn env_exports_quote_special_paths_and_leave_safe_paths_plain() {
        assert_eq!(env_export_lines("/a/b", "/c/d"), "export KUBECONFIG=/a/b\nexport PATH=/c/d:$PATH\n");
        assert_eq!(
            env_export_lines("/a b/it's/$(id)", "/c d/$(whoami)"),
            "export KUBECONFIG='/a b/it'\\''s/$(id)'\nexport PATH='/c d/$(whoami)':$PATH\n"
        );
        assert_eq!(env_export_lines("/a/b", ""), "export KUBECONFIG=/a/b\n");
    }

    #[test]
    fn node_names() {
        for ok in ["mainbus-node-2", "a", "node.example", "9x"] {
            assert!(node_name(ok), "{ok}");
        }
        for bad in ["", "-x", ".x", "node;x", "a b", "a_b"] {
            assert!(!node_name(bad), "{bad}");
        }
    }
}
