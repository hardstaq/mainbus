//! runner-spawner (platform/ci-runners): Forgejo Actions jobs of
//! the label `mainbus`, each in a pod of its own in mainbus-ci.
//!
//! Every few seconds, `Spawner::tick`:
//!
//! 1. reads its Jobs in mainbus-ci (by label), and deletes the runner of
//!    every finished one that Forgejo still has (one whose pod never got
//!    its job; Forgejo deletes an ephemeral runner after its job);
//! 2. lists the organisations the account mainbus-ci belongs to and each
//!    one's job attempts waiting for `mainbus`; an organisation where the
//!    account is not in the Owners team answers 403 and is skipped (it has
//!    not opted in; said once in the log);
//! 3. deletes every Job not finished whose attempt has still been waiting
//!    STUCK_AFTER after the spawner first saw the Job (its pod never got
//!    the job: no Secret, an image that does not pull, a pod that never
//!    starts), with its runner;
//! 4. for each attempt that has no Job running and fewer than MAX_TRIES
//!    finished ones (a pod whose one fetch failed leaves its attempt
//!    waiting: the next try starts at once), while fewer than the cap run,
//!    registers an ephemeral runner for the organisation, creates the Job
//!    (pod.rs) and then the Secret with the runner's token, owned by the
//!    Job; a step that fails undoes the ones before it. The organisations
//!    take turns, one attempt each, and the first turn moves on every pass,
//!    so none holds every slot;
//! 5. deletes the organisation's runners of the spawner (name, description,
//!    ephemeral) that belong to no Job (a spawner stopped between steps).
//!
//! The shared cache server goes to the jobs only while one organisation is
//! served (pod.rs, Request::shared_cache; README.md, "Cache").
//!
//! One spawner at a time (the Deployment's strategy is Recreate): two would
//! start two pods for one attempt. The Job, its pod and its Secret are
//! deleted by Kubernetes after the job (ttlSecondsAfterFinished, owner
//! reference); a Job that never finishes fails at its deadline.

pub mod forgejo;
pub mod kube;
pub mod pod;

use crate::log::Logger;
use forgejo::{Forgejo, RUNNER_DESCRIPTION, RunJob};
use kube::{JobState, Kube};
use pod::{ANN_HANDLE, ANN_ORG, ANN_RUNNER_ID, Request, Settings};
use serde_json::json;
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};

/// The prefix of the runners the spawner registers: the only ones it deletes.
pub const RUNNER_PREFIX: &str = "mainbus-ci-";
/// Tries at one job attempt while the Jobs of the earlier ones are kept
/// (ttlSecondsAfterFinished): past them, the attempt waits until those
/// Jobs are deleted, then gets as many again.
pub const MAX_TRIES: usize = 3;
/// How long a Job may wait for its pod to take its job attempt.
pub const STUCK_AFTER: Duration = Duration::from_secs(10 * 60);

pub struct Spawner {
    pub forgejo: Forgejo,
    pub kube: Kube,
    pub settings: Settings,
    /// The runs-on label: mainbus.
    pub label: String,
    /// Job pods at a time (the environment's ci_runners.jobs); 0 starts none.
    pub max_jobs: usize,
    /// STUCK_AFTER; the tests shorten it.
    pub stuck_after: Duration,
    /// Runners already deleted for finished Jobs (organisation, id).
    cleaned: BTreeSet<(String, i64)>,
    /// When the spawner first saw each of its Jobs, by name.
    seen: BTreeMap<String, Instant>,
    /// Organisations skipped as not opted in, said once in the log.
    not_owner: BTreeSet<String>,
    /// Which organisation takes the first turn in the next pass.
    turn: usize,
}

/// What one tick did.
#[derive(Debug, Default, PartialEq)]
pub struct Tick {
    /// Organisations served (opted in).
    pub orgs: usize,
    /// Organisations the account belongs to outside their Owners team.
    pub not_owner: usize,
    /// Jobs created, by name.
    pub started: Vec<String>,
    /// Attempts left waiting because the cap was reached.
    pub capped: usize,
    /// Job pods running or about to (not finished).
    pub active: usize,
    /// Jobs deleted because their pod never took the job, by name.
    pub reaped: Vec<String>,
    /// Runners deleted: of finished Jobs, and orphans.
    pub runners_deleted: usize,
    /// Whether this pass's Jobs got the shared cache server.
    pub shared_cache: bool,
    /// What failed; the tick went on with the rest.
    pub errors: Vec<String>,
}

