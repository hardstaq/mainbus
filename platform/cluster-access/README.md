# cluster-access: Kubernetes sign-in through authentik

Part of the base installation (Core), and independent of any UI (ADR-0017).
The Kubernetes API server trusts authentik as an OIDC token issuer, so
people use the cluster with their own authentik identity and RBAC decides what
they may do. Four clients use it: the command line twice (kubelogin, and
`mainbus kubeconfig`'s device code;
[Cluster access](https://docs.hardstaq.com/mainbus/cluster-access.html)), the cluster UI
([platform/headlamp](../headlamp/README.md)) and the MainBus UI's backups
pages ([platform/mainbus-ui](../mainbus-ui/README.md)).

| Part | Where | Applied by |
|---|---|---|
| API server reads its authentication configuration | `ansible/roles/cluster_access` (`tasks/first_start.yml`), run by `rke2_server` in `30-rke2.yml` | Ansible, before RKE2's first start |
| API server trusts authentik | `ansible/roles/cluster_access`, playbook `45-cluster-access.yml` (part of `mainbus up`) | Ansible, after Flux |
| OIDC application `kubernetes` (kubelogin), OIDC application `kubernetes-device` (`mainbus kubeconfig`, the device code grant alone, no refresh token), and their authorization flow `mainbus-cluster-authorization`, a consent every time | [platform/authentik/blueprints/kubernetes.yaml](../authentik/blueprints/kubernetes.yaml) | authentik (blueprint) |
| The device code flow of `mainbus kubeconfig` (the brand's verification page) | [platform/authentik/blueprints/device-code.yaml](../authentik/blueprints/device-code.yaml) | authentik (blueprint) |
| authentik groups `mainbus-admins`, `mainbus-viewers` | [platform/authentik/blueprints/groups.yaml](../authentik/blueprints/groups.yaml) | authentik (blueprint) |
| RBAC for those groups | [rbac.yaml](rbac.yaml) (this directory) | Flux Kustomization `cluster-access` |

Each client adds only its own OIDC client (a blueprint and one line in
`cluster_access_oidc_clients`); nothing here depends on which client it is,
and no client holds a right of its own: the API server sees the person, as
`oidc:<sub>` with the person's groups, whichever client sent the token.

**The MainBus UI's line**, `- {application: mainbus-ui, client_id: mainbus-ui,
refused_groups: [mainbus-admins, mainbus-viewers]}`, comes after the Cluster
UI markers, so replacing the cluster UI never touches it. The MainBus UI's
backups pages (snapshot a claim, restore a snapshot into
a new claim, create a database, restore a database to a point in time into a
new database, and the reads of a customer namespace's claims, snapshots,
databases and quota) call the Kubernetes API with the signed-in person's own
ID token, the one the UI received at sign-in. So RBAC, the customer
namespaces' admission policies and the quota apply to
the person, exactly as through kubectl or Headlamp, and the UI's own
ServiceAccount gets no write right for this. Its blueprint,
[mainbus-ui.yaml](../authentik/blueprints/mainbus-ui.yaml), already has what
every line needs (per-application issuer, `hashed_user_id` subject, the
claims in the ID token, the "MainBus: OpenID 'profile'" mapping, the
"authentik Self-signed Certificate" key); its ConfigMap is generated, so
any change there rolls authentik. A confidential client with only the
`authorization_code` grant: no refresh token, so the UI uses the ID token
for its hour (`access_token_validity: hours=1`, authentik's default, written
out) and then signs the person in again through authentik. No page of the UI
shows the token.
Without this line the API server answers the UI's token with 401.

**Never an operator's token through the UI.** Every person who opens the
MainBus UI passes an ID token through its process, the operator too, and
[rbac.yaml](rbac.yaml) binds `oidc:mainbus-admins` to `cluster-admin`. So
the line's `refused_groups` gives that one authenticator a user validation
rule: a `mainbus-ui` token whose mapped groups hold `oidc:mainbus-admins` or
`oidc:mainbus-viewers` (the groups bound cluster-wide here) is refused with
401, whatever else it holds. A token the UI receives is thus never worth
more than a customer's, and a compromised UI process or a stolen UI cookie
yields no operator rights. The operator uses kubectl and Headlamp, whose
authenticators have no such rule; the UI shows the operator no backups pages
and keeps no token for them. `mainbus test` holds the rule to exactly the
groups bound here and checks that it refuses them, alone or beside a
customer group, and accepts the customer groups
(`tests/render/validate.py`, "Cluster access").

## How a token becomes a Kubernetes user

The API server runs with **structured authentication configuration**
(`--authentication-config`, `apiserver.config.k8s.io/v1`
`AuthenticationConfiguration`; GA and locked on since Kubernetes 1.34). The
file has one JWT authenticator per line of `cluster_access_oidc_clients`
(`ansible/roles/cluster_access/defaults/main.yml`):

| | |
|---|---|
| Issuer | `https://auth.<domain>/application/o/<application>/`, authentik's per-application issuer (`issuer_mode: per_provider`; `OAuth2Provider.get_issuer`) |
| Audience | the client ID: `kubernetes` (kubelogin), `kubernetes-device` (`mainbus kubeconfig`), `headlamp` (cluster UI), `mainbus-ui` (the MainBus UI's backups pages) |
| User validation | none, except on `mainbus-ui`: a token in `oidc:mainbus-admins` or `oidc:mainbus-viewers` is refused (the line's `refused_groups`, above) |
| CA | `mainbus-ca`, inline: authentik is reached at `auth.<domain>` through Traefik, like every client of authentik |
| Username | `oidc:` + `sub`. authentik's default subject, `hashed_user_id`, is a hash of the user's database ID and the installation's secret key: stable when a user is renamed, and the same for every client, so a person is one Kubernetes user whichever client they use |
| Groups | `oidc:` + each name in the `groups` claim (authentik's `profile` scope). The prefix keeps authentik groups apart from `system:` groups and service accounts |
| UID | `sub` |
| Extra | `mainbus.hardstaq.com/username`: `preferred_username`, readable in audit logs only. Nothing binds to it: users may change their user name in authentik |

Why one authenticator per client and not one for all: authentik has one
client type and one client ID per provider, a provider belongs to one
application, and the issuer is per application. kubelogin and `mainbus
kubeconfig` must be public clients (every laptop holds them), Headlamp and
the MainBus UI confidential ones; and the device code grant has a client of
its own so that what a device code yields is capped (no refresh token). authentik's other issuer mode, `global`
(one issuer `https://auth.<domain>/` for all providers), has no discovery
document at that URL (authentik 2026.8.4 serves discovery only under
`/application/o/<slug>/`), and every client here, the API server included,
discovers from the issuer. So each client is its own issuer, and the
authenticators share their claim mappings. `mainbus test` checks that each line
matches a blueprint (client ID, application slug, issuer mode, subject mode,
`profile` scope) and that all mappings are identical.

## RBAC: the minimal default

| authentik group | Kubernetes group | ClusterRoleBinding | ClusterRole |
|---|---|---|---|
| `mainbus-admins` | `oidc:mainbus-admins` | `authentik-mainbus-admins` | `cluster-admin` |
| `mainbus-viewers` | `oidc:mainbus-viewers` | `authentik-mainbus-viewers` | `view` |
| `customer-admins`, `customer-*` | `oidc:customer-<group>` | a RoleBinding in each customer namespace | `admin`, in that namespace only |
| `customer-developers` | `oidc:customer-developers` | `customer-developers-edit` (or `-view`) in each customer namespace, from its `team-access.yaml` | `edit`, or `view` where the namespace was made "developers: read only", in that namespace only |
| `customer-viewers` | `oidc:customer-viewers` | `customer-viewers-view` in each customer namespace, from its `team-access.yaml` | `view`, in that namespace only |
| `customer-admins`, `customer-developers`, `customer-viewers` | the same | `authentik-customer-namespace-list` | `mainbus-namespace-list`: get, list and watch on namespaces, cluster-wide, nothing inside any namespace |

The customer's groups (ADR-0024) get Kubernetes' built-in `admin` (and
`edit` and `view` for the developers and the viewers) in
the customer namespaces `c-<name>` whose `access.yaml` and `team-access.yaml`
bind them, and nothing anywhere else but the namespace list; the RoleBindings
come from the customer repository, not from here
([platform/customer-namespaces](../customer-namespaces/README.md)). The
namespace list is the one ClusterRole this directory holds for them
(`mainbus-namespace-list`): RBAC cannot filter a list, so the three groups see
every namespace's name and labels, the platform's included, and no right inside
a platform namespace.
`mainbus-admins` and `mainbus-viewers` reach the API server only for the
operator's user names: the groups claim drops them for anyone else
([platform/authentik/README.md](../authentik/README.md), "The groups claim").

Anyone else with an authentik account can sign in and is `system:authenticated`,
with Kubernetes' default discovery rights only. `view` includes Flux's, the Flux Operator's and
cert-manager's resources (they aggregate into it), never Secrets, and no
cluster-scoped objects such as Nodes. KubeVirt's and CDI's roles aggregate
too (KubeVirt): viewers read VMs, VM instances, migrations and DataVolumes,
but cannot start, stop, migrate or open a console
([platform/vms](../vms/README.md), "Access").

## The Ansible steps

**Before RKE2's first start** (`30-rke2.yml`): the `rke2_server` role runs
`cluster_access`'s `tasks/first_start.yml` before the installer's snapshot,
next to its own drop-ins. It creates `/etc/rancher/rke2/cluster-access`
(0700), writes `authentication-config.yaml` there with no authenticator
(`jwt: []`; Kubernetes v1.36.5 allows zero, `ValidateAuthenticationConfiguration`:
"the API server is initially set up without any authenticators and then
authenticators are added later via dynamic config"), only if no such file
exists, labels the directory, and writes the drop-in below. So the API server
runs with `--authentication-config` and the directory mount from its first
boot, and authentik never needs a restart. On a running server the file is the
real configuration and is never overwritten (`force: false`); nothing here
restarts RKE2 (`rke2_server`'s restart goes by `config.yaml`, `resolv.conf`,
containerd and the kubelet). The drop-in has one writer, `tasks/dropin.yml`,
used by both steps, so `45-cluster-access.yml` finds it unchanged.

**After Flux** (`45-cluster-access.yml`, after `40-flux.yml` in `mainbus up`):

1. On the first server: wait (up to 10 minutes) for the Secret
   `cert-manager/mainbus-ca`, which exists once Flux has deployed
   cert-manager and `mainbus-ca`, and read its `ca.crt`. If it does not
   appear, the step says so and ends; `mainbus up` still completes, and the next
   run does it.
2. On each server, one at a time (`serial: 1`, the first failure stops the
   run): check that no transactional-update snapshot is pending (changes to
   `/etc` would miss it); write `/etc/rancher/rke2/cluster-access/authentication-config.yaml`
   (0600) with the CA inline; then the RKE2 drop-in
   `/etc/rancher/rke2/config.yaml.d/50-cluster-access.yaml` (unchanged on a
   server prepared before its first start):

   ```yaml
   kube-apiserver-arg+:
     - authentication-config=/etc/mainbus/cluster-access/authentication-config.yaml
   kube-apiserver-extra-mount+:
     - /etc/rancher/rke2/cluster-access:/etc/mainbus/cluster-access:ro
   ```

   `+` appends to `config.yaml`'s lists (k3s `pkg/configfilearg`, which RKE2
   v1.36.5 uses), so `rke2_server`'s `config.yaml.j2` stays as it is.
3. Only on a server installed before the first start step existed (its
   drop-in is new, or its API server runs without `--authentication-config`):
   check the cluster (API through the VIP, every node Ready, every etcd
   member healthy, with `mainbus maintain`'s own checks), restart
   `rke2-server`, wait for the API server process started with
   `--authentication-config` and for its `/readyz`, check the cluster again.
   Restarting RKE2 replaces only the API server's static pod; etcd's manifest
   is unchanged. On a new environment no server is restarted.
4. Wait until this server's API server runs the file on disk, then the next
   server. The API server reports the sha256 of the configuration it applied,
   at start and after every reload, in
   `apiserver_authentication_config_controller_last_config_info{hash="sha256:..."}`
   (Kubernetes v1.36.5, `apiserver/pkg/server/options/authenticationconfig/metrics`);
   the role polls the local API server's `/metrics` for the file's sha256,
   every 20 seconds. It applies a changed file only once every issuer in it
   answers, so on a new environment this also waits for authentik. If it does not
   apply in time, the choice depends on what the server ran before: with no
   authentik authenticator yet (a new environment, up to 30 minutes, as for the
   operator's VPN peer) the run fails, since nobody could sign in through
   authentik; with a configuration that already trusts authentik (a later run, 3
   minutes) the run goes on with a warning, since the API server keeps the
   previous configuration and retries every minute.

**Why the file is mounted under another path.** RKE2 mounts every file an
argument names, if it exists on the node, as a single read-only file
(`podtemplate.ReadFiles`, RKE2 v1.36.5). A single-file bind mount keeps the
inode it was started with, and Ansible replaces files atomically, so the API
server would never see a change. The extra mount maps the directory, and the
argument names the path inside the container, `/etc/mainbus/cluster-access`,
which does not exist on the node, so RKE2 adds no file mount of its own. The
directory gets `container_var_lib_t` (`chcon`, checked on every run):
under `/etc` it would be `etc_t`, which the API server (`rke2_service_t`) may
read but not watch. Written before the installer's snapshot, the label goes
into it: a btrfs snapshot keeps extended attributes, transactional-update
5.0.7 relabels only after an image switch or `setup-selinux`, and
`rke2-selinux`'s `fixfiles -C` only touches paths whose file contexts changed,
none under `/etc/rancher`.

**Changes need no restart.** The API server re-reads the file every
minute (`authentication.go`, `filesystem.WatchUntil`). A changed file is
validated, and the new authenticators are swapped in only once every issuer in
it answers (`updateAuthenticationConfig` polls their health for up to a
minute and retries on the next change check); until then the previous one
stays in use. Adding or replacing a client line, or a renewed `mainbus-ca`,
is `mainbus up` and at most a minute's wait, which `mainbus up` waits for (step
4). A file that does not validate is logged and ignored until it changes
again.

## Startup without authentik

The API server must start whether or not authentik is up, or an authentik outage, or a
fresh environment before Flux deploys authentik, would take the cluster down
with it. How Kubernetes v1.36.5 behaves:

- `plugin/pkg/authenticator/token/oidc/oidc.go`, `New`: without a static
  key set, the verifier is initialised **asynchronously**, polling the
  issuer's discovery document every 10 seconds until it answers. Until then
  the authenticator rejects tokens and reports itself unhealthy; nothing
  waits for it.
- That health is used only to gate **reloads** of the file
  (`pkg/kubeapiserver/authenticator/config.go`), not `/readyz` or `/livez`.
- Loading and validating the file at start is synchronous and fatal: a
  malformed file stops the API server. Hence the offline checks below, and
  the one-server-at-a-time rollout.

With the issuers unreachable the API server becomes ready (`/readyz` ok) and
logs `oidc authenticator: initializing plugin: ... connection refused`
every 10 seconds for each issuer. After the file is replaced atomically in
the mounted directory, it logs `reloaded authentication config` within a
minute.

## Break-glass

The administrator's certificate kubeconfig (`environments/<env>/.secrets/kubeconfig`,
`system:masters`) and service account tokens do not go through this
authenticator: an authentik outage stops OIDC sign-ins (UI and kubelogin), not the
cluster or its controllers.

## Verifying

```sh
# On a server: the drop-in, the file and the running argument.
cat /etc/rancher/rke2/config.yaml.d/50-cluster-access.yaml
pgrep -af -- --authentication-config=
# The configuration the API server runs: its hash is the file's sha256.
sha256sum /etc/rancher/rke2/cluster-access/authentication-config.yaml
/var/lib/rancher/rke2/bin/kubectl --kubeconfig /etc/rancher/rke2/rke2.yaml get --raw /metrics \
  | grep ^apiserver_authentication_config_controller
# One rke2-server start per boot: no restart for cluster access.
journalctl -u rke2-server | grep 'Started Rancher Kubernetes Engine'

# Initialisation and reloads.
kubectl -n kube-system logs kube-apiserver-<node> | grep -E 'oidc authenticator|authentication config'
# With an authentik token (kubelogin): who the API server thinks you are.
kubectl auth whoami
```

## Limits

- **Any authentik user can obtain a Kubernetes token.** RBAC gives nobody
  outside the bound groups anything beyond discovery. A policy binding on the
  applications in authentik would restrict who gets a token at all.
- **Token lifetimes.** The application `kubernetes` issues ID tokens for 24
  hours and refresh tokens for 30 days, so a group change reaches a
  kubelogin session at its next refresh, at most a day later;
  `kubernetes-device` issues ID tokens for 24 hours and no refresh token, so
  a `mainbus kubeconfig` token keeps its groups until it expires. The MainBus
  UI's ID token lives an hour and has no refresh token: a group change reaches
  the backups pages at the next sign-in, at most an hour later. Headlamp keeps
  authentik's defaults (ID token 1 hour).
- **Signing in without a browser on the machine** is `mainbus kubeconfig`, the
  device code grant on the application `kubernetes-device`
  (https://docs.hardstaq.com/mainbus/cluster-access.html#a-kubeconfig-from-any-browser-mainbus-kubeconfig),
  with a consent page every time (a device code
  link opened in a signed-in browser yields nothing without the click). Its
  token is a bearer credential for 24 hours, which signing the person out of
  authentik does not end. `--domain` never writes an operator's token. The
  MainBus UI gives no token for kubectl.
- **Replacing `mainbus-ca`:** the next `mainbus up` writes the new CA and the
  API server reloads it.
