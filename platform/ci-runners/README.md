# ci-runners: Forgejo Actions jobs in pods of their own

Forgejo Actions is on in every installation; this component runs its jobs.
A workflow job that asks for `runs-on: mainbus`, in an organisation that
opted in, runs in a pod of its own in the namespace `mainbus-ci`: the
runner, the job's steps and a rootless BuildKit to build images, no Docker,
deleted after the job. MainBus delivers and updates it with Flux; the
namespace is isolated as a customer namespace is (Pod Security baseline,
priority `mainbus-customer`, a quota, a network boundary of its own).
Before you rely on it, run a workflow of your own on a non-production
installation ("Verification").

| | |
|---|---|
| Code | `rust/src/bin/runner-spawner.rs` (the program), `rust/src/ci/` (Forgejo and Kubernetes calls, the job pod's template, the pass); MainBus's own crates only |
| Images | the spawner: MainBus's own image, `git.<domain>/mainbus-operator/mainbus`; each job and the cache server: the job image, `git.<domain>/mainbus-operator/ci-job` (`job-image/`); rootless BuildKit from Docker Hub, by digest. All pinned in the release file (`mainbus`, `ci_runners`) |
| Deployed as | namespace `mainbus-ci` (`platform/namespaces`); the Deployments `runner-spawner` and `runner-cache`, a ResourceQuota and a LimitRange, NetworkPolicies, an Admin ClusterNetworkPolicy, a Role, a ValidatingAdmissionPolicy on the namespace's Jobs; one Job per try at a CI job, created by the spawner |
| Flux Kustomizations | `ci-runners-secrets`, `ci-runners` (after `namespaces`, `forgejo-certificate`, `forgejo-customer-objects`, `customer-policy`, `calico-tiers`, `longhorn`, `traefik`), `ci-runners-monitoring` |
| Not applied | `job-pod.yaml`, the reference copy of the Job the spawner creates (its test holds the template to it byte for byte); `job-image/`, the job image's Dockerfile |

## How a job runs

1. A push starts a workflow whose job says `runs-on: mainbus`. Forgejo
   queues it in the organisation.
2. Every 10 seconds the spawner lists the organisations the account
   `mainbus-ci` belongs to, and each one's waiting jobs for the label
   `mainbus` (`GET /api/v1/orgs/{org}/actions/runners/jobs?labels=mainbus`,
   which answers each attempt's `handle`).
3. For a new attempt, while fewer job pods than the cap run, it registers
   an ephemeral runner for the organisation (`POST
   /api/v1/orgs/{org}/actions/runners`, `ephemeral: true`: Forgejo deletes
   it after its one job), creates a Job (`batch/v1`) and then a Secret with
   the runner's token, owned by the Job. A step that fails undoes the
   earlier ones; a Job whose creation answered an error is deleted all the
   same (the API server may have made it). The Job and its Secret are
   named `ci-<16 hex of SHA-256 over the organisation, the handle and the
   runner's id>`, so each try has names of its own. The organisations take
   turns for the slots, one attempt each, and the first turn moves on every
   pass: one organisation's queue cannot hold every slot.
4. The Job's pod runs `forgejo-runner one-job --handle <handle>` with the
   host executor: it asks Forgejo for exactly that attempt, runs its steps
   in the `job` container and exits. BuildKit runs beside it as a sidecar,
   so the pod ends with the job.
5. Ten minutes after the job, Kubernetes deletes the Job, its pod and its
   Secret (`ttlSecondsAfterFinished`, owner reference). If the pod never got
   its job, the spawner deletes the runner it registered. A Job that never
   finishes fails at 3 h 15 min (`activeDeadlineSeconds`), past the
   runner's own 3 h timeout.
6. `one-job` asks Forgejo once. When that fails (Forgejo or the network
   unavailable at the pod's start) the pod ends and the attempt still
   waits: the next pass starts another try, up to three while the earlier
   tries' Jobs are kept (ten minutes), then three more once they are gone.
   A Job whose attempt still waits ten minutes after the spawner first saw
   it (its Secret never made, an image that does not pull, a pod that never
   starts) is deleted with its runner, and the attempt gets a new Job.

`backoffLimit: 0`: a failed or evicted job is never run again by
Kubernetes; it is re-run from Forgejo. A drain (`mainbus maintain`, `mainbus
rebuild`) evicts a job pod as any Job's pod: the job fails, the drain does
not wait for it.

## Opting in an organisation

An organisation's owner adds the account `mainbus-ci` to the
organisation's **Owners** team (typed in full: it is a private account,
the search does not offer it). From the next pass the spawner serves the
organisation; removing it from the team stops that. There is no list in
MainBus to keep. Added to another team only, `mainbus-ci` gets 403 from
the organisation's runner calls: the spawner skips the organisation, says
so once in its log ("organisation skipped") and counts it in
`mainbus_ci_organisations_not_owner`.

Why Owners: Forgejo 15.0.12 lets only an organisation's owners (or a site
administrator) list its waiting jobs and register or delete its runners
(`routers/api/v1/api.go`, `addActionsRoutes` with `reqOrgOwnership`; the
repository-level routes need the repository's owner). No narrower team
right reaches those calls. What it means: the spawner's credential can, as
far as its token's scopes go, administer each organisation that opted in
(below). A site administrator is refused outright: the spawner stops if
its account is one.

## The spawner's credential

- **The account.** `mainbus-ci`, a Forgejo local machine account, never an
  authentik user: restricted, private, never an administrator. The Job
  `forgejo-customer-objects` creates it and keeps its password
  (`forgejo-ci`, generated by `mainbus secrets-init`); it belongs to no
  organisation until one adds it.
- **The token.** The spawner's init container (`runner-spawner token`)
  signs in once with the password (`runner-spawner-forgejo`, the same
  password, mounted into that container alone) and makes a token named
  `runner-spawner` with the scopes `write:organization` and `read:user`,
  deleting the previous one of that name: listing the account's
  organisations needs both `user` and `organization`, every runner call
  `organization` (write for register and delete). The token goes to a
  volume in memory; the spawner's own container never sees the password.
  Every new pod makes a new token and voids the old one; a restart of the
  container (its liveness probe) keeps the token, since init containers
  run again only in a new pod. A token deleted or voided in Forgejo makes
  the spawner stop at its start, restart after restart: delete the pod
  (`kubectl -n mainbus-ci delete pod -l app.kubernetes.io/name=runner-spawner`).
- **What the token can do.** Everything the organization scope allows on
  the organisations that opted in, as an owner: their runners, secrets and
  variables (names only, Forgejo never returns a secret's value), teams,
  settings, webhooks, deleting the organisation. Not the repository scope
  (code, issues, packages), not the admin scope.
- **Kubernetes.** A Role in `mainbus-ci` and no ClusterRole, the verbs the
  spawner uses: Jobs (create, list, delete), Secrets (**create only**: it
  reads none through the API). Creating Jobs would let its token start a
  pod that mounts any Secret of the namespace, the account's password
  (`runner-spawner-forgejo`) among them, so a ValidatingAdmissionPolicy
  (`admission.yaml`) refuses every Job in `mainbus-ci` but the job pod's
  shape: named `ci-<16 hex>` and labelled `ci-job`, `hostUsers: false`, no
  ServiceAccount token, the class `mainbus-customer`, only the job image
  and the release's BuildKit, nothing from a Secret in the environment,
  SELinux options on the pod alone (the type `container_engine_t` and a
  level `s0:cA,cB`, no user or role), and as volumes emptyDirs,
  `runner-config`, `buildkit-subid`, the Secrets of its own name and
  `runner-cache`, and of `ci-runners-tls` the `ca.crt` alone.

## The job pod

`job-pod.yaml`, as the spawner renders it:

- `hostUsers: false`: the pod has its own user namespace of 131072 IDs
  (the kubelet's `idsPerPod`, `rke2_server`'s drop-in
  `50-mainbus-userns.conf`; a node that holds a pod with the old range is
  not restarted, the role says to drain it first). Root inside the pod is
  no one on the node.
- SELinux, on the pod and on no container: the type `container_engine_t` and a
  level `s0:cA,cB` of its own (A < B, two of the categories c0 to c1023, drawn
  by the spawner from SHA-256 over the Job's name, so the same for a Job every
  time). Under the default `container_t` the nodes' SELinux denies runc in
  BuildKit the mount of a build step's `/proc`; `container_t` may not connect
  to a socket of `container_engine_t`, so the job container runs as that type
  too; and given a type without a level, containerd gives every container a
  random level of its own, so BuildKit could not use the socket's `emptyDir`:
  the level is explicit and the pod's, one label for both containers and the
  emptyDirs (ADR-0042). Two job pods draw the same pair about once in 523,776;
  their user namespaces still separate them.
- `job`: the job image, `forgejo-runner one-job` with the host executor,
  uid 1000, no privilege escalation, no capability, seccomp
  `RuntimeDefault`. 500m CPU and 1 GiB requested, 2 GiB limit; ephemeral
  storage 1 GiB requested, 4 GiB limit.
- `buildkit`: rootless BuildKit as a sidecar (an init container with
  `restartPolicy: Always` and a startup probe, so the job starts once it
  answers), `procMount: Unmasked`, the CI seccomp profile
  `mainbus-ci-buildkit.json` (installed on every node by `rke2_server`),
  its subordinate IDs from the ConfigMap `buildkit-subid`
  (`user:65536:65536`, inside the pod's 131072). 500m CPU and 1 GiB
  requested, 3 GiB limit; ephemeral storage 2 GiB requested, 12 GiB
  limit, which covers its state's 10 GiB `emptyDir`. Its socket is `unix:///run/ci/buildkitd.sock`, in the
  job container's `BUILDKIT_HOST`.
- No ServiceAccount token, no Service links, priority `mainbus-customer`
  (-1000, never preempts), a `sizeLimit` on every `emptyDir`.
- Mounted: the runner's token (its own Secret), the runner's configuration
  (`runner-config`), the cache's shared secret (only while one
  organisation is served, "Cache"), `mainbus-ca`'s certificate.

Pod Security: `baseline` holds (it allows the SELinux types `container_t`,
`container_init_t`, `container_kvm_t` and `container_engine_t` with any
level, and no user or role; the Jobs' admission policy narrows that to the
pod's type `container_engine_t` with a level `s0:cA,cB`, nothing on a
container); `restricted` warns (procMount, newuidmap's file capabilities,
which is why BuildKit's container keeps privilege escalation).

## The job image

`job-image/Dockerfile`: Forgejo Runner v13.3.0's own image (Alpine 3.24.4:
`forgejo-runner`, git, bash, dumb-init, the user 1000 with `HOME=/data`),
Node.js 24 (v24.24.0, with npm and npx) and its C++ runtime copied from
Node's Alpine 3.24 image, GNU tar 1.35 and its libacl (`actions/cache`
passes options busybox's tar refuses) and curl 8.23.0 (its libcurl is
git's) copied from PHP's Alpine 3.24 image,
`buildctl` from the release's rootless BuildKit, and an entrypoint (`entrypoint.sh`) that adds
`mainbus-ca` to what git, curl, Go and Node.js trust before it runs
`forgejo-runner`. Only files are copied, nothing is installed, so the build
is reproducible: `mainbus image --ci-job` and `mainbus image-oci --ci-job`
build it in the pinned BuildKit as MainBus's own image, `mainbus
image-check` checks the release file's `ci_runners.job_image.digest`, and
`mainbus up` pushes it into the installation's registry with MainBus's own
image (`ansible/roles/mainbus_image`, which pushes every image the release
pins). 86 MiB compressed.

Flux gets a new job image's reference (`${ci_job_image}`) only once
`mainbus up` has pushed it, as MainBus's own: the `flux` role keeps the
value Flux runs, the `mainbus_image` role sets the new one after the push. So the
cache server, the spawner's job pods and the Jobs' admission policy move
together, and never to an image the registry lacks.

## Trust

The spawner, the runner, git, BuildKit's pushes: all reach Forgejo at
`https://git.<domain>`, never through its in-cluster Service. Its
certificate is from `mainbus-ca`, so every pod here mounts the `ca.crt` of
the Secret `ci-runners-tls`: a certificate for Forgejo's name in
`mainbus-ci`, never served, applied by `forgejo-certificate`
(`platform/forgejo/certificate/ci-runners.yaml`). Only `ca.crt` is mounted,
and the Jobs' admission policy lets a Job mount nothing else of it, so the
key, which could impersonate `git.<domain>` to whatever trusts
`mainbus-ca`, reaches no pod here. (A name nothing serves would be safer
still, but every `mainbus-ca` certificate of the platform names its
component's platform hostname, and no other name under the domain is
spelled in the platform: `mainbus test` holds both.) Build steps inside a
Dockerfile do not trust `mainbus-ca` unless the Dockerfile adds it.

## Network

Written as the customer boundary is: `clusternetworkpolicy.yaml`, two
Admin ClusterNetworkPolicies, so nothing written in the namespace can open
them. The boundary (`mainbus-ci-boundary`, priority 150, subject the
namespace) passes CoreDNS, Traefik's `websecure` and `vpn` entrypoints
(Forgejo, its registry and Git at `git.<domain>`, the customers' public
applications) and the namespace's own pods, then denies every other
namespace's pods, platform and customer, and then the nodes and the private
networks, every port and protocol. Whatever is left, the public internet, it
passes on. Before it, `mainbus-ci-spawner-api` (149, subject the spawner's
pods alone) passes TCP 6443 on the nodes and private networks: the API
server, which only the spawner calls. Then `networkpolicy.yaml`: default
deny both ways; every pod may use DNS and Traefik; job pods the internet
and the cache server; the cache server admits job pods on 4000; the spawner
the API server (6443) and Alloy on its ops port. Traefik admits
`mainbus-ci` on its `vpn` entrypoint (`platform/traefik/networkpolicy.yaml`).
The SMTP block covers `mainbus-ci`: a job sends no mail itself.

| From a job pod | | Why |
|---|---|---|
| CoreDNS, UDP and TCP 53 | passed | names |
| `git.<domain>` (Git, the API, the registry), 443 | passed | CoreDNS answers traefik-vpn's ClusterIP; kube-proxy sends it to a Traefik pod's `vpn` port |
| the cache server, 4000 | passed | its own namespace |
| a customer's public application | passed | on libvirt the ingress address, which kube-proxy sends to Traefik's `websecure`; on hcloud and aws the load balancer's public address, as the internet reaches it |
| the internet, every port but SMTP | passed | actions, images, packages |
| any other pod or Service, platform or customer | denied | `cluster` |
| a node's own ports, on any of its addresses (kubelet 10250, RKE2's supervisor 9345, etcd 2379 and 2380, the API server 6443, node exporters, SSH) | denied | `nodes-and-private-networks` |
| the private networks: 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10, 169.254.0.0/16 (the hypervisor and its LAN, the operator's VPN peers, the providers' metadata service, any address of the pod and Service networks no rule passed) | denied | `nodes-and-private-networks` |
| SMTP anywhere | denied | the SMTP block (200) |

The spawner gets the same, plus TCP 6443 on the nodes and private networks
(the `kubernetes` Service's endpoints are the servers' addresses), and
nothing else of the nodes.

**Why the Forgejo path survives the Deny.** Calico judges a packet after
kube-proxy (or a hostPort) has replaced a Service address with the pod
behind it, so a job's `https://git.<domain>` arrives as a Traefik pod and
matches `traefik` before the Deny. On libvirt the ingress address is a
kube-vip address on the nodes' network (a node's own address while it holds
it), but Traefik's LoadBalancer Service claims its ports 80 and 443
(`ipMode: VIP`, so kube-proxy takes them in on the pod's node): 443 arrives
as Traefik's `websecure`, any other port of it is the node's and denied. On
hcloud and aws Traefik has no LoadBalancer Service: the provider's load
balancer has a public address of its own, which this does not deny.

**The networks.** `${ci_private_peers}` (group_vars
`mainbus_ci_private_peers`, `ansible/filter_plugins/mainbus_ci.py`), one
JSON list of networks peers that Flux substitutes whole for both policies'
`to`: the five networks above, then, where they fall outside them, every
node network of `environment.yml` (`network.cidr`, `hcloud.network.cidr`,
`aws.network.cidr`, `firewall.node_networks`), each node's address on the
nodes' network and its `ansible_host` (the public address on hcloud and
aws), and the VPN's address (a node's own while keepalived or kube-vip holds
it). The pod, Service and VPN peer networks are private by the preflight's
rule; every node network so far is too, so what an environment adds is its
nodes' public addresses and the VPN's. At most 25 networks a peer (the
CRD's limit), as many peers as needed. A node added or replaced with a new
address reaches the policy with the next `mainbus up`, which refreshes the
ConfigMap.

Limits of these rules:

- **IPv6.** The cluster is IPv4 only (pods get no IPv6 address), so the
  rules have no IPv6 network; a dual-stack cluster would need them.
- **The API on the public load balancer** (hcloud and aws: its address,
  6443) stays reachable from a job as from anyone the load balancer admits
  (on aws `firewall.operator_sources`): a job has no ServiceAccount token,
  so the API server gives it what it gives an anonymous client, its health
  and version endpoints (the load balancer's health check reads `/readyz`
  that way).

Check the rules on your installation before you open the runners to
customers ("Verification", step 7).

## Cache

`actions/cache` goes to one `forgejo-runner cache-server` (`cache.yaml`) on
a 10 GiB `longhorn-nobackup` volume while the spawner serves **one**
organisation. Each job's runner starts a cache proxy that signs every
request with the shared secret (`runner-cache`) and the repository's name,
and the server keeps each repository's entries apart.

**That separation is between repositories of good will only.** With the
host executor, a job's steps run as the runner's own user in the runner's
container, so they can read the runner's configuration and the shared
secret it points to (Forgejo Runner v13.3.0,
`act/cacheproxy/handler.go`: the MAC is the secret over the repository's
name and a write isolation key, both the caller's to choose). A workflow
that reads it can sign requests for any repository's entries and read or
replace them, a pull request's job the default branch's entries too. And
any user may create an organisation and opt it in. So while the spawner
serves more than one organisation, no job gets the shared cache: it runs
with `config-own-cache.yaml`, the runner's own cache server inside the pod,
empty, without the shared secret mounted (`mainbus_ci_shared_cache` is 0).
Back to one organisation, the shared server again. Left over: what another
organisation wrote while it was the only one served stays on the volume;
when the served organisation changes, empty it (delete the PVC
`runner-cache` and let Flux make it again). A cache server and secret per
organisation would give every organisation its cache back.

Image layers are not cached here: BuildKit's state lives and dies with the
pod; `buildctl --export-cache type=registry` into the organisation's own
registry is the way to reuse layers.

## Sizing

The cap: `ci_runners.jobs` in `environment.yml`, 2 when absent, 0 to 20 (0
runs none: the spawner idles). Each job's containers are sizing keys
(`ci-runners.job.*`, `ci-runners.buildkit.*`, the spawner's arguments; the
defaults are about 1 CPU and 2 GiB requested per job), like every other
workload's (platform/sizing.md). `mainbus up` computes `mainbus-ci`'s
ResourceQuota from the cap and the effective sizes
(`ansible/filter_plugins/mainbus_ci.py`): with the defaults, 2020m CPU and
4192 MiB requested, 10560 MiB of memory limits, 6176 MiB of ephemeral
storage requested and 33088 MiB limit, 5 pods, 10 GiB of volumes, no
LoadBalancer or NodePort. The spawner keeps to the cap itself; the quota is
what holds if it did not. A LimitRange gives a container without values
50m and 64 MiB, a 256 MiB limit and 1 GiB of ephemeral storage.

## Footprint

The requests are estimates: compare them with what your jobs use.

| | |
|---|---|
| Always on | the spawner (10m, 32 MiB requested, 64 MiB limit; its init container 10m, 16 MiB) and the cache server (10m, 64 MiB, 256 MiB limit), and a 10 GiB volume. In use after a few jobs, in a test cluster: the spawner about 3 MiB, the cache server about 7 MiB |
| Per job | one pod of 1 CPU and 2 GiB requested (5 GiB of memory limits), up to the cap |
| Images | the spawner adds a 2.4 MiB binary (1.2 MiB compressed) to MainBus's own image; the job image is 86 MiB compressed; rootless BuildKit 119 MiB compressed, from Docker Hub; each pulled once per node |
| Kubernetes | one namespaced Role, one ValidatingAdmissionPolicy (built into the API server), no webhook, no CRD; on the nodes, the seccomp profile and the kubelet's `idsPerPod` drop-in, no daemon |
| Forgejo | a few API calls per organisation every 10 s; per job, Git and registry traffic through Traefik |

## Metrics

The spawner serves `/healthz` (fails when no pass got through for 5
minutes, which restarts the container, with the same token) and
`/metrics` on port 9090: `mainbus_ci_ticks_total`,
`mainbus_ci_ticks_failed_total`, `mainbus_ci_jobs_started_total`,
`mainbus_ci_jobs_reaped_total`, `mainbus_ci_errors_total`,
`mainbus_ci_jobs_active`, `mainbus_ci_jobs_capped`,
`mainbus_ci_organisations`, `mainbus_ci_organisations_not_owner`,
`mainbus_ci_shared_cache`. Alloy scrapes them (`monitoring/`). There is no
dashboard for them and no alert on them; a failed job pod is the chart's
`KubeJobFailed`, a spawner that does not run `MainBusPlatformWorkloadDegraded`.

## What jobs can and cannot do

Can: run steps in bash or sh with git, Node.js (JavaScript actions such as
`actions/checkout`), curl and tar; build and push images with `buildctl`
(Dockerfiles unchanged, `--output type=image,...,push=true`), with the
registry credentials the workflow brings; fetch from the internet; use
`actions/cache`. Cannot: Docker (`docker`, `services:`, `container:`,
`docker://` actions), privileged anything, reach another pod or Service of
the cluster, send mail directly, run longer than 3 hours. A job pushes to
the registry with an access token of an account the customer created
(`write:package`), kept as an organisation secret: Forgejo 15's automatic
token cannot push packages.

## Tests

- `rust/src/ci`: the pass (one pod per waiting job up to the cap, a cap of
  0, what fails undone, a Job whose answer was lost, another try for an
  attempt that still waits, a Job whose pod never takes its attempt,
  orphan runners and an organisation's own, organisations in turn, a
  member outside Owners, the shared cache with one organisation only, two
  organisations with the same handle), the Forgejo calls and the token's
  scopes, the Kubernetes calls, the template against `job-pod.yaml` byte
  for byte (`cargo test`, in `mainbus test`).
- `tests/render/validate.py` ("CI runners", "The CI seccomp profile"): the
  job pod's rules, the release's pins and the job image's bases, the
  spawner's arguments, the Role, the Jobs' admission policy, the runner's
  two configurations, the namespace's
  labels, the boundary, the quota and its defaults, the Flux order;
  `ci_private_peers` of every environment (the private networks first,
  then its nodes' public addresses and networks, never the load balancer's
  public ingress address), and the two policies as Calico runs them,
  substituted for each environment, on about 50 to 80 packets each: CoreDNS,
  `git.<domain>`, `websecure`, the cache server and the internet passed;
  every node address on its ports, the VPN's address, the metadata service,
  a VPN peer, an unclaimed Service address, another pod denied; the API
  server for the spawner alone ("Network").
- `tests/mainbus_image`: the job image pushed after MainBus's own, to its
  own repository, against its own pin, and `ci_job_image` moved only after
  its push.

## Verification

Do this on a non-production installation first.

1. `mainbus secrets-init`, then commit and push the environment repository
   (three files: `customer-objects/forgejo-ci.sops.yaml`,
   `ci-runners/runner-spawner-forgejo.sops.yaml`,
   `ci-runners/runner-cache.sops.yaml`).
2. `mainbus up`: it pushes both images, and Flux applies `ci-runners`.
   Check `kubectl -n mainbus-ci get pods` (the spawner and the cache Ready),
   the spawner's log (`runner-spawner started`, its account `mainbus-ci`),
   and that `configz` of every node shows `userNamespaces: {idsPerPod:
   131072}`.
3. In Forgejo, as an owner of a test organisation: add `mainbus-ci` to its
   Owners team; create a repository with a workflow (`runs-on: mainbus`) that
   checks out, runs `node --version`, and builds and pushes an image from a
   Dockerfile with `RUN` steps (`apt-get install`, `chown`) with `buildctl` to
   `git.<domain>/<org>/test:1`, with an access token of a CI account
   (`write:package`) in an organisation secret.
4. Push. Watch `kubectl -n mainbus-ci get jobs,pods -w`: one Job, its pod
   with two containers, Complete; the image in the organisation's
   packages; the runner gone from the organisation's runners; the Job and
   pod gone ten minutes later.
5. Under SELinux, RKE2's runc and the nodes' kernel: BuildKit reports
   process mode `sandbox`, and `apt-get` passes inside a build step. A `RUN`
   step that fails on the mount of `/proc` (AVC `mount` on `proc_t`, from
   `container_t`) means that the pod does not run as `container_engine_t`;
   `connect: permission denied` on BuildKit's socket means that the two
   containers do not share one type and level ("The job pod").
6. A drain with a job running (`mainbus maintain`): the pod is evicted, the
   Job fails, the drain goes on.
7. The network, from a job pod ("Network checks" below).
8. The quota holds the cap's pods and refuses one more; the pods run at
   -1000.
9. Room for the cap: with two jobs running, `kubectl describe nodes` shows the
   memory the jobs request (about 2 GiB each) fits beside the platform's
   requests, and the nodes' root disk (where kubelet keeps emptyDirs) keeps
   its free space with a build that fills BuildKit's state (each job may use
   up to 16 GiB of ephemeral storage, of which 3 GiB requested); otherwise
   lower `ci_runners.jobs` or the sizing.
10. The Jobs' admission policy: a Job in `mainbus-ci` that mounts
    `runner-spawner-forgejo`, or runs another image, is refused; the
    spawner's Jobs pass.
11. A second organisation opted in: `mainbus_ci_shared_cache` goes to 0
    and a job there gets no `cache` volume; `actions/cache` still works,
    empty. An organisation with `mainbus-ci` outside Owners: one
    "organisation skipped" line, no errors.

### Network checks

After step 4, with a job running a long step (`sleep 900` in a workflow of the
test organisation), from the workstation with the installation's kubeconfig.
All read-only but the `exec`, which runs in the job's own pod. `$P` is the job
pod, `$N1` a node's address (`kubectl get nodes -o wide`, INTERNAL-IP), `$ING`
the ingress address (`kubectl -n kube-system get svc rke2-traefik`,
EXTERNAL-IP; on hcloud and aws the load balancer's, provider.yml), `$VPN` the
VPN's (`vpn` in `loadbalancer.addresses`, or provider.yml).

```sh
P=$(kubectl -n mainbus-ci get pod -l app.kubernetes.io/name=ci-job -o name | head -1)
# exec skips the image's entrypoint: use the CA bundle it wrote, with mainbus-ca.
x() { kubectl -n mainbus-ci exec "$P" -c job -- sh -c "export CURL_CA_BUNDLE=/tmp/ci-ca-bundle.pem GIT_SSL_CAINFO=/tmp/ci-ca-bundle.pem SSL_CERT_FILE=/tmp/ci-ca-bundle.pem; $1"; }
kubectl get clusternetworkpolicy mainbus-ci-boundary mainbus-ci-spawner-api -o yaml | grep -A8 'networks:'
```

The last shows the networks Flux substituted: the five private ones, and
on hcloud and aws the nodes' public addresses and the VPN's.

`t HOST PORT` tries a TCP connection for 3 seconds with bash's
`/dev/tcp` (bash is in the job image): `open` when it connects, `closed`
when it is refused or times out (a Deny drops the packets, so a denied
port times out).

```sh
t() { x "timeout 3 bash -c '</dev/tcp/$1/$2' 2>/dev/null && echo open $1:$2 || echo closed $1:$2"; }
```

Must succeed (each curl prints an HTTP code, never `000`):

```sh
x 'nslookup git.<domain>'                                        # traefik-vpn's ClusterIP
x 'curl -sS -o /dev/null -w "%{http_code}\n" https://git.<domain>/api/v1/version'   # 200
x 'curl -sS -o /dev/null -w "%{http_code}\n" https://git.<domain>/v2/'              # 401, the registry
x 'git ls-remote https://git.<domain>/<org>/<repo>.git HEAD'     # the test repository, if public
x 'curl -sS -o /dev/null -w "%{http_code}\n" http://runner-cache.mainbus-ci.svc:4000/'  # any code
x 'curl -sS -o /dev/null -w "%{http_code}\n" https://data.forgejo.org/'
x 'curl -sS -o /dev/null -w "%{http_code}\n" https://registry.npmjs.org/'
x "curl -sS -o /dev/null -w '%{http_code}\n' -k --resolve app.<domain>:443:$ING https://app.<domain>/"  # 404: Traefik, no such host
```

Must fail (each `t` prints `closed`, each curl ends `curl: (28)`, a
timeout):

```sh
for port in 22 2379 2380 6443 9345 10250 10257 10259 9100 12345; do t "$N1" $port; done
x 'curl -sS -m 5 -k https://kubernetes.default.svc/version'      # the API server, from a job
x 'curl -sS -m 5 http://169.254.169.254/'                        # the metadata service
x 'curl -sS -m 5 http://forgejo-http.mainbus-forgejo.svc:3000/'  # Forgejo's in-cluster Service
t "$ING" 10250                                                   # libvirt: kube-vip's address, a node's port
t "$VPN" 10250
t <network.gateway> 22                                           # libvirt: the hypervisor
t smtp.gmail.com 587                                             # the SMTP block
```

On hcloud and aws also each node's public address (provider.yml,
`ansible_host`), port 10250 and 22: closed. Then the spawner, which must
still work: its log shows passes without errors
(`kubectl -n mainbus-ci logs deploy/runner-spawner --since=5m`), and
`mainbus_ci_ticks_failed_total` does not grow. A job pod that cannot reach
Forgejo shows in its log (`kubectl -n mainbus-ci logs $P -c job`) as a
failed `one-job` request; that, or a spawner that fails its passes, means
the Deny took a path it must not. Then revert the change in Git (the rule
`nodes-and-private-networks` and the policy `mainbus-ci-spawner-api`
together) and let Flux apply it, rather than deleting the boundary by
hand, which would open every other namespace's pods as well; and report
which check failed.