fn selector() -> String {
    format!("{}={},{}={}", pod::LABEL_NAME.0, pod::LABEL_NAME.1, pod::LABEL_MANAGED_BY.0, pod::LABEL_MANAGED_BY.1)
}

/// The Jobs of one job attempt.
#[derive(Default)]
struct Tries<'a> {
    running: Vec<&'a JobState>,
    finished: usize,
}

/// The waiting attempts in the order they get slots: each organisation in
/// turn, one attempt at a time, starting with the organisation at `first`.
fn take_turns(queues: Vec<(String, Vec<RunJob>)>, first: usize) -> Vec<(String, RunJob)> {
    let n = queues.len();
    let mut queues: Vec<_> = queues.into_iter().map(|(o, w)| (o, w.into_iter())).collect();
    if n > 0 {
        queues.rotate_left(first % n);
    }
    let mut out = Vec::new();
    loop {
        let before = out.len();
        for (org, w) in queues.iter_mut() {
            if let Some(j) = w.next() {
                out.push((org.clone(), j));
            }
        }
        if out.len() == before {
            return out;
        }
    }
}

impl Spawner {
    pub fn new(forgejo: Forgejo, kube: Kube, settings: Settings, label: &str, max_jobs: usize) -> Self {
        Spawner {
            forgejo,
            kube,
            settings,
            label: label.to_string(),
            max_jobs,
            stuck_after: STUCK_AFTER,
            cleaned: BTreeSet::new(),
            seen: BTreeMap::new(),
            not_owner: BTreeSet::new(),
            turn: 0,
        }
    }

