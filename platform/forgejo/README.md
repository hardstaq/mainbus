# Forgejo: Git hosting, CI and the registry

Git hosting, Forgejo Actions and the built-in package and container
registry: one Forgejo (ADR-0006). The jobs of Actions run on the runners of
[ci-runners](../ci-runners/README.md).

| | |
|---|---|
| Forgejo | 15.0.15, the current LTS (supported until 15 July 2027); image `code.forgejo.org/forgejo/forgejo:15.0.15-rootless`, pinned by digest (chart 17.3.5 defaults to 15.0.14) |
| Chart | `forgejo` 17.3.5 from `oci://code.forgejo.org/forgejo-helm/forgejo` (the official forgejo-helm chart), through an `OCIRepository` pinned by digest |
| Web | `https://git.<domain>`, Ingress class `traefik`, certificate from `mainbus-ca` (declared in `certificate/`) |
| Sign-in | local user name and password (break-glass `mainbus-admin`), or "Sign in with `MainBus`": login source `MainBus`, OIDC application `forgejo` ([blueprint](../authentik/blueprints/forgejo.yaml)) |
| Git | over HTTPS only, `https://git.<domain>/<owner>/<repo>.git` with an access token; no Git over SSH ("Git over HTTPS") |
| Git in flight | at most 16 Git requests per Traefik pod, the rest get HTTP 429 ([git-limit.yaml](git-limit.yaml), "Git in flight") |
| Database | `forgejo` on the platform database (`platform-rw.mainbus-db.svc:5432`), role `forgejo`, TLS (`sslmode=require`); pool `MAX_OPEN_CONNS` 10, role limit 12 ([connection budget](../db/README.md#connection-budget)) |
| Start | waits until the database accepts connections: `initPreScript`, at the start of the init container `init-directories` ([platform/db/README.md](../db/README.md#start-order), "Start order"); does not wait for authentik: the sidecar `login-source` registers the login source, with retries ("While authentik is down") |
| Storage | PVC `forgejo-data`, the environment's `forgejo.volume_gib` (10 GiB in the samples), Longhorn, ReadWriteOnce, kept on uninstall |
| Limits | each owner's quota (`forgejo.quota_gib`, 2 GiB in the samples), the largest LFS object (`forgejo.lfs_max_file_mib`, 512 MiB), attachments 100 MiB, 100 repositories per owner; the operator's owners without quota ("Limits" below) |
| Flux Kustomizations | `namespaces`, `forgejo-secrets`, `db-secrets`, `forgejo-certificate` (`certificate/`, after `mainbus-ca`), `authentik`, then `forgejo` (this directory), then `forgejo-support` (`support/`, the support organisation) and `forgejo-monitoring` (`monitoring/`, the ServiceMonitor, after `monitoring-metrics` too) |
| Support | organisation `mainbus-support`, repository `support`: tickets as issues (ADR-0025, "Support organisation" below) |
| Customer objects | organisation `mainbus-operator` (operator only), repository `customer-objects`: the customer namespaces Flux applies (ADR-0024, "Customer objects" below) |

Versions come from [the release file](../../releases)
(`git.forgejo`); `mainbus test` fails if the OCIRepository's tag or digest,
or the image digest, drift from it.

## Order

```
namespaces ──┬─> forgejo-secrets (forgejo-admin, forgejo-config, forgejo-oauth) ┐
             ├─> db-secrets (db-forgejo) -> role "forgejo"          │
             └─> db (Cluster, Database "forgejo": Ready once the          ├─> forgejo
                 role exists)  <- cnpg, longhorn                                │
longhorn, mainbus-ca -> forgejo-certificate (forgejo-tls) ──────────────────────┤
authentik (orders the first install; a pod start does not need it) ──────────────┘
forgejo ──> forgejo-support (support/: the Job that creates the support organisation)
forgejo, monitoring-metrics (ServiceMonitor CRD) ──> forgejo-monitoring (monitoring/)
```

- `forgejo-monitoring` applies the ServiceMonitor (`monitoring/`) after
  `forgejo` and `monitoring-metrics`; nothing depends on it, so a broken
  monitoring stack never holds Forgejo back ("Configuration choices",
  Metrics).

- The `mainbus-forgejo` namespace is in [platform/namespaces](../namespaces), not
  here, so the secrets and the component can both depend on it
  ([layouts/README.md](../../layouts/README.md), "Encrypted secrets").
- `forgejo-secrets` is Ready only once both Secrets exist (explicit
  `healthChecks`). Until they are pushed it waits, and so does
  `forgejo`: the HelmRelease never starts without its Secrets and never
  spends its retries on that.
- `forgejo-certificate` applies the Ingress certificate `forgejo-tls`
  (`certificate/`) and waits for it to be Ready, because the pod mounts its
  `ca.crt` to trust authentik (below). The same move as Grafana and Headlamp:
  issued by ingress-shim from an Ingress annotation, the Secret would come
  after the pod.
- `authentik`: only orders the installation, so the first pod finds
  authentik and its sidecar registers the login source at once. A pod that
  starts while authentik is down starts all the same: the sidecar retries
  until authentik answers ("While authentik is down").
- `db-secrets` must not depend on `db` (that would be a cycle,
  [platform/db/README.md](../db/README.md)); `forgejo` depends on
  `db`, which is Ready once the `forgejo` Database exists, which needs
  the role, which needs the role's Secret.

## Secrets

All generated per environment by `mainbus secrets-init` (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets),
declared in
`environments/<env>/inventory/group_vars/hypervisor/generated_secrets.yml`:

| Secret (namespace) | Keys | Used for |
|---|---|---|
| `db-forgejo` (`db`) | `username`, `password` | the PostgreSQL role, set by CloudNativePG |
| `forgejo-config` (`forgejo`) | `database-password` (the same value, from a template), `secret-key`, `internal-token`, `jwt-secret`, `lfs-jwt-secret`, `metrics-token` | read by the chart into `app.ini` as `FORGEJO__<section>__<KEY>`; `metrics-token` is unused (metrics are open, "Configuration choices", Metrics) |
| `forgejo-admin` (`forgejo`) | `username` (`mainbus-admin`), `password` | the initial administrator |
| `forgejo-oauth` (`mainbus-forgejo`) | `key` (`forgejo`, the client ID), `secret` (the same value as `authentik-client-forgejo` in `mainbus-authentik`, from a template) | the login source `MainBus`, read by the sidecar `login-source` (optional there: the pod starts without it) |

**Forgejo's internal secrets are generated by MainBus, not by the chart.**
The chart can generate SECRET_KEY, INTERNAL_TOKEN and the JWT secrets itself,
safely (inside the pod, on first start, never in a rendered manifest) and
persistently, but only in `app.ini` on the volume. SECRET_KEY encrypts what
Forgejo keeps in the database (2FA secrets, Actions secrets and variables,
mirror credentials). The database lives in the platform database and is restored from its
own backup (ADR-0011): if the volume were lost and the key with it, a
restored database would hold data nothing can decrypt. Holding the key in
Git, encrypted, keeps database and key together across a rebuild.

How the chart applies them: on the first start (no `app.ini` yet) every value
is written into `app.ini`. On later starts the chart keeps SECRET_KEY,
INTERNAL_TOKEN, JWT_SECRET and LFS_JWT_SECRET as `app.ini` has them, by
design, so editing those keys in the Secret has no effect on a running
installation; the database password is rewritten on every start. The chart's own config checksum covers only its inline values,
so after changing `forgejo-config`, restart the pod:
`kubectl -n mainbus-forgejo rollout restart deployment/forgejo`.

**The admin password** is reset to the Secret's on every start
(`passwordMode: keepUpdated`), so the Secret is authoritative. It is the
local, break-glass login next to "Sign in with `MainBus`" (ADR-0008 asks for
break-glass accounts outside authentik). To read it:

```sh
ENV=<env>                                       # from the code checkout
SECRETS=$(bin/mainbus locate $ENV --field secrets_dir)
DATA=$(bin/mainbus locate $ENV --field data_root)
SOPS_AGE_KEY_FILE=$SECRETS/age.key $(scripts/tools-bin.sh $ENV)/sops decrypt \
  --extract '["stringData"]["password"]' "$DATA/clusters/$ENV/secrets/forgejo/forgejo-admin.sops.yaml"
# or, from the running cluster:
kubectl -n mainbus-forgejo get secret forgejo-admin -o jsonpath='{.data.password}' | base64 -d
```

User name `mainbus-admin`. To change it, `mainbus secret-edit -e $ENV
--file clusters/$ENV/secrets/forgejo/forgejo-admin.sops.yaml`, commit and push
in the environment repository (`$DATA`), and restart the pod.

## Sign-in through authentik

The login page offers both, as GitLab does: the local form (user name and
password) and a button **Sign in with `MainBus`**. Users choose.

- **Everyday use: authentik.** The login source `MainBus` (provider
  `openidConnect`) is registered by the sidecar `login-source` in
  [helmrelease.yaml](helmrelease.yaml) ("While authentik is down"): discovery at
  `https://auth.<domain>/application/o/forgejo/.well-known/openid-configuration`,
  client `forgejo`, client ID and secret from the Secret `forgejo-oauth`,
  scopes `openid,email,profile`. authentik's side is the blueprint
  [forgejo.yaml](../authentik/blueprints/forgejo.yaml): a confidential
  client with the grants `authorization_code` and `refresh_token` (an empty
  list refuses every sign-in, platform/authentik/README.md), and the
  redirect URI `https://git.<domain>/user/oauth2/MainBus/callback`. Forgejo
  15.0.10 builds that URI as `ROOT_URL` + `user/oauth2/` + the source name +
  `/callback` (`services/auth/source/oauth2/providers.go`, `createProvider`),
  so renaming the source breaks sign-in until the blueprint follows;
  `mainbus test` checks both agree.
- **Break-glass: `mainbus-admin`**, a local account with the password from
  `forgejo-admin` (above). It never goes through authentik.
- **Accounts.** The first sign-in through authentik creates the Forgejo account
  (`[oauth2_client] ENABLE_AUTO_REGISTRATION`), named after authentik's user name
  (`USERNAME = nickname`; authentik's profile scope sends it as `nickname`
  and `preferred_username`). Local self-registration stays closed
  (`DISABLE_REGISTRATION`): in 15.0.10 automatic registration does not check
  it (`routers/web/auth/oauth.go`, `SignInOAuthCallback`), while the sign-up
  page and the "register" tab of the linking page do. **Every authentik user
  gets an account, on purpose** (the application has no policy binding, as
  Grafana's): ADR-0025
  makes this Forgejo the support channel, so every user must be able to
  open a ticket. What follows: every user can create repositories and
  organisations, within the limits of "Limits" below (a quota per owner,
  the largest LFS object and attachment, a number of repositories); and a
  user
  removed from authentik keeps their access tokens here, which
  Forgejo does not check against authentik, until the account is disabled by
  hand.
- **Administrators.** `GROUP_CLAIM_NAME=groups`, `ADMIN_GROUP=mainbus-admins`
  (the sidecar's settings): every sign-in through authentik sets the account's
  administrator flag from authentik's `mainbus-admins` group
  (`handleOAuth2SignIn`), so removing someone from the group in authentik takes
  the rights away at their next sign-in.
- **No takeover of `mainbus-admin`.** `ACCOUNT_LINKING = disabled`: an authentik
  user whose name or email matches an existing account (an authentik user called
  `mainbus-admin`, or with `mainbus-admin@<domain>`) gets an error page and
  nothing changes (`routers/web/auth/auth.go`, `createUserInContext`). With
  `auto` the identity would be attached to that account silently; with
  `login` (Forgejo's default) it is attached after the local password is
  entered. Either way the next authentik sign-in of an identity outside
  `mainbus-admins` would clear the break-glass account's administrator
  flag. That is worse than it looks: the chart's `configure_admin_user`
  looks for the account in `forgejo admin user list --admin`, does not
  find it, tries to create it, fails because the name exists, and the pod
  does not start (chart 17.3.5, `scripts/configure_gitea.sh.tpl`). Two ways
  to link remain and both need the local password: the linking page
  Forgejo shows when authentik sends no email or user name, and a signed-in
  local user following the `MainBus` button. **Never link `mainbus-admin` to a
  authentik identity, and never take its administrator flag away.** If it
  happens, while Forgejo still runs: as another administrator (a
  `mainbus-admins` member through authentik), Site administration, User
  accounts, `mainbus-admin`: set "Is administrator" again; then, signed in
  locally as `mainbus-admin`, remove the linked authentik account under
  Settings, Security. Forgejo 15.0.10 has no CLI command to set the flag.
- **Trust.** Forgejo reaches authentik through Traefik, whose certificate is
  from `mainbus-ca`. It trusts it through the `ca.crt` of its own Ingress
  certificate Secret `forgejo-tls`, the pattern of Grafana and Headlamp
  (platform/authentik/README.md, "Trust"), mounted at `/etc/mainbus-ca` in
  the sidecar `login-source` (the source registration fetches the discovery
  document), the init containers and the server, with `SSL_CERT_DIR=/etc/ssl/certs:/etc/mainbus-ca`
  (`deployment.env`). Go reads every certificate in those directories and
  still its default bundle, so the public roots stay (Actions fetch from
  data.forgejo.org); `SSL_CERT_FILE` would have replaced them.
- **Sign-out** ends the Forgejo session only, not the authentik session (Forgejo
  has no RP-initiated logout for OIDC sources).

**Changing the client secret:** edit both `authentik-client-forgejo` and
`forgejo-oauth` (`mainbus secret-edit -e <env> --file ...`), commit and push in
the environment repository, then restart the authentik
worker and Forgejo (`kubectl -n mainbus-forgejo rollout restart
deployment/forgejo`): a changed Secret does not change the pod, the sidecar
reads it at its start, and the server keeps the provider it registered
until it restarts. A changed setting of the sidecar changes the pod
template, so Flux's upgrade restarts the pod by itself.

### While authentik is down

A Forgejo pod that starts while authentik is down becomes Ready all the
same. The local sign-in does not go through authentik, so `mainbus-admin` is
the way in until authentik answers.

The chart does not register the login source: there is no `gitea.oauth` in
[helmrelease.yaml](helmrelease.yaml), because the chart's `configure-gitea`
init container would call authentik and keep the pod from starting while
authentik is down. Without it that container prints `no oauth
configuration... skipping.` and leaves login sources alone. The source is
registered by `login-source`, a native sidecar (an init container with
`restartPolicy: Always`, Kubernetes 1.33 and later) that the HelmRelease's
`postRenderers` append after `configure-gitea`. Chart 17.3.5 has
`extraContainers` (plain containers) and no extra init containers, hence the
patch.

- **The chart's commands and settings.** `forgejo admin auth add-oauth` when
  no OAuth2 source named `MainBus` exists, `update-oauth --id <id>` when one
  does, found with `forgejo admin auth list --vertical-bars`, as the chart
  does; name, provider, client ID and secret (the Secret `forgejo-oauth`,
  keys `key` and `secret`), discovery URL, scopes, group claim, admin group,
  team map and removal, as the sidecar's environment. The one difference:
  removal is passed as `--group-team-map-removal=true` or `=false` every
  time, so `false` turns it off; the chart can only turn it on.
- **Same image, environment and volumes as `configure-gitea`.** Forgejo's
  image by digest, the chart's `GITEA_APP_INI`, `GITEA_CUSTOM`,
  `GITEA_WORK_DIR`, `GITEA_TEMP`, `HOME` and `SSL_CERT_DIR`, the data
  volume at `/data` (the CLI reads `app.ini` there and connects to the
  database it names) and `temp` at `/tmp`, and `mainbus-ca` for authentik's
  certificate. The CLI writes to the database only (`cmd/cmd.go`
  `initDB`: no queue, no indexer), so it runs next to the server safely.
- **It never fails the pod.** A sidecar that exits on an error leaves the pod
  not Ready while it crash-loops, so this one never exits. No `set -e`; every
  command under `timeout` (goth's discovery request has none of its own); on
  any failure it logs one line (the command's last line of output, never the
  secret) and retries after 5, 10, 20, 40 and then every 60 seconds, for as
  long as authentik or the database does not answer. After a success it
  applies the settings again every 30 minutes. SIGTERM ends it at once while
  it waits, and after the command that runs, if one does (bash runs its trap
  when the command returns: 30 seconds at most, `COMMAND_TIMEOUT`). The Secret
  `forgejo-oauth` is optional for it: without the Secret the pod starts, and
  the sidecar says the Secret is missing and retries.
- **Start order.** The kubelet starts a native sidecar before the
  containers after it and waits only for its startup probe; without one,
  the next container starts as soon as the sidecar's process runs. The
  probe here passes once the first attempt is over, failed or not, or 20
  seconds after the start (`FIRST_PASS_SECONDS`), whichever is first, so
  Forgejo itself waits for one bounded attempt at most. That probe is
  there for one reason: the server registers each source's provider (the
  client secret and the discovery document) once, at start, and keeps it
  until it restarts (`services/auth/source/oauth2/init.go`). A changed
  source written before the server starts is the one it uses. An authentik
  that is down delays Forgejo's start by those 20 seconds at most.
- **What the server does without authentik** (Forgejo 15.0.10's source): an
  existing OAuth2 source does not stop it from starting.
  `routers/init.go:139` calls `oauth2.Init`
  (`services/auth/source/oauth2/init.go:36`), which ends in
  `initOAuth2Sources` (line 73): for every active source a registration
  error is only logged, `log.Critical("Unable to register source: ...")`
  (line 88), and the function returns nil (line 91). The login page lists
  sources from the database, so the button shows; a click finds no
  registered provider, and `SignInOAuth` (`routers/web/auth/oauth.go:982`)
  then calls `oauth2.ResetOAuth2` and tries again, so the first click
  after authentik is back works. The same path covers a source the sidecar adds
  after the server started.
- **The other init containers** (chart 17.3.5,
  `templates/gitea/deployment.yaml`, `scripts/`): `init-directories`
  (directories, and MainBus's wait for the database, `initPreScript`),
  `init-app-ini` (writes `app.ini` from the values and Secrets) and
  `configure-gitea` (`gitea migrate`, the administrator and its password;
  LDAP and OAuth sources, none here). None of them calls authentik. They
  need the database: a pod does not start while the platform database is
  down (platform/db/README.md, "Start order").
- **Footprint.** The same image as the server (nothing more to pull), no
  ServiceAccount token use, no RBAC. Asleep it takes about 1 MiB; a CLI run
  peaks at about 64 MiB with SQLite, and the limit leaves room for
  PostgreSQL's driver and TLS: requests 10m CPU and 32 MiB, limit 192 MiB.
  These are the code defaults, overridable as `sizing.forgejo.login-source`
  ([platform/sizing.md](../sizing.md)).

**If the sidecar misbehaves:** it cannot keep the server down for more than
its 20 seconds; its log says why the source is not applied. To stop it
registering anything, remove its patch from the HelmRelease's
`postRenderers` in Git and push; the source stays in the database as it is.

### Verify the sidecar

```sh
kubectl -n mainbus-forgejo get pod -l app.kubernetes.io/name=forgejo        # 2/2 Running
kubectl -n mainbus-forgejo logs deploy/forgejo -c login-source | tail -3     # "source MainBus (id N): applied"
kubectl -n mainbus-forgejo logs deploy/forgejo -c configure-gitea | grep -i oauth   # "no oauth configuration... skipping."
kubectl -n mainbus-forgejo exec deploy/forgejo -c forgejo -- forgejo admin auth list   # MainBus, OAuth2, true
```

To test a start without authentik, on a non-production installation: scale
authentik's server to 0 (`kubectl -n mainbus-authentik scale
deploy/authentik-server --replicas=0`), delete the Forgejo pod, and check
that the new pod is Ready within its usual time plus 20 seconds, that
`mainbus-admin` signs in with its password, and that `login-source` logs a
retry; then scale authentik back up and check `source MainBus (id N):
applied` within a minute and a working "Sign in with `MainBus`".

### Verify sign-in

```sh
kubectl -n mainbus-forgejo logs deploy/forgejo -c login-source | tail -1   # "source MainBus: added" or "source MainBus (id N): applied"
kubectl -n mainbus-forgejo exec deploy/forgejo -c forgejo -- forgejo admin auth list   # MainBus, OAuth2, true
curl -s https://auth.<domain>/application/o/forgejo/.well-known/openid-configuration --cacert <mainbus-ca>
```

1. In a private window, open `https://git.<domain>/user/login`: the
   form and the button "Sign in with `MainBus`".
2. Sign in with `MainBus` as a member of `mainbus-admins`: an account named
   after the authentik user is created, with "Site administration" in its menu.
3. Sign out, and sign in with the form as `mainbus-admin` (password
   above): it works and is still an administrator.

## Support organisation

Customers ask the operator for help with tickets: issues in the repository
`support` of the organisation `mainbus-support`
(ADR-0025). The fallback,
when Forgejo, authentik or the installation is down or for someone without an
account, is mail to the environment's `support.email`: the Job gets it as
`SUPPORT_EMAIL` (the Flux variable `support_email`), and `bootstrap.sh`
writes it for `@SUPPORT_EMAIL@` into the issue chooser, the README and the
first wiki page, so the files themselves are the same in every
installation.

| | |
|---|---|
| Organisation | `mainbus-support`, visibility `limited`: invisible from outside, visible to every signed-in user |
| Repository | `support`, public inside the organisation; issues and wiki on, pull requests, releases, packages, Actions and projects off; default branch `master` ("Branch master") |
| Who reports | every signed-in user, member or not: read access and new issues need nothing more (below) |
| Who answers | authentik's `mainbus-admins`, through the team `Owners` (`GROUP_TEAM_MAP` of the sidecar `login-source` in [helmrelease.yaml](helmrelease.yaml)) |
| Declared in | [support/](support): `repo/` (README.md and the issue forms, pushed as they are), `labels.jsonl`, `wiki-home.md`, the Job and its script |
| Applied by | the Flux Kustomization `forgejo-support`, after `forgejo`; it waits for the Job |

**What is in it.** Issue forms incident, request and question
(`.forgejo/issue_template/`), no blank issues, and a contact link to the
fallback mail (`config.yaml`). Scoped (exclusive) labels: `status/new`,
`status/triaged`, `status/waiting-customer`, `status/resolved`;
`type/incident`, `type/request`, `type/question`; `priority/p1` to `p4`. Each
form applies its `type/` label and `status/new` for every reporter (the
form's labels go through the hidden `label_ids` field, which Forgejo 15.0.10
applies without a write check, `routers/web/repo/issue.go`
`setTemplateIfExists` and `NewIssuePost`); the priority is set by the
operator at triage. The README tells customers how to ask, that every user
reads every ticket (no secrets), the fallback mail, the knowledge base (wiki
and closed issues) and the priorities, with meanings only.

**Why every signed-in user can report** (Forgejo 15.0.10's source):
`HasOrgOrUserVisible` (`models/organization/org.go`) hides a `limited`
organisation only from anonymous visitors; `GetUserRepoPermission` and
`accessLevel` (`models/perm/access/`) give a signed-in, non-restricted user
read access to a public repository and, on an organisation's repository,
each unit's default permission, read; `/issues/new` needs sign-in and read
on issues only (`routers/web/web.go`, `reqRepoIssueReader`; the API's
`reqRepoReader(unit.TypeIssues)`). A **restricted** user would see nothing:
MainBus sets no `restrictedGroup` and no `DEFAULT_USER_IS_RESTRICTED`, so no
authentik user is restricted. Anonymous visitors get 404 for the organisation.

**The Job** `forgejo-support-bootstrap` ([support/job.yaml](support/job.yaml),
[support/bootstrap.sh](support/bootstrap.sh)) runs Forgejo's own image (bash
and curl, no jq), talks to the Service `forgejo-http` in its namespace, and
signs in as the local administrator `mainbus-admin` with basic
authentication from the Secret `forgejo-admin` (files, never variables; the
header is written to a file curl reads, so the password is never printed).
It creates what is missing and updates what differs from Git: the
organisation's name, description and visibility, the repository's units,
the labels (found by name), and the repository's files (one commit, compared
by Git blob hash). It never deletes issues, wiki pages, labels or files, and
never creates users. The wiki's Home page is created once and then left to
the operator. Files edited in Forgejo's web editor are overwritten by the
next run: Git is their source.

**When it runs.** Its files reach it through ConfigMaps with a content hash
in their names, so any change renames a ConfigMap and changes the Job's
pod template. A Job's template is immutable; the Job carries
`kustomize.toolkit.fluxcd.io/force: enabled`, so Flux deletes it and creates
it again, and it runs. Unchanged content leaves the finished Job alone. That
is simpler than a hash in the Job's own name (kustomize cannot generate one)
and than a CronJob (drift between changes is rare and only the operator can
cause it). No `ttlSecondsAfterFinished`: Flux would re-create a collected
Job at every reconcile. To run it again by hand, for example after a change
in the web UI that Git should revert:

```sh
kubectl -n mainbus-forgejo delete job forgejo-support-bootstrap   # Flux re-creates it within 30 minutes
flux reconcile kustomization forgejo-support               # or at once
kubectl -n mainbus-forgejo logs job/forgejo-support-bootstrap      # one line per object: created, updated, unchanged
```

A failed run (after its retries) leaves `forgejo-support` not Ready; the log
names the request and Forgejo's answer. Fix the cause, then delete the Job.
Basic authentication fails if `mainbus-admin` ever enrols in 2FA
(`services/auth/method/basic.go`); it must not.

**Notifications to the operator.** By group sync, not by hand: at every
sign-in through authentik, Forgejo puts members of `mainbus-admins` into the team
`Owners` and takes everyone else out of it (`GROUP_TEAM_MAP_REMOVAL`;
`services/auth/source/source_group_sync.go`), and a user who joins a team
starts watching the team's repositories (`models/org_team.go`
`AddTeamMember`, `AUTO_WATCH_NEW_REPOS`, on by default). Watchers get a mail
for every new ticket and comment while their own mail preference is
"Enabled", the default (`services/mailer/mail_issue.go`;
`ENABLE_NOTIFY_MAIL`, "Mail" below). The
sync happens only at a sign-in, and at the first one too: in 15.0.10 the
automatic registration calls `syncGroupsToTeams` right after it creates the
account (`routers/web/auth/oauth.go`, after `createAndHandleCreatedUser`).
So on a fresh install an operator who signs in only once in
`mainbus-admins` is in `Owners` at once. Sign out and in again with authentik
once only if the account existed before joining `mainbus-admins`, before
the support Job created the organisation (a missing team is skipped), or
before the mapping was first deployed; the check is "Unwatch" on the
repository page ([The local environment](https://docs.hardstaq.com/mainbus/local-environment.html),
"Support tickets"). The break-glass `mainbus-admin` creates the repository and so
watches it at first; the Job removes that watch, because
`mainbus-admin@<domain>` is not a mailbox. `mainbus-admins` are site
administrators anyway (`ADMIN_GROUP`), so the team adds no rights; it adds
the watch, and shows who answers.

**Mapping and CLI** (Forgejo 15.0.10): the sidecar's `GROUP_TEAM_MAP`
(JSON, `{"<group>": {"<org>": ["<team>"]}}`) and `GROUP_TEAM_MAP_REMOVAL`
(`true` or `false`), passed as `--group-team-map '<json>'` and
`--group-team-map-removal=<true|false>` to `forgejo admin auth add-oauth`
and `update-oauth` (`cmd/admin_auth_oauth.go`). `update-oauth` changes only
the settings it is given; the sidecar always gives both, so `false` turns
removal off on the existing source (the chart's bare flag could only turn
it on). An organisation or team that
does not exist yet is skipped with a warning at sign-in, so the order of the
Job and the mapping does not matter.

### Verify

```sh
kubectl -n mainbus-forgejo logs job/forgejo-support-bootstrap | tail -1     # done: 0 change(s) on a re-run
curl -s -u mainbus-admin https://git.<domain>/api/v1/repos/mainbus-support/support/issue_config/validate  # {"valid":true,...}
curl -s -o /dev/null -w '%{http_code}\n' https://git.<domain>/api/v1/orgs/mainbus-support          # 404 without sign-in
```

## Customer objects

The repository the customer's namespaces live in (ADR-0024, "Customer
namespaces: self service through Git";
[platform/customer-namespaces](../customer-namespaces/README.md) has the
model and the contract). [customer-objects/](customer-objects) holds a Job,
`forgejo-customer-objects`, applied by the Flux Kustomization
`forgejo-customer-objects` after `forgejo`, `customer-objects-secrets` and
`customer-policy` (the Job's `team-access.yaml` needs the policy that lets the
identity bind `edit` and `view`), the same pattern as the support Job:

- **Organisation `mainbus-operator`**, visibility `private` (members only).
  authentik's `mainbus-admins` join its team Owners at sign-in (`GROUP_TEAM_MAP`,
  next to the support organisation's; removal on). No customer group is
  mapped to it.
- **Repository `customer-objects`**, private, code only (no issues, wiki,
  pull requests, releases, packages, Actions), branch `master`. Its
  `README.md` and `namespaces/README.md` are converged from
  [customer-objects/repo/](customer-objects/repo); nothing else in it is ever
  updated by the Job (the one file it adds to customer content, and never
  updates, is `team-access.yaml`, below).
- **Account `mainbus-flux`**: local (source 0), restricted, private, never
  an administrator, `read` collaborator on this repository only. Created by
  the Job with the password of the Secret `forgejo-flux` (generated); each
  run signs in as it and resets the password and flags when they drifted.
  Flux's GitRepository holds the same password (`customer-objects-auth` in
  `flux-system`). A Forgejo machine account, not an authentik user; its address
  `mainbus-flux@<domain>` is not a mailbox.
- **Account `mainbus-images`** (ADR-0029): local, restricted, private,
  never an administrator, the only member of the team `images` of
  `mainbus-operator`, whose one unit is packages, write, with no
  repository. Created by the Job with the password of the Secret
  `forgejo-images` (generated), reset when it drifted. `mainbus up` pushes
  MainBus's own image (`mainbus-operator/mainbus`, private like the
  organisation) as it, and the nodes' containerd pulls as it
  ([platform/mainbus-ui/README.md](../mainbus-ui/README.md), "Image"). Not
  an authentik user.
- **Account `mainbus-ui`**: local, restricted, private, never an
  administrator, `write` collaborator on this repository only (no admin:
  no settings, no collaborators). Created by the Job with the password of
  the Secret `forgejo-ui` (generated), reset when it drifted; the UI holds
  the same password (`mainbus-ui-forgejo` in `mainbus-ui`) and commits
  customer namespaces as it, with the person who asked as the commit's
  author ([platform/mainbus-ui/README.md](../mainbus-ui/README.md),
  "Namespaces"). Not an authentik user.
- **The example namespace**: where the installation's `stage` is `lab`
  (ADR-0027, `${mainbus_stage}`), the files of
  [customer-objects/example/](customer-objects/example) go to
  `namespaces/c-example/`, created when missing, never updated. Flux
  substitutes their quota and limits from `environment.yml`
  `customer_namespaces` when it builds the Job's ConfigMap.
- **Team access**: the MainBus UI writes a fifth file, `team-access.yaml` (the
  RoleBindings of `customer-developers` and `customer-viewers`), into every
  new namespace. For each directory `namespaces/c-*/` that has none, the Job
  commits the example's `team-access.yaml` with the namespace's name, in one
  commit, after the example. Create when missing, never touch again: a
  directory that has the file, whatever it holds, is left alone, and
  `access.yaml` is never touched. That is how the operator keeps developers
  out of a sensitive namespace: it commits its own `team-access.yaml` (the
  viewers' binding alone, annotated;
  [platform/customer-namespaces](../customer-namespaces/README.md), "What the
  UI writes"), and no run of the Job brings the standard one back. The Job
  lists the directories with `GET .../contents/namespaces` and reads Forgejo's
  compact JSON with grep and sed, as everywhere in this script.

Idempotent like the support Job; it deletes nothing but an old `main`
branch that `master` already holds ("Branch master"). To run it again:
`kubectl -n mainbus-forgejo delete job forgejo-customer-objects` (Flux
re-creates it).

```sh
kubectl -n mainbus-forgejo logs job/forgejo-customer-objects | tail -1   # done: 0 change(s) on a re-run
flux get sources all -n flux-system | grep customer-objects             # fetched revision master@sha1:...
```

### Branch master

Both repositories the Jobs make, `mainbus-operator/customer-objects` and
`mainbus-support/support`, use the branch `master`. Where one of them still
has a branch `main`, the Job's next run renames it through Forgejo's API
(the same block in both `bootstrap.sh`; `mainbus test` checks it is
identical and runs it against a fake Forgejo,
`tests/customer_layer/test_bootstrap_stage.py`):

1. `master` is created at `main`'s commit
   (`POST /repos/{owner}/{repo}/branches`) when missing;
2. `master` becomes the default branch (`PATCH /repos/{owner}/{repo}`);
3. `main` is deleted (`DELETE .../branches/main`) only while it names the
   same commit as `master`. A `main` that differs is kept and the log says
   `WARNING: branch main at ... differs from master at ...`: merge what it
   has into `master` by hand (a clone as the break-glass administrator,
   `git merge origin/main`, push), then delete `main` in Forgejo's branch
   list. A repository with `master` alone is left as it is.

The files and the example are committed to `master`, Flux's GitRepository
`customer-objects` reads `master`
([platform/customer-namespaces/sync/customer-objects.yaml](../customer-namespaces/sync/customer-objects.yaml)),
and the MainBus UI writes `master` (`customer::BRANCH` in
`rust/src/customer/forgejo.rs`). `customer-objects-sync` and `mainbus-ui`
depend on `forgejo-customer-objects`, which waits for its Job
(`wait: true`), so neither starts before `master` exists.

## Limits

What one owner (a user or an organisation) may keep, so that no customer
fills the volume every repository, the registry and MainBus's own image
share.

| Setting | Where | Samples | Why |
|---|---|---|---|
| The volume `forgejo-data` | `environment.yml` `forgejo.volume_gib`, Flux `forgejo_volume` | 10 GiB | grows online, never shrinks |
| Quota per owner, everything counted | `forgejo.quota_gib`, Flux `forgejo_quota_total`, `[quota.default] TOTAL` | 2 GiB | bounds what one owner takes of the volume |
| Largest LFS object | `forgejo.lfs_max_file_mib`, Flux `forgejo_lfs_max_file_size` (bytes), `[server] LFS_MAX_FILE_SIZE` through `limits.yaml` | 512 MiB | bounds a single upload |
| Largest attachment | `[attachment] MAX_SIZE`, fixed | 100 MiB | screenshots, logs, small binaries; Forgejo's default is 2 GiB. Larger files go to LFS or the registry |
| Repositories per owner | `[repository] MAX_CREATION_LIMIT`, fixed | 100 | the quota bounds size, not number; each repository costs database rows, hooks and index entries the quota does not count. Site administrators are exempt |
| Artifacts kept | `[actions] ARTIFACT_RETENTION_DAYS`, fixed | 14 days | Forgejo's default is 90; artifacts hand build output between jobs and to a reviewer within days. A workflow may still ask for another retention per upload |

Set the three values of a production installation from its number of owners
and what they keep. `mainbus test`, the preflight of `mainbus up` and the
`flux` role refuse values where one owner at its quota, plus one LFS object,
plus 2 GiB for what the operator keeps (MainBus's image, the customer and
support repositories, the queue and indexes: an allowance, which `du -xh -d
2 /data` in the pod measures) would leave less than 20% of the volume free,
the share at which `MainBusForgejoVolumeFillingUp` fires; the samples'
2 GiB, 512 MiB and 2 GiB take 45% of 10 GiB. A change to any of the three
needs `mainbus up` to refresh the ConfigMap `mainbus-environment`, before or
right after Flux reconciles it; a new quota or LFS limit restarts the pod
(the chart's config checksum, and the annotation
`mainbus.hardstaq.com/limits`).

**Why the LFS limit is in a ConfigMap.** Inline in the HelmRelease,
`"${forgejo_lfs_max_file_size}"` loses its quotes when kustomize builds the
directory, before Flux substitutes it; the number reaches Helm, which reads
every YAML number as a float, and the chart writes `LFS_MAX_FILE_SIZE =
5.36870912e+08` into `app.ini`. In [limits.yaml](limits.yaml) the variable is
part of the string `LFS_MAX_FILE_SIZE=<bytes>`, which the chart's
`additionalConfigSources` merges into `app.ini` as it is (`LFS_MAX_FILE_SIZE =
536870912`).

**The quota is soft** (Forgejo 15, `models/quota`). The use is compared with
the quota before an action starts, and the use Forgejo records is updated
after a write, not during it: the action that crosses the quota completes, and
so may a few after it. With a quota of 2 MiB, for example, four writes of 0.9
MiB each were accepted before the recorded use caught up; then the next write
and a new repository both got HTTP 413. A Git push over quota is refused by
the pre-receive hook with "Quota exceeded"
(`routers/private/hook_pre_receive.go`; deleting branches and tags still
works), and the registry and LFS answer 413 (`routers/api/packages/api.go`,
`services/lfs/server.go`). Nothing is deleted: an owner over quota frees space
by deleting, and the operator can raise the quota. So the quota bounds one
owner to about its quota plus what is in flight, not to the byte.

**Per owner, not per installation.** The sum of all owners' quotas can exceed
the volume, and every authentik user may create organisations, each with its
own quota. The quota stops one customer from filling the volume alone; the
alert below is what watches the total. MainBus does not restrict who may
create organisations; Forgejo's setting for it is `[admin]
DISABLE_REGULAR_ORG_CREATION`.

**The operator's owners have no quota.** The quota group
`mainbus-unlimited`, with one rule of the same name (`limit -1` on
`size:all`), holds `mainbus-operator` (the customer repository and
MainBus's own image, ADR-0029: packages count against the owner they are
pushed to, `enforcePackagesQuota`, so without it `mainbus up` could not push
the image once the organisation passed the default quota), the machine
accounts `mainbus-images`, `mainbus-flux` and `mainbus-ui`, the break-glass
`mainbus-admin`, and `mainbus-support` (tickets and their attachments must
never be refused). An owner in a group gets only its group's rules, an
owner in none the default (`models/quota/group.go`, `GetGroupsForUser`).
Created through Forgejo's admin quota API (`/api/v1/admin/quota/rules`,
`/admin/quota/groups`, `.../groups/<group>/users/<owner>`, Forgejo 15.0.10
`routers/api/v1/api.go`) by the customer objects Job (its organisation and
accounts) and the support Job (its organisation), with the same function
in both (`mainbus test` holds them equal); whichever runs first creates the
rule and the group. Idempotent: a re-run says `unchanged`; a rule or member
changed by hand is put back. No `[packages] LIMIT_*`: those apply to every
uploader that is not a site administrator, `mainbus-images` included, and
nothing exempts it (`services/packages/packages.go`,
`CheckSizeQuotaExceeded`); the quota covers packages instead.

**When the volume fills anyway.** Forgejo does not look down: `/api/healthz`
stays 200 with a full disk, so `MainBusForgejoDown` never fires; pushes,
uploads, the MainBus UI's commits to the customer repository and `mainbus
up`'s image push fail. `MainBusForgejoVolumeFillingUp` fires at under 20%
free, a share of the capacity, so it follows `forgejo.volume_gib`
([Alerts](https://docs.hardstaq.com/mainbus/alerts.html#mainbusforgejovolumefillingup)
has the runbook: raise `forgejo.volume_gib`, `mainbus up`, push; Longhorn
expands the volume online).

**Large uploads and Traefik.** Traefik v3's entrypoints end a request that has
not been read whole in 60 seconds (`readTimeout`, which MainBus leaves at its
default). A 512 MiB LFS object needs about 72 Mbit/s to arrive in time; over a
slower VPN or internet link the upload is cut and the client retries. Set
`forgejo.lfs_max_file_mib` to what your users' links carry in that time. It
applies to both of Forgejo's entrypoints (`vpn`, and `websecure` where
`exposure.forgejo` is `public`) and to Vaultwarden's attachments too.

**To check on an installation:** `kubectl -n mainbus-forgejo exec
deploy/forgejo -c forgejo -- grep -A1 -E '^\[(quota|quota.default)\]'
/data/gitea/conf/app.ini`; `kubectl -n mainbus-forgejo logs
job/forgejo-customer-objects | grep quota` (six lines, `added` or
`unchanged`); Site administration, Quota (or `curl -u mainbus-admin
https://git.<domain>/api/v1/admin/quota/groups/mainbus-unlimited/users`);
`mainbus up` still pushing MainBus's image; and a test user's push above 2
GiB refused.

## Configuration choices

- **Limited by default.** New users (created at their first authentik sign-in)
  and new organisations are `limited`: their public repositories are seen by
  signed-in users of the installation only, never from the internet
  ([repository permissions](https://forgejo.org/docs/v15.0/user/collaboration/repo-permissions/)).
  Users can still choose public, limited or private in their profile
  settings, and organisation owners in the organisation's settings.
  Existing accounts keep their visibility; change them by hand if needed.
  authentik cannot set it: Forgejo's OAuth2 registration reads no visibility from
  the token.
- **One replica.** HA Forgejo needs shared (ReadWriteMany) storage for the
  repositories and a shared cache, session store and queue (Valkey or
  similar). MainBus runs none of them, so Forgejo is single-instance, with
  `strategy: Recreate` (the volume is ReadWriteOnce). Upgrades and node
  failures mean a short outage.
- **Issue search in the database.** `indexer.ISSUE_INDEXER_TYPE: db`: no index
  on the volume to keep or rebuild, nothing more to run. What it gives in
  Forgejo 15.0.10 (`modules/indexer/issues/db/db.go`, read at tag `v15.0.10`):
  a case-insensitive `LIKE '%word%'` on the title, the body and the comments
  of issues and pull requests in the repositories searched, a `#123` reference
  matched to the issue's number, and the usual filters (`is:open`, labels,
  assignees, sort). Not: fuzzy matching, stemming or ranking by relevance, and
  with several words only the last one is matched (the loop over the words
  keeps only the last word's condition). Each search is a sequential scan of
  those rows, cheap at the size of an installation's issues. The code search
  (`REPO_INDEXER_ENABLED`) stays off, Forgejo's default, so there is no bleve
  index at all.
- **Placement.** Preferably not on the node of the platform database's
  primary: a soft pod anti-affinity (`preferredDuringScheduling`, weight 100,
  `topologyKey: kubernetes.io/hostname`) against the pods of `mainbus-db` with
  `cnpg.io/cluster: platform` and `cnpg.io/instanceRole: primary`
  (CloudNativePG 1.30's label; `role` is its deprecated alias). Forgejo and
  the primary together can take all of a node's CPU under load. Requests that
  match the use come first (the environment's sizing); this only breaks the
  tie. Soft, in ADR-0032's spirit: a single-replica exception must always find
  a node, so with one node in maintenance, or no other node with room, Forgejo
  starts next to the primary all the same. The scheduler reads it when the pod
  is placed, that is at a restart, an upgrade or `mainbus maintain`'s
  controlled restart; a switchover or failover that later moves the primary
  next to Forgejo moves nothing.
- **No extra services.** The chart bundles no PostgreSQL or Valkey subchart
  (only the Bitnami `common` library), so there is nothing to disable.
  Sessions are in the database (`session.PROVIDER=db`, they survive
  restarts), the cache in memory, the queue in LevelDB on the volume.
- **No self-registration** with a local password, and no OpenID 2.0
  login. Accounts come from the administrator or from a first sign-in
  through authentik ("Sign-in through authentik").
- **Actions enabled; runners in `mainbus-ci`.** A job with `runs-on:
  mainbus`, in an organisation that adds the account `mainbus-ci` to its
  Owners team, runs in a pod of its own ([ci-runners](../ci-runners/README.md));
  anything else queues until a runner of its own label exists. Actions
  resolve `uses:` against Forgejo's default, `https://data.forgejo.org`.
- **Packages and the container registry enabled.**
- **Metrics** on `/metrics`, **open, without a token**. Every
  MainBus installation is reachable only through its VPN, and each is single
  tenant, so whoever reaches `/metrics` is already one of the customer's own
  people or the operator.
  - The endpoint is on the web UI's port, so the Ingress serves it too:
    `https://git.<domain>/metrics` answers anyone on the VPN, and any pod in
    the cluster reaches `forgejo-http:3000/metrics`. **With
    `exposure.forgejo: public`** (https://docs.hardstaq.com/mainbus/environments.html#the-exposure-section)
    it answers the internet as well: before you set `public`, add a rule
    that keeps `/metrics` off the `websecure` entrypoint.
  - `config.metrics.TOKEN: ""` in the HelmRelease, and no
    `FORGEJO__METRICS__TOKEN`. Leaving the token out is not enough: the
    chart's `environment-to-ini` updates the `app.ini` on the volume in
    place, and a TOKEN an earlier start wrote there stays when nothing
    replaces it. An empty token means open, not disabled: Forgejo then
    serves `/metrics` with 200 and no header; with a token it answers 401
    without the header, and with `ENABLED=false` 404. The chart sets
    `ENABLED` from `metrics.enabled` alone.
  - `metrics-token` stays in the generated Secret `forgejo-config`, unused:
    removing it would mean editing an encrypted Secret in every environment.
    A scrape with it would need RBAC that lets Alloy read that Secret, which
    also holds the database password, SECRET_KEY, INTERNAL_TOKEN and the JWT
    secrets.
  - Scraped by Alloy through the ServiceMonitor `forgejo`
    ([monitoring/servicemonitor.yaml](monitoring/servicemonitor.yaml)):
    Service `forgejo-http`, port `http`, every 30 s with a 20 s timeout as
    authentik's, since the answer comes from the busy web process and counts
    Forgejo's objects in the database on each scrape. No authorization, no
    Role for Alloy. Applied by `forgejo-monitoring` ("Order"). The chart's
    own ServiceMonitor stays off (`metrics.serviceMonitor.enabled: false`):
    nothing outside a `monitoring/` directory renders one (mainbus test).
    To check it: `curl -s https://git.<domain>/metrics | head` from the VPN,
    and `up{namespace="mainbus-forgejo"}` in Grafana.
- **Hardened pod**: non-root (UID 1000), no privilege escalation, all
  capabilities dropped, RuntimeDefault seccomp. The root file system is
  writable.
- **Mail** through the Mail Relay ([platform/mail-relay](../mail-relay/README.md),
  ADR-0018): `[mailer]` with `PROTOCOL = smtp` to `mail-relay.mainbus-mail-relay.svc:587`,
  no credentials, the environment's sender and Reply-To; notification mail on
  (`ENABLE_NOTIFY_MAIL`, each user can turn it off). Test it from **Site
  Administration**, **Configuration**, **Mailer configuration**, **Send
  testing email**. People who sign in through authentik reset their password in
  authentik; the local break-glass account is reset from its Secret. Mail
  cannot go elsewhere: the pod reaches TCP 25, 465, 587 and 2525 only on
  the relay, so a mailer setting pointed at a provider times out; webhooks,
  mirrors and migrations on every other port are unchanged
  ([../mail-relay/README.md#smtp-egress](../mail-relay/README.md#smtp-egress)).
- **Sizing**, from a load test of a company with 20 active people: requests
  250m CPU and 384 MiB, memory limit 1.5 GiB, no CPU limit (parallel
  `pack-objects` exceed 1 GiB; git is bounded by `[git.config]` and a daily
  `git gc`, "Git in flight"); the sidecar `login-source` 10m and 32 MiB, limit
  192 MiB; the volume is the environment's (10 GiB take 20 GiB of Longhorn
  with two replicas, 30 GiB with the default three), which grows online
  ("Limits"). The requests and limits are the code defaults; an environment
  overrides them in its `environment.yml` as `sizing.forgejo.forgejo` and
  `sizing.forgejo.login-source`, the bootstrap Jobs as
  `sizing.forgejo.support-bootstrap` and
  `sizing.forgejo.customer-objects-bootstrap`
  ([platform/sizing.md](../sizing.md)).

## Branding

Forgejo carries MainBus's name and the hardstaq mark where Forgejo's own
settings and its documented custom-files directory allow it, and nowhere else:
no template, no locale file, no rebuilt image (https://docs.hardstaq.com/mainbus/licences.html#the-rule-that-follows).
The images are in [branding/](branding/README.md), which names the
brand kit file each came from.

| What | How | Where it shows |
|---|---|---|
| The name | `APP_NAME: MainBus`, `APP_SLOGAN` empty | the tab title ("Sign in - MainBus"), the web app manifest, the mails, the sharing card; also the issuer an authenticator app shows for a new local two-factor enrolment |
| The start page | `LANDING_PAGE: login` | anonymous visitors of `/` get 303 to the sign-in page, not Forgejo's start page; public repositories stay reachable by their URL; `scripts/smoke.sh` accepts any 2xx or 3xx for `/` |
| The page's own words | `ui.meta` (`AUTHOR`, `DESCRIPTION`, `KEYWORDS`), `other.SHOW_FOOTER_TEMPLATE_LOAD_TIME: false` | the page head, and no "Page: 1ms Template: 0ms" in the footer |
| Logo, tab icon, touch icon, card image | the ConfigMap `forgejo-branding`, mounted as a directory at `/data/gitea/public/assets/img` | the navigation bar and every page; Forgejo serves `/assets/img/<file>` from there before its own |
| The sign-in button's icon | `--icon-url "$ICON_URL"` (`/assets/img/logo.svg`) in the `login-source` sidecar | the "Sign in with MainBus" button; one icon for both themes |

**What stays.** The words "Sign in with" are Forgejo's own text and the login
source is named `MainBus` (the name is in the redirect URI,
"Sign-in through authentik"), so the button reads "Sign in with
MainBus". The local form and the break-glass account stay
(`ENABLE_INTERNAL_SIGNIN` is not touched). "Powered by Forgejo", the version,
the Licenses link and the Help link to forgejo.org stay: hiding them would take a
template, and a copy of a Forgejo template is a modified copy of GPL code.
Forgejo's accent colour and its other images (the default avatar and
repository picture) stay Forgejo's; the button and the links are not MainBus
orange.

**Why a directory, and why optional.** The runtime makes one empty root-owned
file in the data volume for every `subPath` target, and the file outlives the
mount: once a file mount is gone, Forgejo serves `/assets/img/logo.svg` with
200 and 0 bytes, an empty logo that uid 1000 cannot delete. Mounted as a
directory (no `subPath`), the mount leaves only the empty directories
`public/assets/img`, and a file that is not in the directory falls through to
Forgejo's own. The volume is `optional: true` because Forgejo is one replica
with the strategy Recreate: a missing or misnamed ConfigMap must not keep Git,
the registry and the web interface from starting; without it the stock images
show. The mount is in the server container only, not in the init containers
(`init-directories` must create `/data/gitea` as uid 1000 before anything is
mounted into it) and not in the `login-source` sidecar (a test pins that
container's mounts).

**Changing an image.** Copy the new file over the old, byte for byte, and put
the new digest (the command is in [branding/README.md](branding/README.md)) into
the pod annotation `mainbus.hardstaq.com/branding`: the mounted directory
refreshes by itself, but the annotation restarts the pod, so the sign-in
button's icon and the browsers see one consistent change. `mainbus test`
checks the digest.

**Restart.** A change to the branding's settings or images restarts the pod
with the strategy Recreate, so Git, the registry and the web interface are
down for the pod's start (about 35 s in our measurement of a first start, plus
the time to attach the volume). Flux reads `customer-objects` from this
Forgejo, so that source may go red for a minute. Sessions are in the database
and survive. Run `mainbus up` for components that pull from this registry (the
MainBus interface image) only after this pod is Ready and the sidecar's log
says `applied`.

**Removing it.** A `git revert` takes the volume, the mount, the settings and
the ConfigMap away; the images fall through to Forgejo's own and the tab title
returns. What stays is in the database: the login source keeps the icon URL it
was given, `/assets/img/logo.svg`, which then shows Forgejo's own logo on the
button. To clear it, run once in the server container (`kubectl -n
mainbus-forgejo exec deploy/forgejo -c forgejo -- forgejo admin auth
update-oauth --id <id> --icon-url ""`, the id from `forgejo admin auth list`).

## Git over HTTPS

Git goes over HTTPS only, on every provider (ADR-0038). Clone and push with
`https://git.<domain>/<owner>/<repo>.git`, signing in with the Forgejo user
name and an access token (**Settings**, **Applications**, **Generate new
token**, scope `repository`: read, or read and write to push), not a
password: people who sign in through authentik have no Forgejo password to
give Git. It goes through the Ingress, so it follows `exposure.forgejo`:
through the VPN, and from the internet too when the environment sets
`public` (ADR-0026).

- `DISABLE_SSH: true`, `START_SSH_SERVER: false`: no SSH clone URLs, and
  the rootless image's built-in SSH server is not started (the chart starts
  it for the rootless image unless told).
- No `forgejo-ssh` Service: the chart renders it whatever the values say
  (`templates/gitea/ssh-svc.yaml` has no switch), so a postRenderer patch
  deletes it (`$patch: delete`). The chart still declares the container port `ssh`
  (2222) on the pod, where nothing listens.
- No address, DNS name or Flux variable for Git over SSH. On Hetzner Cloud
  the Load Balancer has no service on 22 and Traefik no entrypoint for it.

### Git in flight

At most **16 Git requests in flight per Traefik pod**; the 17th gets HTTP
429 from Traefik (`max connections reached: 16`) and never reaches
Forgejo. Git shows `The requested URL returned error: 429`; the client
retries (CI should). Declared in [git-limit.yaml](git-limit.yaml): a
second Ingress, `forgejo-git`, for the same host, entrypoints and
certificate as the chart's, whose path is the regular expression
`/(info/refs|git-upload-pack|git-receive-pack)` (Traefik's
`router.pathmatcher: PathRegexp`; unanchored, so with and without `.git`),
with two Middlewares in this order: `forgejo-git-bucket` sets the header
`X-Mainbus-Git-Bucket: forgejo` on every request, overwriting a client's,
and `forgejo-git-limit` (`inFlightReq`, `amount: 16`) counts by that header.
Traefik orders routers by rule length, so these paths take this router
and everything else takes the chart's `PathPrefix("/")`.

**Why.** Forgejo has no setting that bounds concurrent Git operations, so
every request that arrives starts its processes, and the memory limit is the
only bound. In a load test at 3.5 times the load of a 300-person company,
about 600 git child processes filled the memory limit and Forgejo was
OOMKilled; it came back in about 30 s with no data lost. A 429 at the door is
cheaper than an OOM kill, which also ends every clone and push in flight.

**Only the Git paths.** These are the requests that start git processes
(`git upload-pack` with `pack-objects` for a clone or fetch, `git
receive-pack` and the hooks for a push). Not limited: pages, the API,
LFS objects and the registry (files on the volume, no git process), and
`/user/events`, the event stream every open browser holds for as long as
the page is open (Forgejo 15.0.10, `routers/web/web.go`,
`routing.MarkLongPolling`): a limit on the whole host would spend its
slots on idle browsers. If pages and the API start most of the git processes
in your installation, add a second, larger limit on the chart's Ingress (with
`/user/events` on an Ingress of its own, outside it).

**One bucket, not one per address** (`sourceCriterion`). Over the VPN
every client arrives as wg-portal's pod address, which masquerades
([platform/wg-portal](../wg-portal/README.md); the same in every
installation), so a per-address limit would be the whole company's only
by accident. Where Forgejo is public and the addresses are real (Hetzner
Cloud's Load Balancer sends PROXY protocol), a per-address limit gives
each address its own 16 and leaves the total, which is what runs out of
memory, without a bound. Not `requestHost` (the default of `inFlightReq`)
either: Traefik counts the Host header as sent (oxy 2.1.0,
`utils.extractHost`, case and port included), while the router matches it
case-insensitively, so `GIT.<domain>` would open a second bucket. The
header set by the first Middleware is the same for every request.
Fairness is not given: one CI run cloning in parallel can take every slot
and the others get 429 meanwhile. On the public entrypoint, where addresses
are real, a per-address limit can be added next to this one.

**Per Traefik pod.** Each Traefik pod (one per node, a DaemonSet) counts
its own requests. Over the VPN that is the whole installation's bound:
`traefik-vpn` sends to the Traefik pod on the caller's node
(`internalTrafficPolicy: Local`, [platform/traefik](../traefik/README.md)),
and the caller is wg-portal's single pod. On the public entrypoint
(`exposure.forgejo: public`) requests spread over every node's Traefik,
so the bound is 16 times the nodes, 48 on three.

**Why 16.** Git operations in flight, estimated by Little's law from the
rates and latencies of load tests (rate times the median, a lower bound, and
rate times the mean of median and p95, closer to the mean), with a memory
limit of about 1.2 GiB:

| Load (company of 300) | In flight | Forgejo |
|---|---|---|
| Normal day | 0.5 to 1 | fine |
| The peaks: a Monday morning, a release day | 3 to 9 | fine |
| Twice the load | 7 to 39 | slow: latencies p95 14 to 50 s |
| 3.5 times the load | 16 to 60 | OOMKilled |

16 holds a 300-person day at its peaks (an operation is one HTTP request
at a time: a fetch is the ref advertisement, then one or two
`git-upload-pack` requests), 50 people need about a sixth of that, and
from twice the load on, the requests over 16 get 429 instead of piling up.
It is fixed, the same in every environment, like Vaultwarden's rate limits.
The memory limit stays the backstop: a clone of a large repository has a
`pack-objects` of its own size.

**Memory for 16 in flight.** With git's defaults (one thread per core, delta
search on files up to 512 MiB), a `pack-objects` on a repository with about
220 MiB of loose objects takes about 230 MiB, and three in parallel exceed a
limit of 1 GiB. So `[git.config]` sets `pack.threads=1` and
`core.bigFileThreshold=4m`, and `[cron.git_gc_repos]` runs `git gc` daily.
With these settings the same `pack-objects` takes about 22 MiB: 16 in flight
come to about 380 MiB, plus about 290 MiB resident under load, about 670 MiB
of the 1536 MiB limit. This is a calculation: watch the memory panel of the
dashboard if your repositories are larger.

**If a Middleware is missing or wrong**, Traefik drops the router
`forgejo-git` and the Git paths fall through to the chart's Ingress: Git
works, without the limit. The order matters: with the limit first, every
request would count in the bucket of whatever header it brought.

**To check on an installation:** `kubectl -n mainbus-forgejo get
ingress,middleware`; a clone works; Traefik's
`traefik_entrypoint_requests_total{code="429"}` counts the refusals (by
entrypoint only: Traefik's router metrics are off). A load test past
twice the load of 300 people should show 429 on fetches and pushes
and no OOM kill.

## Operating

```sh
kubectl -n mainbus-forgejo get helmrelease,pod,svc,ingress,pvc
kubectl -n mainbus-forgejo logs deploy/forgejo -c configure-gitea   # migrations, admin user
kubectl -n mainbus-forgejo logs deploy/forgejo -c login-source       # the login source MainBus, retries
kubectl -n mainbus-forgejo exec deploy/forgejo -- forgejo admin auth list
kubectl -n mainbus-forgejo exec deploy/forgejo -- forgejo admin user list
curl -s https://git.<domain>/metrics | head                         # from the VPN, no token
```

## Known limits

- **One replica**, so an upgrade or a lost node is a short outage
  ("Configuration choices", One replica).
- **`exposure.forgejo: public`** also publishes `/metrics` unless you add a
  rule for it ("Configuration choices", Metrics).
- **Leavers.** Access tokens outlive a person's removal from authentik:
  disable their Forgejo account by hand (Site administration, User
  accounts).
- **Organisations.** Every signed-in user may create organisations, each with
  a quota of its own ("Limits").
- **Customer groups are not mapped to teams.** `GROUP_TEAM_MAP` maps
  `mainbus-admins` only; an organisation's owners manage its teams in
  Forgejo.
- **Restore.** The repositories volume (`forgejo-data`, Longhorn's group
  `backup`) and the database (with the platform database's) are backed up to
  the backup store (ADR-0031). Rehearse the restore on a non-production
  installation first (https://docs.hardstaq.com/mainbus/backups.html).
- **Forgejo upgrades.** The bootstrap Jobs read Forgejo's JSON with grep and
  sed (no jq in the image): check them on every upgrade (field order of
  `modules/structs/issue_label.go`).
- **Forgejo's defaults** hold for anonymous read access of public
  repositories (`REQUIRE_SIGNIN_VIEW: false`) and for `DEFAULT_ACTIONS_URL`
  (data.forgejo.org, not a mirror).
- **No Flux notifications to Forgejo.** Flux's Gitea provider has a reported
  connection leak (ADR-0006).

## Dashboard

[forgejo.json](../monitoring-metrics/dashboards/forgejo.json) in Grafana's
folder MainBus. Forgejo's `/metrics` carries only object counts (`gitea_*`:
users, repositories, issues), so the rest comes from elsewhere. Requests, 5xx
and latency: Traefik's service `mainbus-forgejo-forgejo-http-http`.
**Registry**: pulls (GET and HEAD of manifests), pushes (PUT of manifests),
blob downloads and uploads, errors by status, failed blob uploads and p95
latency, counted from Forgejo's request lines in Loki (`router: completed
<method> <path> for <ip>, <code> ... in <ms>ms`; 401, the token challenge,
left out), the other package registries (`/api/packages/`) the same way; bytes
in and out from Traefik for all of Forgejo (router metrics are off, so the
registry's share is not separate); package storage as part of `forgejo-data`'s
use (repositories, packages, LFS, Actions logs and the queue share it).
**Queues and Actions runners**: Forgejo exports no queue or worker metrics, so
the dashboard counts queue warnings and errors in its logs (Site
administration, Monitoring, Queues shows lengths and workers live), and
runners by their calls to `RunnerService` (FetchTask, UpdateTask, UpdateLog):
**Runners polling** reads No runners until one is registered. The registry and
runner panels parse log lines, so they cost Loki more than the rest; at the
default hour that is a few tens of thousands of lines under load.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