    /// One pass. Err only when nothing could be done (the Jobs or the
    /// organisations could not be read); a failing organisation or job is
    /// in Tick.errors.
    pub fn tick(&mut self, log: &Logger, deadline: Instant) -> Result<Tick, String> {
        let mut t = Tick::default();
        let now = Instant::now();
        let jobs = self.kube.jobs(&selector(), deadline)?;
        self.seen.retain(|n, _| jobs.iter().any(|j| &j.name == n));
        let mut tries: BTreeMap<(String, String), Tries> = BTreeMap::new();
        let mut runner_ids: BTreeSet<(String, i64)> = BTreeSet::new();
        for j in &jobs {
            self.seen.entry(j.name.clone()).or_insert(now);
            let (org, handle, id) = ids(j);
            let e = tries.entry((org.clone(), handle)).or_default();
            if j.finished {
                e.finished += 1;
            } else {
                e.running.push(j);
                t.active += 1;
            }
            if let Some(id) = id {
                runner_ids.insert((org, id));
            }
        }

        // 1. The runners of finished Jobs.
        self.cleaned.retain(|k| runner_ids.contains(k));
        for j in jobs.iter().filter(|j| j.finished) {
            let (org, _, id) = ids(j);
            let Some(id) = id else { continue };
            if self.cleaned.contains(&(org.clone(), id)) {
                continue;
            }
            match self.forgejo.delete_runner(&org, id, deadline) {
                Ok(was) => {
                    if was {
                        t.runners_deleted += 1;
                        log.info("runner of a finished job deleted", &[("org", json!(org)), ("job", json!(j.name))]);
                    }
                    self.cleaned.insert((org, id));
                }
                Err(e) => t.errors.push(e),
            }
        }
        if self.max_jobs == 0 {
            return Ok(t);
        }

        // 2. The organisations and their waiting attempts.
        let orgs = self.forgejo.orgs(deadline)?;
        self.not_owner.retain(|o| orgs.contains(o));
        let mut queues: Vec<(String, Vec<RunJob>)> = Vec::new();
        let mut answered: Vec<String> = Vec::new();
        for org in &orgs {
            match self.forgejo.waiting_jobs(org, &self.label, deadline) {
                Ok(Some(w)) => {
                    if self.not_owner.remove(org) {
                        log.info("organisation served", &[("org", json!(org))]);
                    }
                    answered.push(org.clone());
                    queues.push((org.clone(), w));
                }
                Ok(None) => {
                    t.not_owner += 1;
                    if self.not_owner.insert(org.clone()) {
                        log.warn(
                            "organisation skipped: mainbus-ci is a member but not in its Owners team \
                             (platform/ci-runners/README.md, \"Opting in an organisation\")",
                            &[("org", json!(org))],
                        );
                    }
                }
                // Served all the same: it may answer the next pass.
                Err(e) => t.errors.push(e),
            }
        }
        t.orgs = orgs.len() - t.not_owner;
        t.shared_cache = t.orgs == 1;

        // 3. Jobs whose pod never took its attempt.
        for (org, waiting) in &queues {
            for w in waiting {
                let Some(tr) = tries.get_mut(&(org.clone(), w.handle.clone())) else { continue };
                let mut kept = Vec::new();
                for j in tr.running.drain(..) {
                    let since = self.seen.get(&j.name).copied().unwrap_or(now);
                    if now.saturating_duration_since(since) < self.stuck_after {
                        kept.push(j);
                        continue;
                    }
                    if let Err(e) = self.kube.delete_job(&j.name, deadline) {
                        t.errors.push(e);
                        kept.push(j);
                        continue;
                    }
                    if let (_, _, Some(id)) = ids(j) {
                        match self.forgejo.delete_runner(org, id, deadline) {
                            Ok(_) => {
                                runner_ids.remove(&(org.clone(), id));
                            }
                            Err(e) => t.errors.push(e),
                        }
                    }
                    log.warn(
                        "job pod deleted: it never took its job",
                        &[("org", json!(org)), ("job", json!(j.name)), ("forgejo_job", json!(w.id))],
                    );
                    t.reaped.push(j.name.clone());
                    t.active -= 1;
                }
                tr.running = kept;
            }
        }

        // 4. Waiting attempts, up to the cap, the organisations in turn.
        let order = take_turns(queues, self.turn);
        self.turn = self.turn.wrapping_add(1);
        for (org, w) in order {
            if let Some(tr) = tries.get(&(org.clone(), w.handle.clone()))
                && (!tr.running.is_empty() || tr.finished >= MAX_TRIES)
            {
                continue;
            }
            if t.active >= self.max_jobs {
                t.capped += 1;
                continue;
            }
            match self.start(&org, &w.handle, t.shared_cache, deadline) {
                Ok((name, id)) => {
                    log.info(
                        "job pod created",
                        &[
                            ("org", json!(org)),
                            ("job", json!(name)),
                            ("forgejo_job", json!(w.id)),
                            ("shared_cache", json!(t.shared_cache)),
                        ],
                    );
                    runner_ids.insert((org.clone(), id));
                    t.started.push(name);
                    t.active += 1;
                }
                Err(e) => t.errors.push(e),
            }
        }

        // 5. Runners of the spawner that belong to no Job.
        for org in &answered {
            match self.forgejo.runners(org, deadline) {
                Ok(rs) => {
                    for r in rs {
                        let ours =
                            r.name.starts_with(RUNNER_PREFIX) && r.description == RUNNER_DESCRIPTION && r.ephemeral;
                        if !ours || runner_ids.contains(&(org.clone(), r.id)) {
                            continue;
                        }
                        match self.forgejo.delete_runner(org, r.id, deadline) {
                            Ok(true) => {
                                t.runners_deleted += 1;
                                log.info("orphan runner deleted", &[("org", json!(org)), ("runner", json!(r.name))]);
                            }
                            Ok(false) => {}
                            Err(e) => t.errors.push(e),
                        }
                    }
                }
                Err(e) => t.errors.push(e),
            }
        }
        Ok(t)
    }

    /// Registers the runner, creates the Job, then the Secret; undoes what
    /// was done when a step fails (a Job is deleted even when its creation
    /// answered an error: the API server may have created it). The Job's
    /// name and the runner's id.
    fn start(&self, org: &str, handle: &str, shared_cache: bool, deadline: Instant) -> Result<(String, i64), String> {
        let reg = self.forgejo.register(org, &pod::runner_name_for(org, handle), deadline)?;
        let name = pod::name_for(org, handle, reg.id);
        let req = Request {
            name: name.clone(),
            org: org.to_string(),
            handle: handle.to_string(),
            runner_id: reg.id,
            runner_uuid: reg.uuid,
            shared_cache,
        };
        let undo_runner = |e: String| {
            let _ = self.forgejo.delete_runner(org, reg.id, deadline);
            e
        };
        let uid = match self.kube.create_job(&pod::job(&self.settings, &req), deadline) {
            Ok(uid) => uid,
            Err(e) => {
                let _ = self.kube.delete_job(&name, deadline);
                return Err(undo_runner(e));
            }
        };
        if let Err(e) = self.kube.create_secret(&pod::secret(&self.settings, &req, &uid, &reg.token), deadline) {
            let _ = self.kube.delete_job(&name, deadline);
            return Err(undo_runner(e));
        }
        Ok((name, reg.id))
    }
}

/// A Job's organisation, handle and runner id, from its annotations.
fn ids(j: &JobState) -> (String, String, Option<i64>) {
    let a: &BTreeMap<String, String> = &j.annotations;
    let get = |k: &str| a.get(k).cloned().unwrap_or_default();
    (get(ANN_ORG), get(ANN_HANDLE), a.get(ANN_RUNNER_ID).and_then(|v| v.parse().ok()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::ci::{FakeForgejo, FakeKube, FakeRunner, ORG};
    use serde_json::Value;

    fn soon() -> Instant {
        Instant::now() + Duration::from_secs(10)
    }

    fn spawner(f: &FakeForgejo, k: &FakeKube, max: usize) -> Spawner {
        Spawner::new(f.forgejo(), k.kube(), pod::placeholder_settings(), "mainbus", max)
    }

    fn tick(s: &mut Spawner) -> Tick {
        s.tick(&Logger::discard(), soon()).unwrap()
    }

    /// The handle of a Job by name.
    fn handle(k: &FakeKube, name: &str) -> String {
        k.jobs()[name]["metadata"]["annotations"][ANN_HANDLE].as_str().unwrap().to_string()
    }

    /// The Jobs of one handle, by name.
    fn jobs_of(k: &FakeKube, h: &str) -> Vec<String> {
        k.jobs().keys().filter(|n| handle(k, n) == h).cloned().collect()
    }

    fn volumes(job: &Value) -> Vec<String> {
        job["spec"]["template"]["spec"]["volumes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["name"].as_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn one_pod_per_waiting_job_up_to_the_cap() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        f.add_job(ORG, 2, "h-2", "waiting", &["mainbus"]);
        f.add_job(ORG, 3, "h-3", "waiting", &["mainbus"]);
        f.add_job(ORG, 4, "h-4", "waiting", &["docker"]);
        let mut s = spawner(&f, &k, 2);
        let t = tick(&mut s);
        let started: Vec<String> = t.started.iter().map(|n| handle(&k, n)).collect();
        assert_eq!(started, ["h-1", "h-2"]);
        assert_eq!((t.capped, t.active, t.orgs), (1, 2, 1));
        assert!(t.errors.is_empty(), "{:?}", t.errors);
        // Each Job has its Secret, owned by it, with its own runner's token.
        let jobs = k.jobs();
        assert_eq!(jobs.len(), 2);
        for (name, job) in &jobs {
            let sec = k.secret(name).expect("its Secret");
            assert_eq!(sec["metadata"]["ownerReferences"][0]["uid"], job["metadata"]["uid"]);
            let id: i64 = job["metadata"]["annotations"][ANN_RUNNER_ID].as_str().unwrap().parse().unwrap();
            assert_eq!(name, &pod::name_for(ORG, &handle(&k, name), id));
            let runner = f.runner(id).expect("its runner");
            assert!(runner.ephemeral && runner.name == pod::runner_name_for(ORG, &handle(&k, name)));
            assert_eq!(runner.description, RUNNER_DESCRIPTION);
            assert_eq!(sec["stringData"]["token"], runner.token);
            let args = &job["spec"]["template"]["spec"]["containers"][0]["args"];
            assert!(args.as_array().unwrap().contains(&json!(runner.uuid)));
        }
        // The next tick starts nothing new: two run, the cap is two.
        let t = tick(&mut s);
        assert!(t.started.is_empty());
        assert_eq!(t.capped, 1);
        // One finishes: its runner is deleted (once), the third starts.
        k.finish(&jobs_of(&k, "h-1")[0], "Complete");
        f.set_status(ORG, 1, "success");
        let t = tick(&mut s);
        assert_eq!(t.started.iter().map(|n| handle(&k, n)).collect::<Vec<_>>(), ["h-3"]);
        assert_eq!(t.runners_deleted, 1);
        let t = tick(&mut s);
        assert_eq!(t.runners_deleted, 0);
        assert_eq!(f.state().runners.len(), 2);
    }

    #[test]
    fn a_cap_of_zero_starts_nothing() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        let t = tick(&mut spawner(&f, &k, 0));
        assert!(t.started.is_empty() && k.jobs().is_empty() && f.state().runners.is_empty());
    }

    #[test]
    fn a_failed_secret_undoes_the_job_and_the_runner() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        k.refuse_secrets();
        let t = tick(&mut spawner(&f, &k, 2));
        assert!(t.started.is_empty());
        assert_eq!(t.errors.len(), 1, "{:?}", t.errors);
        assert!(k.jobs().is_empty(), "the Job is deleted again");
        assert!(f.state().runners.is_empty(), "the runner is deleted again");
    }

    #[test]
    fn a_failed_job_undoes_the_runner() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        k.refuse_jobs();
        let t = tick(&mut spawner(&f, &k, 2));
        assert_eq!(t.errors.len(), 1);
        assert!(f.state().runners.is_empty());
    }

    /// The API server created the Job but the answer was lost: the Job is
    /// deleted all the same, so no Job without its Secret holds a slot.
    #[test]
    fn a_job_whose_answer_was_lost_is_deleted() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        k.lose_job_answers();
        let t = tick(&mut spawner(&f, &k, 2));
        assert_eq!(t.errors.len(), 1, "{:?}", t.errors);
        assert!(k.jobs().is_empty() && k.secrets().is_empty());
        assert!(f.state().runners.is_empty());
    }

    /// A pod whose one fetch failed (its Job finished, the attempt still
    /// waits): the next pass starts another try, up to MAX_TRIES while the
    /// earlier Jobs are kept, and again once they are deleted.
    #[test]
    fn an_attempt_that_still_waits_gets_another_try() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        let mut s = spawner(&f, &k, 2);
        assert_eq!(tick(&mut s).started.len(), 1);
        for n in 1..MAX_TRIES {
            k.finish(&jobs_of(&k, "h-1").into_iter().find(|j| !k.jobs()[j]["status"].is_object()).unwrap(), "Failed");
            let t = tick(&mut s);
            assert_eq!(t.started.len(), 1, "try {}", n + 1);
            assert_eq!(jobs_of(&k, "h-1").len(), n + 1);
        }
        let last = jobs_of(&k, "h-1").into_iter().find(|j| !k.jobs()[j]["status"].is_object()).unwrap();
        k.finish(&last, "Failed");
        let t = tick(&mut s);
        assert!(t.started.is_empty(), "{MAX_TRIES} tries kept: no more");
        // Only the runners of the finished tries are deleted, every one.
        assert!(f.state().runners.is_empty());
        // The TTL controller deletes the first: one more try.
        let first = jobs_of(&k, "h-1")[0].clone();
        k.expire(&first);
        assert_eq!(tick(&mut s).started.len(), 1);
        // An attempt that ran (no longer waiting) is never tried again.
        let (f2, k2) = (FakeForgejo::new(), FakeKube::new());
        f2.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        let mut s2 = spawner(&f2, &k2, 2);
        tick(&mut s2);
        f2.set_status(ORG, 1, "failure");
        k2.finish(&jobs_of(&k2, "h-1")[0], "Failed");
        assert!(tick(&mut s2).started.is_empty());
    }

    /// A Job whose pod never takes its attempt (no Secret, an image that
    /// does not pull) is deleted after stuck_after, with its runner, and
    /// the attempt gets a new Job; one whose attempt runs is left alone.
    #[test]
    fn a_job_whose_pod_never_takes_its_attempt_is_replaced() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        f.add_job(ORG, 2, "h-2", "waiting", &["mainbus"]);
        let mut s = spawner(&f, &k, 2);
        assert_eq!(tick(&mut s).started.len(), 2);
        // Within stuck_after: nothing happens.
        let t = tick(&mut s);
        assert!(t.reaped.is_empty() && t.started.is_empty());
        let old = jobs_of(&k, "h-1")[0].clone();
        let old_runner: i64 =
            k.jobs()[&old]["metadata"]["annotations"][ANN_RUNNER_ID].as_str().unwrap().parse().unwrap();
        f.set_status(ORG, 2, "running");
        s.stuck_after = Duration::ZERO;
        let t = tick(&mut s);
        assert_eq!(t.reaped, vec![old.clone()]);
        assert_eq!(t.started.iter().map(|n| handle(&k, n)).collect::<Vec<_>>(), ["h-1"]);
        assert_eq!(t.active, 2);
        assert!(!k.jobs().contains_key(&old) && f.runner(old_runner).is_none());
        assert_eq!(jobs_of(&k, "h-2").len(), 1, "a running attempt's Job stays");
    }

    #[test]
    fn orphan_runners_are_deleted_and_others_kept() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        let fj = f.forgejo();
        let orphan = fj.register(ORG, "mainbus-ci-0000000000000000", soon()).unwrap();
        let theirs = fj.register(ORG, "build-box", soon()).unwrap();
        // Named like the spawner's, but an organisation's own runner.
        f.state().runners.push(FakeRunner {
            org: ORG.into(),
            id: 999,
            uuid: "u".into(),
            token: "t".into(),
            name: "mainbus-ci-box".into(),
            description: "our own".into(),
            ephemeral: false,
        });
        let t = tick(&mut spawner(&f, &k, 2));
        assert_eq!(t.runners_deleted, 1);
        let left: Vec<i64> = f.state().runners.iter().map(|r| r.id).collect();
        assert_eq!(left, vec![theirs.id, 999]);
        assert!(!left.contains(&orphan.id));
    }

    #[test]
    fn a_failing_organisation_does_not_stop_the_others() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_org("broken");
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        f.state().failing_org = "broken".into();
        let t = tick(&mut spawner(&f, &k, 2));
        assert_eq!(t.started.len(), 1);
        assert_eq!(t.errors.len(), 1, "{:?}", t.errors);
    }

    /// A member outside the Owners team is skipped without an error, and
    /// does not count as served.
    #[test]
    fn a_member_outside_owners_is_skipped_quietly() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_member_only("guests");
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        let mut s = spawner(&f, &k, 2);
        let t = tick(&mut s);
        assert!(t.errors.is_empty(), "{:?}", t.errors);
        assert_eq!((t.orgs, t.not_owner, t.started.len()), (1, 1, 1));
        assert!(t.shared_cache, "one organisation served");
        assert_eq!(tick(&mut s).not_owner, 1);
    }

    #[test]
    fn same_handle_in_two_organisations() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_org("other");
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        f.add_job("other", 2, "h-1", "waiting", &["mainbus"]);
        let t = tick(&mut spawner(&f, &k, 4));
        assert_eq!(t.started.len(), 2);
    }

    /// The shared cache server only while one organisation is served.
    #[test]
    fn the_shared_cache_with_one_organisation_only() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_job(ORG, 1, "h-1", "waiting", &["mainbus"]);
        let mut s = spawner(&f, &k, 4);
        let t = tick(&mut s);
        assert!(t.shared_cache);
        assert!(volumes(&k.jobs()[&t.started[0]]).contains(&"cache".to_string()));
        f.add_org("zeta");
        f.add_job(ORG, 2, "h-2", "waiting", &["mainbus"]);
        let t = tick(&mut s);
        assert!(!t.shared_cache && t.orgs == 2);
        assert!(!volumes(&k.jobs()[&t.started[0]]).contains(&"cache".to_string()));
        // Back to one: the shared cache again.
        f.remove_org("zeta");
        f.add_job(ORG, 3, "h-3", "waiting", &["mainbus"]);
        let t = tick(&mut s);
        assert!(t.shared_cache && volumes(&k.jobs()[&t.started[0]]).contains(&"cache".to_string()));
    }

    /// Organisations take turns: one with a long queue does not hold every
    /// slot, and the first turn moves on each pass.
    #[test]
    fn organisations_take_turns() {
        let (f, k) = (FakeForgejo::new(), FakeKube::new());
        f.add_org("zeta");
        for i in 1..=3 {
            f.add_job(ORG, i, &format!("a-{i}"), "waiting", &["mainbus"]);
            f.add_job("zeta", 10 + i, &format!("z-{i}"), "waiting", &["mainbus"]);
        }
        let t = tick(&mut spawner(&f, &k, 2));
        let orgs: BTreeSet<String> = t
            .started
            .iter()
            .map(|n| k.jobs()[n]["metadata"]["annotations"][ANN_ORG].as_str().unwrap().to_string())
            .collect();
        assert_eq!(orgs.len(), 2, "one slot each");
        let job = |id: i64| RunJob { id, handle: format!("h{id}"), status: "waiting".into(), runs_on: vec![] };
        let q = || vec![("a".to_string(), vec![job(1), job(2), job(3)]), ("b".to_string(), vec![job(4)])];
        let ids = |v: Vec<(String, RunJob)>| v.into_iter().map(|(_, j)| j.id).collect::<Vec<_>>();
        assert_eq!(ids(take_turns(q(), 0)), [1, 4, 2, 3]);
        assert_eq!(ids(take_turns(q(), 1)), [4, 1, 2, 3]);
        assert_eq!(ids(take_turns(q(), 2)), [1, 4, 2, 3]);
        assert!(take_turns(vec![], 5).is_empty());
    }
}
