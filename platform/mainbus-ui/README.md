# mainbus-ui: the MainBus UI

The page a person opens first: signed in through authentik, it links to every
tool of the installation and to support (ADR-0024, "MainBus UI, minimal").
MainBus's own code, in Rust (ADR-0033). Check the sign-in, the namespaces
page and the backups pages on a non-production installation first ("First
deployment" and the three checks after it).

| | |
|---|---|
| Code | `rust/src/bin/mainbus-ui.rs` (the program), `rust/src/ui` (pages, cookies, metrics, the command line page), `rust/src/oidc.rs` (sign-in), `rust/src/customer` (customer namespaces: the rules, the files, Forgejo and the Kubernetes API), `rust/src/backups` (the backups pages' library: the Kubernetes API client with the person's token, the read model, the objects, the forms' rules, the YAML), `rust/src/http.rs` (the HTTP server); the crates of ADR-0033 only, pinned by `rust/Cargo.lock` |
| Image | `git.<domain>/mainbus-operator/mainbus:<version>@<digest>` (with `vpn-leavers`), in the installation's own Forgejo registry; pinned in the release file's `mainbus`, pushed by `mainbus up` (ADR-0029) |
| Deployed as | plain manifests in this directory: Deployment, Service, Ingress, NetworkPolicy; the certificate in `certificate/`; the PodMonitor in `monitoring/` |
| Namespace | `mainbus-ui`, Pod Security `restricted` enforced |
| Address | `https://ui.<domain>` (key `mainbus_ui`, https://docs.hardstaq.com/mainbus/naming.html), Traefik entrypoint from `exposure.mainbus_ui` (default `vpn`) |
| Sign-in | authentik, OIDC application `mainbus-ui` (`platform/authentik/blueprints/mainbus-ui.yaml`), any authentik user; the namespaces page only for `customer-admins` and `mainbus-admins`; the backups pages only for `customer-admins` and `customer-developers` where they have `edit`, namespace by namespace as the API server allows, never for `mainbus-admins` or `mainbus-viewers` ("Backups"); the command line page for anyone signed in, which only explains `mainbus kubeconfig` (no token), and its public document `/kubectl/cluster` for anyone, no sign-in, nothing secret ("Command line") |
| Writes | the customer repository `mainbus-operator/customer-objects`, as the Forgejo machine account `mainbus-ui` ("Namespaces"); also the person's own objects in customer namespaces, with the person's own token, create only: VolumeSnapshots, PersistentVolumeClaims, CloudNativePG Clusters and ScheduledBackups, the ObjectStore `db-backup` ("Backups"). The UI holds no write right of its own in Kubernetes |
| Reads in Kubernetes | the person's token for the backups pages (everything they show of a customer namespace, the customer namespaces' list, the person's own reviews); as its ServiceAccount, read only (`rbac.yaml`, "Pod security"): get on the Kustomization `flux-system/customer-objects`, and get and list on Longhorn's volumes and backups in `longhorn-system` for the backups pages' nightly column ("Backups") |
| Flux Kustomizations | `namespaces`, `mainbus-ui-secrets`, `mainbus-ui-certificate`, `authentik`, `traefik`, `forgejo-customer-objects` (the registry account), then `mainbus-ui`; `mainbus-ui-monitoring` (`monitoring/`, the PodMonitor) after `namespaces` and `monitoring-metrics` only |

## Why the hostname `ui`

Short, and says what it is to someone who never heard the component names.
`mainbus.<domain>` would repeat the product in every customer's own domain;
`portal` is easy to confuse with the VPN's portal (`vpn.<domain>`). The
names are fixed by design (https://docs.hardstaq.com/mainbus/naming.html), so this is the one choice for
every installation.

## What it does

- **Sign-in through authentik:** OIDC authorization code with PKCE (S256), as a
  confidential client (client secret with HTTP basic). Discovery runs on the
  first sign-in and is kept once it worked, so the UI starts and its support
  page works while authentik is down.
- **Home page:** one link per platform tool, with the component's name and
  what it is (https://docs.hardstaq.com/mainbus/naming.html: a name always comes with its function for a
  customer). The hosts come from `mainbus_hostnames` through Flux
  (`MAINBUS_HOST_<KEY>` in deployment.yaml); `mainbus test` fails if a tool is
  missing in the Deployment or in the UI's table (`TOOLS`, `rust/src/ui/mod.rs`).
  Each tool reachable only through the VPN is marked `VPN`, from its
  `exposure.<key>` (ADR-0026; `MAINBUS_EXPOSURE_<KEY>`, the Flux variable
  `<key>_exposure`), and the page promises the VPN only for those; a tool
  without a value is shown as VPN only.
- **Who is signed in:** the header says "Signed in as" and the **user name**
  (authentik's `preferred_username`, for example `jdoe`), never the real
  name; the name is the fallback only for an account with no user name. The
  real name shows nowhere in the UI.
- **Tools open in a new tab:** a link that leaves the UI for a tool (the
  tiles of the home page, the support repository on the home and support
  pages) has `target="_blank"` and `rel="noopener noreferrer"`, so the UI
  stays open in its own tab, and the tool gets no `window.opener` and no
  Referer (the UI sends `Referrer-Policy: same-origin` anyway). The UI's own
  pages (Namespaces, Support, the home link, sign out) open in the same tab;
  the support page's mail link is neither and opens the mail program.
- **Installation and stage:** every page names the installation (the
  environment's name, `MAINBUS_UI_INSTALLATION`) in the header and the tab
  title, and marks a stage other than `prod` ("Lab installation, not
  production", ADR-0027; `MAINBUS_UI_STAGE`, `prod` when absent), so
  several installations open side by side stay apart.
- **Support:** a section on the home page and a page `/support`, without
  sign-in, linking to the support repository (`mainbus-support/support` in
  Forgejo, ADR-0025) and the fallback mail (`support.email`, as
  `MAINBUS_UI_SUPPORT_EMAIL`). Tickets and their status are in Forgejo, not
  here.
- **The support link's target is the single sign-on start, its text the
  repository.** The repository is not public and Forgejo answers 404 to a
  person who is not signed in to it, so the link on the home page and on the
  support page goes to
  `https://git.<domain>/user/oauth2/MainBus?redirect_to=%2Fmainbus-support%2Fsupport`
  (`MAINBUS_UI_SUPPORT_SIGNIN_URL`): Forgejo starts the sign-in through
  authentik at once and returns the person to the repository (one already
  signed in to authentik types nothing; one already signed in to Forgejo is
  not turned away either: the route has no sign-out requirement, so it is one
  more round trip through authentik and no typing). The support page still
  prints the plain address (`MAINBUS_UI_SUPPORT_URL`) as the link's text. Two
  variables and no code that builds an address: the UI does not know Forgejo's
  login source, and the one other place that needs the same address,
  authentik's footer link, has to be written in YAML anyway. `MainBus` is the
  source's name, `SOURCE_NAME` of `platform/forgejo/helmrelease.yaml` (never
  renamed, it is in the redirect URI); `mainbus test` reads it from there and
  fails if this value or authentik's link says another. After the first
  deployment, follow the link once in a browser and check that it lands on the
  repository. Both addresses are required: the UI does not start without them.
- **Sign-out** ends the UI's session, then authentik's (its end-session page).
  The form's answer redirects to authentik, another origin, and browsers check
  each redirect of a form submission against the page's `form-action`, so
  the Content-Security-Policy allows authentik's origin there besides `'self'`.

Plain HTML, one stylesheet, **no JavaScript**: the
Content-Security-Policy forbids scripts altogether. Skip link, visible focus,
landmarks and labels, contrast of at least 4.5:1 in light and dark schemes.

### How the session works

No server-side state: the session is a cookie with the person's name,
e-mail, username and groups, signed with HMAC-SHA256 (the generated
`session-secret`), valid 12 hours. During sign-in a second cookie (10
minutes, path `/auth/`) carries the state, nonce and PKCE verifier. Both are
`HttpOnly`, `Secure`, `SameSite=Lax`. Signed, not encrypted: they hold
nothing the person may not see about themselves.

A third cookie, `mainbus_ui_kube`, holds the person's authentik ID token for
the backups pages, which send it to the Kubernetes API server as the person's
own bearer token ("Backups", "The token cookie"). It is **encrypted**: the
token is a credential, so the browser's copy must be useless outside the UI.
Any replica serves any request: the UI runs two (ADR-0032,
https://docs.hardstaq.com/mainbus/replication.html), spread one per node, with
a PodDisruptionBudget that keeps one up (`pdb.yaml`).

Removing someone from authentik does not end a UI session already open (at most
12 hours). The links are harmless, since every tool checks access itself;
the namespaces page acts only on a sign-in at most 10 minutes old
("Namespaces"), so authentik checks the account and its groups again first.
The backups pages act only with the person's ID token, from the sign-in of
the session (at most 12 hours old), which the API server checks itself on
every call.

### Why the ID token's signature is not checked

The ID token comes straight from authentik's token endpoint, over TLS that the
UI verifies against mainbus-ca, in exchange for a one-time code, the client
secret and the PKCE verifier. OpenID Connect Core 1.0, section 3.1.3.7, rule
6, lets the TLS server validation stand in for the signature in exactly this
case, which keeps the program free of a JWT library. Issuer, audience,
authorized party, expiry and nonce are still checked (`rust/src/oidc.rs`). An
ID token from anywhere else must never be handed to that module. The token
the backups pages keep is no proof of anything to the UI either: the UI only
forwards it, and the Kubernetes API server checks its signature with
authentik's keys before it believes it (ADR-0017).

## Namespaces

Self service (ADR-0024): a customer admin creates a namespace at
`/namespaces`, and sees how Flux applies it.

- **Who:** members of `customer-admins`, and the operator (`mainbus-admins`,
  which the groups claim carries only for the operator's usernames,
  `platform/authentik/blueprints/claims.yaml`). Everyone else sees neither
  the link nor the page (404).
- **A fresh sign-in:** the groups come from the sign-in. A session signed
  in more than 10 minutes ago is sent through authentik again before the page
  shows or acts (silent while authentik's own session lasts), so a person
  removed from the group or deactivated in authentik cannot act on an old
  session. The form is refused when the browser says it comes from another
  site (`Origin`, `Sec-Fetch-Site`), on top of the `SameSite=Lax` cookie.
- **The name:** the person types `<name>` and gets `c-<name>`, checked with
  the policy's rules (format, the `mainbus` prefix, the reserved platform
  names; a Rust test compares them with
  `platform/customer-namespaces/policy/namespace.yaml`). The policy stays
  the authority.
- **Developers:** the form's select, "can deploy" (the default) or "read
  only". It decides the developers' binding in `team-access.yaml`:
  `customer-developers-edit` (Kubernetes' `edit`) or
  `customer-developers-view` (`view`: no Secrets); the viewers' binding
  (`customer-viewers-view`) is always written. A value that is neither is
  refused (422, nothing committed), never read as "can deploy". To change the
  choice afterwards, edit that one file in Git.
- **The commit:** the five files of the contract
  (platform/customer-namespaces/README.md, "What the UI writes") at the
  environment's defaults (`customer_quota_*`, `customer_container_*`), with
  one RoleBinding of `admin` for `customer-admins` (`access.yaml`, never
  rewritten) and the two of `team-access.yaml`, in one commit to `master`
  through Forgejo's API (`POST /repos/{owner}/{repo}/contents`). The
  committer is the machine account `mainbus-ui`; the author is the person,
  name and e-mail from the authentik claims (the machine account when the
  person has no e-mail); the message names the username. A namespace
  already in the repository is refused, and Forgejo refuses the commit if
  one of its files appeared meanwhile.
- **The status:** the repository's namespaces, each `Applied` when it is in
  the Kustomization `customer-objects`' inventory; that Kustomization's
  Ready condition, reason and message (a refusal by an admission policy
  names the policy), its last applied commit, and whether that is the
  repository's latest. The namespaces page holds the form, so it **never
  reloads itself** (a reload empties what a person is
  typing): after a create it says the namespace was saved, shows
  its state as Flux reports it now, and offers "Check again" (a plain GET of
  the same page) and a link to `/namespaces/status?ns=c-<name>`. That page
  has no form and no input, not even the sign-out button, and reloads every
  10 seconds while Flux has neither applied nor refused the commit; it
  stops, with a link back, once the namespace is `Applied`, Flux refused it
  (its message is shown), or the repository or Flux cannot be read. It has
  the namespaces page's authorisation (a sign-in, at most 10 minutes old, of
  `customer-admins` or `mainbus-admins`; 404 for everyone else) and only
  reads. Without `ns` (the link on the namespaces page when nothing was just
  created) it follows the latest commit and says so, never that something
  was saved. The 303 after the POST stays, so a reload never sends the form
  again.
- **Not in the UI:** changing a quota (within `max_quota`), more
  RoleBindings, deleting (the operator's, by hand).

| | |
|---|---|
| Forgejo account | `mainbus-ui`: local, restricted, private, never an administrator, never an authentik user, `write` collaborator on `mainbus-operator/customer-objects` alone; created and converged by the Job `forgejo-customer-objects` |
| Its password | generated: `customer-objects/forgejo-ui.sops.yaml` (for the Job) and `mainbus-ui/mainbus-ui-forgejo.sops.yaml` (for the UI), one value; basic authentication over the in-cluster Service `forgejo-http.mainbus-forgejo.svc:3000`, plain HTTP as Flux's GitRepository |
| Kubernetes identity | ServiceAccount `mainbus-ui`; for this page, Role and RoleBinding `mainbus-ui-customer-objects` in `flux-system`: `get` on `kustomizations.kustomize.toolkit.fluxcd.io` named `customer-objects`, one verb on one object. Its only other grant is the backups pages' read-only Role `mainbus-ui-longhorn-backups` in `longhorn-system` (`get` and `list` on Longhorn's volumes and backups, "The nightly column"); nothing cluster-wide ("Pod security"). The projected token (rotated by the kubelet, read again for each call) and the cluster CA |

Why a machine account and not the person's own Forgejo account: the
repository is private to the operator's organisation, and customers must
not push to it directly (Flux applies whatever is there, within its
identity's limits). The UI is the one writer besides the operator, and the
author field keeps who asked in the history.

Why a service account and not the person's identity (ADR-0017 prefers
that for the cluster UI): the object is the operator's, in `flux-system`,
and customers have no right on it; the UI shows only its status, through
one `get`.

## Backups

Self-service backups of a customer namespace, on top of the customer data
backups of ADR-0045: see a namespace's claims, volume snapshots, databases and
archives, and make something new from them, without kubectl and without a
ticket. The pages need the MainBus UI's line in the API server's
authentication configuration ("Check the backups pages"). Code:
`rust/src/ui/backups.rs` (handlers, guards, logs),
`rust/src/ui/backup_pages.rs` (the HTML), `rust/src/backups` (the library:
`api.rs`, `model.rs`, `objects.rs`, `rules.rs`, `yaml.rs`, `quantity.rs`), the
sign-in's token in `rust/src/oidc.rs` (`exchange_tokens`) and
`rust/src/ui/cookie.rs` (`seal`, `open`). On whenever the namespaces page is
(`MAINBUS_UI_FORGEJO_URL` set): the same API server, the same cluster CA, no
variable of its own; the dashboard link takes Grafana's host from
`MAINBUS_HOST_MONITORING_METRICS` (none: no link).

### Who

Members of `customer-admins` and `customer-developers` see the "Backups" link,
the home page's panel and the pages; everyone else gets 404, as for the
namespaces page. Never the operator: a member of `mainbus-admins` or
`mainbus-viewers` gets 404 and no token cookie even beside a customer group
(`REFUSED_GROUPS`), because the API server refuses a MainBus UI token that
carries one of those groups (below). The operator manages backups with kubectl
or Headlamp. Namespace by namespace the API server decides: a customer
namespace is listed, and opens, only if a SelfSubjectAccessReview with the
person's token allows `create` on `volumesnapshots.snapshot.storage.k8s.io` or
on `clusters.postgresql.cnpg.io` there, the rights ADR-0045 aggregates into
Kubernetes' `admin` and `edit`. So a developer whose namespace gives them
`view` ("read only", "Namespaces") does not pass, and if you narrow who may
create databases (ADR-0045) the pages follow with no change. Each of the four
forms shows only if the person may create what it creates (five reviews per
namespace: volumesnapshots, persistentvolumeclaims, clusters,
scheduledbackups, objectstores); any other namespace, action or method is 404.

### Whose identity, and why

**The UI adds no power.** Every call about a customer namespace, the list
of namespaces and the reviews carry the signed-in person's own authentik ID
token. The API server trusts the UI's OIDC client as its third issuer
(`cluster_access_oidc_clients`, `{application: mainbus-ui, client_id:
mainbus-ui}`; [Cluster access](https://docs.hardstaq.com/mainbus/cluster-access.html#the-mainbus-uis-backups-pages),
"The MainBus UI's backups pages"), so it sees the same user
`oidc:<hashed user ID>` and groups `oidc:<group>` as through kubectl or
Headlamp: RBAC, ADR-0045's admission policies, CloudNativePG's webhook and
the quota judge the person, and the API server's audit log names the
person, not the UI. `/backups` shows the live proof: "Kubernetes knows you
as `<username>`, in `<groups>`", the API server's own answer to a
SelfSubjectReview (as `kubectl auth whoami`).

Why the person's token and not a ServiceAccount, unlike the namespaces page:
these objects are the customer's own, in their namespace, where RBAC and
ADR-0045's policies already say what each person may do. A UI with write
rights of its own there would be a confused deputy in every customer
namespace, would have to repeat those rules, and would need a ClusterRole,
which `mainbus test` forbids; impersonation is cluster-admin in effect. The
decision is ADR-0017's. What it costs: the API server trusts one more issuer,
and a UI ID token is an API credential until its `exp`, kept as below.

**Never worth more than a customer's.** Everyone who opens the UI passes an
ID token through it, the operator too, and `oidc:mainbus-admins` is
`cluster-admin`. So the line carries `refused_groups: [mainbus-admins,
mainbus-viewers]`: the API server refuses a `mainbus-ui` token whose groups
hold either (a user validation rule on that authenticator only,
[platform/cluster-access](../cluster-access/README.md), "Never an
operator's token through the UI"). A compromised UI process or a stolen
UI cookie then yields at most a customer's rights, never the operator's.
`REFUSED_GROUPS` (`rust/src/ui/backups.rs`) repeats the list, and a Rust
test holds it to the Ansible line.

The UI's ServiceAccount is used for one thing only on these pages: reading
Longhorn's Volume and Backup objects in `longhorn-system`, which customers
cannot read, and only next to a claim the person's token listed: get and
list on those two kinds, nothing else (the Role
`mainbus-ui-longhorn-backups`, "The nightly column"). Where that read is
refused (403, the Role is missing) or Longhorn's kinds are missing, the
page says what it cannot show. A test proves the split on every page:
each call the fake API server sees for a customer namespace or the cluster
scope carries the person's token, and the ServiceAccount's token appears
only on `longhorn-system`.

### The token cookie

- **Kept from the sign-in.** The callback keeps the ID token exactly as
  authentik's token endpoint returned it, with its `exp`
  (`oidc::exchange_tokens`). It lives an hour (the provider's
  `access_token_validity: hours=1`, authentik's default written out; in
  authentik 2026.11.0 the ID token's `exp` is the access token's) and there
  is no refresh token (the provider's grant types are `authorization_code`
  only). The cookie keeps it no longer than the session's 12 hours.
- **Sealed.** AES-256-GCM (ring, ADR-0033's crates) under a key derived
  from `session-secret` with HKDF-SHA256 and a salt and info of its own, so
  never the sessions' HMAC key; a fresh random 96-bit nonce per value; the
  session's subject and sign-in time (`<sub>:<auth_time>`) as additional
  data, so it opens only beside the session it was made with. The browser
  holds an opaque value that works only through the UI's own pages.
- **The cookie.** `mainbus_ui_kube`, `Path=/backups`, `HttpOnly`, `Secure`,
  `SameSite=Lax`, `Max-Age` the token's remaining life and never more than
  the session's 12 hours. Set at sign-in only for the two groups above,
  never for a member of `mainbus-admins` or `mainbus-viewers`; not set
  when the sealed value would pass 3800 bytes (the pages then say
  the sign-in token is too large for a cookie: use Headlamp or kubectl).
  Sign-out clears it with the session.
- **When it runs out.** A page without a valid token sends the person
  through authentik and back to the same page (`/login?next=/backups` or
  `/backups/<ns>`, the two return paths; silent while authentik's
  session lasts). A form page opens only with at least 10 more minutes of
  token (`FORM_MARGIN`), so a form is never filled in for a token about to
  expire; sending a form needs only a valid one. Within 60 seconds of a
  sign-in that left no usable token the page says why (503) instead of
  looping. A POST without a valid token goes to the sign-in and applies
  nothing.
- **Never shown.** Not logged, not in a URL, not in a page, not in an
  error; sent only to the API server over TLS verified against the
  cluster CA. The tests scan every page, Location, cookie and log line for
  the fake tokens, and `Debug` of the token prints its length only.

### What each page reads

- **`/backups`:** the SelfSubjectReview above; the namespaces labelled
  `mainbus.hardstaq.com/layer=customer` (the customer groups may list them,
  `mainbus-namespace-list` in `platform/cluster-access`), kept only if the name is a customer
  name; the five reviews of each. Then the list, or "You may not manage
  backups in any namespace."
- **`/backups/<ns>`**, all with the person's token: claims; VolumeSnapshots;
  CloudNativePG Clusters, Backups and ScheduledBackups; barman-cloud
  ObjectStores; the ResourceQuota `customer-quota`; whether the Secret
  `db-backup` exists, asked as metadata only
  (`Accept: application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1`),
  so its data never reaches the UI. It shows:
  - **Claims:** size, class, state, whether the volume is in the nightly
    group, its last nightly backup (below);
  - **Volume snapshots:** the claim, ready or not, size, when taken, an
    error verbatim;
  - **Databases:** instances ready, phase, WAL archiving (the condition
    `ContinuousArchiving`, its reason and message), the last base backup,
    the ScheduledBackups, and the recovery window: from the ObjectStore's
    `status.serverRecoveryWindow` first recoverability point to about 7
    minutes before now while archiving works ("moving on while archiving
    works"), to about 7 minutes before it stopped otherwise. The 7 minutes
    (`ARCHIVE_LAG`, 420 s) are PostgreSQL's `archive_timeout`, 300 s, after
    which it archives the current WAL segment at the latest, plus 120 s for
    the upload: nothing reports the last archived segment's time, and a
    target in WAL not archived yet ends recovery short of it, so the new
    database would never start;
  - **Archives without a running database:** every (ObjectStore, server)
    of the windows that no Cluster archives as any more, a deleted
    database's included: what a point in time restore can start from;
  - **Quota:** used and allowed of `requests.storage`, `requests.cpu`,
    `requests.memory`, `limits.memory` and
    `count/volumesnapshots.snapshot.storage.k8s.io`;
  - links: "Snapshot now" per bound claim, "Restore into a new claim" per
    ready snapshot (a virtual machine's disk's says "restore it with
    KubeVirt" instead), "Restore to a point in time" per archive with a
    window,
    "Create a database", each only when its review allows it; and the
    Customer backups dashboard (Grafana, uid `mainbus-customer-backups`,
    `?var-namespace=<ns>`, ADR-0045) in a new tab.

  The overview's own part holds no form, input or button, and while it
  reloads the header leaves the sign-out button out too, so it may reload
  itself: every 15 seconds while something is pending (a
  snapshot neither ready nor failed, a claim `Pending`, a Cluster not
  "Cluster in healthy state", a base backup running), not otherwise.
  `?applied=<Kind>/<name>,...` (after an apply) shows "Applied: ..." only
  for the kinds the forms create and valid names; anything else shows
  nothing. A section the person may not read says so ("Your account may
  not read ..."); a 401 anywhere shows the page below; an API server that
  does not answer gives 502, nothing changed.

### The four writes

Each makes something new and never changes or deletes anything. The local
checks say early and in plain words what the cluster would refuse; the
cluster's dry run is the authority. Every name must be new: no object of
that kind in the namespace has it.

1. **Snapshot a volume now** (`/backups/<ns>/snapshot?claim=`): a bound
   claim (default the linked one, else the first), the name (default
   `<claim>-<YYYYMMDD>-<HHMM>` in UTC, the claim cut so it fits 63).
   Checks: a DNS label of at most 63, unused; the snapshot count under the
   quota key's hard value ("This namespace has 10 of 10 snapshots; delete
   one first with kubectl or Headlamp."). Object: a VolumeSnapshot of
   class `longhorn-offsite` (an off-site Longhorn backup; the first of a
   volume uploads all its data; it lives until deleted).
2. **Restore a snapshot into a new claim** (`restore-claim?snapshot=`): a
   ready snapshot, the name (default `<claim>-restored`, then `-2`, `-3`
   while taken), the class `longhorn` (nightly backups) or
   `longhorn-nobackup` (default the source claim's when it is one of them,
   else `longhorn`), the size in GiB (default the snapshot's restore size
   rounded up, never below it); the source claim's access modes, else
   `ReadWriteOnce`. Checks: the name, the size, `requests.storage` left,
   and not a virtual machine's disk: a snapshot of a claim with
   `volumeMode: Block` or of class `longhorn-migratable` is not offered and
   is refused, since a claim restored here is a file system on `longhorn`
   and would stay Pending (the provisioner never converts a volume mode);
   KubeVirt restores those (a snapshot whose claim is gone cannot tell).
   Object: a PersistentVolumeClaim with the snapshot as `dataSource`.
3. **Create a database** (`database`): the name
   (`^[a-z]([-a-z0-9]{0,38}[a-z0-9])?$`, so `<name>-daily` and the pods' names
   fit), instances 1, 2 or 3 (default 2; one sets `enablePDB: false` and
   restarts during maintenance), storage per instance in GiB (default 4), and
   the archive's retention in days, 1 to 30 (default 7), asked only when the
   namespace has no ObjectStore `db-backup` yet, otherwise its value is shown
   ("it applies to every database of this namespace"). Fixed: class
   `longhorn-nobackup` (the archive is the backup), per instance 100m CPU and
   512Mi requested and a 512Mi memory limit, and the Barman sidecar's 10m and
   64Mi requested, 256Mi limit. Checks: the name is no Cluster's and no
   archive's of `db-backup` (a new database archiving into an old archive
   would stop archiving), the quota left for instances times (size, 110m CPU,
   576Mi memory, 768Mi limit). Objects, in order: the ObjectStore `db-backup`
   (only if missing: `s3://<ns>/` through the customer backup gateway,
   `http://customer-backup-gateway.mainbus-backup.svc:8080`, the key from the
   Secret `db-backup`), the Cluster archiving through the plugin
   `barman-cloud.cloudnative-pg.io`, and its ScheduledBackup `<name>-daily`
   (`0 30 0 * * *`, immediate, `backupOwnerReference: self`, method plugin).
   **The key:** the Secret `db-backup` is the customer backup gateway's key,
   one per installation, which reaches the archives of every customer
   namespace; the operator hands it over (ADR-0045). The UI only asks whether
   it exists (its metadata, never its data) and never makes it. Without it the
   form explains whom to ask and offers the preview only, never Apply.
4. **Restore a database to a point in time, into a new database**
   (`restore-database?source=<store>/<server>`): an archive with a window
   (default the linked one), the name (default `<server>-pitr`, then `-pitr-2`
   while a Cluster or an archive has it), the time (`datetime-local` with
   seconds, **read as UTC** and labelled so; default the window's end, about 7
   minutes ago while archiving works), instances (default 1, so `enablePDB:
   false`), size (default the source Cluster's, else 4 GiB), and "Back it up
   daily" (default off; ticked, it adds the ScheduledBackup `<name>-daily`;
   the page says that without it `MainBusCustomerDatabaseBackupTooOld` fires
   after 26 hours). Checks: the name as above (also no running database's
   server name in the store), the time not in the future and inside the window
   (a time in the last 7 minutes says the archive does not reach it yet; the
   help adds that a time is reached only once a later commit is archived, so
   on a quiet database a time before its last write), the quota. Object: a
   Cluster on the source database's PostgreSQL (its `imageCatalogRef`, else
   its `imageName`, else the image it runs, `status.image`; a data directory
   opens only with its own major version) recovering from the archive
   (`bootstrap.recovery.source` the server, `recoveryTarget.targetTime` in RFC
   3339 with `Z`, an `externalClusters` entry through the plugin with the
   store and the server) and archiving into its own server name, as ADR-0045's
   policy requires of every customer Cluster. The running database is never
   touched. A deleted database's archive has no Cluster to tell its
   PostgreSQL: the new database runs CloudNativePG's default major version,
   and the form says that an archive of another major version needs the
   preview's YAML with that version's `imageName`, applied with kubectl. The
   default is the one these pages gave a new database at the time: 18 up to
   MainBus v0.2.0, 19 from v0.2.1 (CloudNativePG 1.30.3).

The objects are ADR-0045's canonical examples E2 to E7 built from the form;
a Rust test compares the builders with them for the canonical inputs, and
another (`constants_match_the_policies`) compares the names with
ADR-0045's policy files.

### Preview, the dry run and the YAML

A form posts `step=preview`. On a local error the form comes back (422)
with the values and each message tied to its field. Otherwise every object
is sent once with `dryRun=All` and the person's token, and the preview
shows the cluster's verdict for each object and the YAML that Apply sends:
`<pre class="yaml">`, one `---` document per object, keys in alphabetical
order, "If Flux manages this namespace, keep it in your repository." The
values travel in hidden fields; "Change" brings the form back. "Apply" is
offered only when every dry run passed (and, for a database, the key
exists). Applying checks the form again against the namespace as it is
then (a name taken since the preview is refused before anything is sent),
then creates the objects in order: `POST` only, `fieldManager=mainbus-ui`,
`fieldValidation=Strict`. On success it answers 303 to
`/backups/<ns>?applied=...`, so a reload never sends the form again. The
form pages never reload themselves. A form from another site (`Origin`,
`Sec-Fetch-Site`) is refused (403), on top of the `SameSite=Lax` cookies.

### Refusals, verbatim

The first refusal stops an apply. The page (422, "Not applied" or "Partly
applied") lists each object as created, refused or not sent, and shows the
refusal as the API server worded it: the HTTP status, then the Status
`message` unchanged (HTML-escaped) in `<p class="message" role="alert">`,
for example a ValidatingAdmissionPolicy's own message naming ADR-0045, an
RBAC "forbidden", a quota "exceeded quota", or 409 for a name taken in
between. What was created before the refusal stays, and the page says to
delete it with kubectl or Headlamp if unwanted. A 401 shows "The
Kubernetes API did not accept your sign-in. Sign in again; if it persists,
this installation's API server does not trust the MainBus UI yet: contact
support." Logs: `backups: applied` (user, namespace, the objects'
kind/name) and `backups: refused` (user, namespace, status, the message,
what was created), a warning on a 401; never the token, never a field's
value beyond the objects' names.

**Create only, proved.** The library's client knows `GET` and `POST`
only, and a Rust test (`no_write_but_create`) fails if any non-test file of
`rust/src/backups` even names `PUT`, `PATCH` or `DELETE`.

### The nightly column

The last nightly backup of a claim is in Longhorn's own objects, which
customers cannot read. The UI's ServiceAccount reads them through a read-only
Role: Role and RoleBinding `mainbus-ui-longhorn-backups` in `longhorn-system`
(`rbac.yaml`), `get` and `list` on `volumes.longhorn.io` and
`backups.longhorn.io`, nothing else: no watch, no write, no Longhorn setting
or backup target, no Secret. `mainbus test` holds it to exactly that ("Pod
security"). The Role is applied with the UI's own Kustomization;
`longhorn-system` exists by then, since `mainbus-ui` waits for authentik,
which waits for the platform database, which waits for Longhorn.

Where the read is refused (an installation whose Role is missing)
or answers nothing, each claim's "Nightly backups" is told by its class
(`longhorn` yes; `longhorn-nobackup`, `longhorn-migratable` no;
[platform/longhorn](../longhorn/README.md)), marked "by its class", and
"Last nightly backup" says "Not shown here", with a note pointing to the
Customer backups dashboard, which shows it.

With the Role, one list of volumes, a volume used only if its name is the
claim's `spec.volumeName` **and** its `status.kubernetesStatus` names this
namespace and this claim (a test, `another_namespace_volume_never_joined`, has
a claim naming another namespace's volume of a claim of the same name, which
only the namespace check keeps out, and one naming a volume of this
namespace's other claim, which only the claim's name keeps out; dropping
either half fails it); then the volume's backups (`backup-volume=<volume>`):
the group from the volume's label `recurring-job-group.longhorn.io/backup`,
the last nightly backup (the latest `Completed` one labelled
`mainbus.hardstaq.com/backup: daily` or `weekly`, or carrying `RecurringJob`)
with its age and size, and the latest backup of any kind
(`status.lastBackupAt`). It relies on Longhorn copying the RecurringJobs'
labels into `Backup.status.labels`: compare the column with the Customer
backups dashboard after the first nightly backup.

### Not here

Deleting snapshots, claims or databases, changing a database (instances,
size, image), restoring over an existing object, restoring a nightly
Longhorn backup (the operator's procedure on request, ADR-0045),
per-database retention, the customer's own ObjectStores as a target of the
forms (their archives are listed and may be restored from), new metrics or
dashboards (ADR-0045's). `mainbus test` checks that `mainbus-ui` is the only
client that refuses groups, exactly the operator's, and that the
rendered authentication configuration refuses them.

## Command line

The page `/kubectl` gives **no login command and no token** (ADR-0017). A
kubeconfig comes from the CLI only, and the page says so, short, for everyone
signed in, the operator included (the link "Command line" in the header and a
panel on the home page):

- `mainbus kubeconfig --domain <domain>`, the installation's domain filled
  in, taken from the UI's own URL `https://ui.<domain>`
  (`MAINBUS_UI_EXTERNAL_URL`, https://docs.hardstaq.com/mainbus/naming.html; a URL of another form shows
  `<domain>`, never a guess), and `--ca <file>` for a computer that does
  not trust mainbus-ca;
- that the Kubernetes API is reached through the VPN, that the token lasts
  24 hours and is not renewed (`TOKEN_LIFETIME_HOURS`, which `mainbus test`
  holds to the provider `kubernetes`'s `access_token_validity`), and that
  the file is personal;
- that the operator builds the `mainbus` binary (`cli/`) and hands over the
  file;
- that operators run `mainbus kubeconfig -e <env>` from their checkout.

Nothing on the page is secret or personal.

**`GET /kubectl/cluster`, without a sign-in**, for `mainbus kubeconfig
--domain <domain>` (https://docs.hardstaq.com/mainbus/cluster-access.html#a-kubeconfig-from-any-browser-mainbus-kubeconfig),
which a person without the environment repository (a customer)
runs with the `mainbus` binary alone: JSON with `installation`, `server`
(`MAINBUS_UI_KUBECTL_SERVER`), `certificate_authority` (the service
account's `ca.crt`, PEM), `issuer` (authentik's for the application
`kubernetes-device`, mainbus kubeconfig's own client with the device code
grant alone: the origin of `MAINBUS_UI_ISSUER` and
`/application/o/kubernetes-device/`, authentik's per-provider issuer, so no
new variable) and `client_id` (`kubernetes-device`). Nothing in it is secret or
personal: the API server's address and CA anyone who reaches it sees in its
handshake. `Cache-Control: public, max-age=300`: the same for everyone, and
the values change only when the API server moves or the cluster's CA is
replaced, so five minutes bounds how long a cached answer outlives that. It
sets no cookie and reads none. 404 where the page is off
(`MAINBUS_UI_KUBECTL_SERVER` empty). The CLI reads it trusting the system's
CAs or only `--ca <file>`, and refuses an issuer that is not
`https://auth.<domain>/...`, so the document cannot send the sign-in
elsewhere; and it writes no operator's token from it (the API server and
CA are the document's), only a customer's. Like the page it is behind the UI's Ingress, so through the VPN
unless `exposure.mainbus_ui` makes it public. Tested in `src/ui/kubectl.rs`
(the exact document, no sign-in, the same bytes signed in, no token, no
cookie, 404 without the settings).

- **Where the values come from**, per installation:
  `MAINBUS_UI_KUBECTL_SERVER` is the Flux variable `api_server_url`,
  `https://<mainbus_api_endpoint>:6443`, the address the administrator's
  kubeconfig uses (the VIP on libvirt, the load balancer's address on
  hcloud and aws); the cluster's CA is the service account's `ca.crt` (the
  same certificate as the administrator's kubeconfig carries).
  `mainbus test` checks the variable against the kubeconfig role's server
  and that no other `MAINBUS_UI_KUBECTL_` variable is set. The UI refuses
  to start on a server that is not `https://<host>:<port>`, the host a DNS
  name or an IPv4 address. **IPv6 literals are not supported**; give the
  API server a DNS name instead. An empty `MAINBUS_UI_KUBECTL_SERVER` leaves
  the page, the document and their links out. The Deployment reads it as
  `${api_server_url:=}`: an installation whose ConfigMap
  `mainbus-environment` lacks the key (Flux substitutes strictly;
  `mainbus test` allows the default only for the variables of
  `NEW_FLUX_DEFAULTS` in tests/render/validate.py) still reconciles, and the
  UI starts with the page left out until `mainbus up` (or `mainbus start`,
  which adds missing keys) has written `api_server_url`.
- **The CA is read at start.** The service account's `ca.crt` is read once,
  when the UI starts; after a rotation of the cluster's CA, restart the
  UI's Deployment.
- **Reaching the API server** is the person's network's business, as for
  the administrator's kubeconfig: on libvirt the environment's network, on Hetzner
  Cloud the load balancer (ADR-0038), on AWS only from
  `firewall.operator_sources` (ADR-0046). The page says the VPN, MainBus's
  one answer for customers.

## Pod security

Distroless static as uid 65532, read-only root file system, all
capabilities dropped, no privilege escalation, RuntimeDefault seccomp. The
only grant is its service account's token, for two read-only grants
(`rbac.yaml`), and nothing else:

| Role and RoleBinding | Namespace | Rule | For |
|---|---|---|---|
| `mainbus-ui-customer-objects` | `flux-system` | `get` on `kustomizations.kustomize.toolkit.fluxcd.io`, name `customer-objects` only | the namespaces page's status of the customer repository ("Namespaces") |
| `mainbus-ui-longhorn-backups` | `longhorn-system` | `get` and `list` on `volumes.longhorn.io` and `backups.longhorn.io` | the backups pages' last nightly backup of a claim ("The nightly column") |

`mainbus test` checks it: `tests/render/validate.py` requires exactly these
two Roles and RoleBindings, these rules, the one subject
`mainbus-ui/mainbus-ui`, no ClusterRole or ClusterRoleBinding, and no
binding anywhere else in `platform/` of the account, of its user name
`system:serviceaccount:mainbus-ui:mainbus-ui`, or of a group it is in
(`system:serviceaccounts`, `system:serviceaccounts:mainbus-ui`,
`system:authenticated`), and it proves the rule fails on each of those and
on a wider Role (watch, delete, another Longhorn kind, `*`,
Secrets, another namespace, a ClusterRole, another subject).

The backups pages add no write right: they run in the same process,
under the same restrictions, and write nothing to disk (the token stays in
the sealed cookie and in memory for one request). Everything they create
is created with the signed-in person's rights, carried by the person's
token, never the pod's; the ServiceAccount's only addition is the
read-only Role in `longhorn-system` above.

## Network

- **In:** the app (8080) only from Traefik. The ops port (9090: `/healthz`,
  `/readyz`, `/metrics`) from any source, because Alloy scrapes from
  the nodes' host network, whose addresses are per environment; it serves
  only counters and "ok". The Service and the Ingress carry only the app
  port.
- **Out:** CoreDNS, and Traefik's pods: authentik is `auth.<domain>`, which CoreDNS
  answers with traefik-vpn; Traefik admits this pod on its vpn entrypoint
  (`platform/traefik/networkpolicy.yaml`). Forgejo's pods on port 3000 (the
  customer repository). TCP 6443 to any address: the API server runs on
  the nodes' host network, whose addresses are per environment, so the
  rule names the port only; the API server checks the token.

The backups pages add no rule: they call the same API server on the
same port 6443, with the person's token (or the ServiceAccount's, for
Longhorn's objects), and the Customer backups dashboard is a link the
person's browser opens, never a call from this pod. authentik is reached
as before, for the sign-in only.

## Secrets

Generated by `mainbus secrets-init` (https://docs.hardstaq.com/mainbus/secrets.html), declared in
`environments/<env>/inventory/group_vars/hypervisor/generated_secrets.yml`:

| Secret (namespace) | Keys | Used for |
|---|---|---|
| `authentik-client-mainbus-ui` (`mainbus-authentik`) | `client-secret` | the provider in authentik's blueprint (worker variable `MAINBUS_UI_CLIENT_SECRET`) |
| `mainbus-ui-config` (`mainbus-ui`) | `client-secret` (the same value), `session-secret` | the pod's `MAINBUS_UI_CLIENT_SECRET` and `MAINBUS_UI_SESSION_SECRET` |
| `forgejo-ui` (`mainbus-forgejo`) | `username` (`mainbus-ui`), `password` | the Job sets the Forgejo account's password from it |
| `mainbus-ui-forgejo` (`mainbus-ui`) | `username`, `password` (the same values) | the pod's `MAINBUS_UI_FORGEJO_USERNAME` and `MAINBUS_UI_FORGEJO_PASSWORD` |

A new `session-secret` signs everyone out and voids the backups pages'
token cookies (their key is derived from it); nothing else depends on it.

## Metrics

`/metrics` on the ops port, Prometheus text format, written by hand (the
official client library would bring more dependencies than the program):
`mainbus_ui_build_info`, `mainbus_ui_http_requests_total{code="2xx"...}`,
`mainbus_ui_logins_total{result="success"|"failure"}`. Scraped through the
PodMonitor in `monitoring/`, which its own Flux Kustomization
`mainbus-ui-monitoring` applies after the monitoring stack, so the UI never
waits for it.

## Footprint

The program takes about 2 MiB resident after 200 requests, three threads and
no CPU at idle. The image is 3.4 MB compressed, 14.9 MB unpacked (both
binaries). Requests 10m CPU and 24 MiB, memory limit 64 MiB: the code
defaults, overridable as `sizing.mainbus-ui.mainbus-ui`
([platform/sizing.md](../sizing.md)). No storage. A backups page holds one
namespace's objects for one request, and the overview makes about twenty calls
to the API server per load (every 15 seconds while something is pending).

## Image

One image for both programs (`mainbus-ui`, `vpn-leavers`): one build, one
digest to pin and to follow for CVEs. The Dockerfile at the root:

- build stage `rust:<the release's Rust>-alpine`, pinned by digest; it
  refuses to build if its rustc is not the release file's
  (`toolchain.workstation.rust`);
- `cargo build --release --locked`: the crates and checksums of
  `rust/Cargo.lock`, downloaded from crates.io in the build; musl, so the
  binaries are static (the build refuses one that asks for a dynamic
  loader), stripped and linked with LTO (`rust/Cargo.toml`), the version
  from `ARG VERSION`; the same paths in every build, nothing of the build
  machine in the binary;
- runtime `gcr.io/distroless/static-debian13:nonroot`, pinned by digest:
  CA certificates, tzdata and `/etc/passwd`, no shell; `USER 65532:65532`.

```sh
mainbus image                 # into the local docker as mainbus:dev, pushes nothing
mainbus image --image mainbus:test
mainbus image-oci --output /tmp/mainbus.tar   # the same image as an OCI layout tar
mainbus image-check           # build, and compare with the release file's mainbus.digest (CI runs it)
```

Reproducible from pinned inputs: `SOURCE_DATE_EPOCH=0` and
`rewrite-timestamp=true`, no provenance attestations, the version from the
Dockerfile (`ARG VERSION`, the release file's `mainbus.version`; `mainbus
test` checks they agree), never the commit, and one BuildKit. The digest
depends on the sources, the base images (by digest) and the BuildKit that
builds them, and on nothing else of the machine, whatever the commit, so
it is pinned in the same commit as the change.

BuildKit matters because it compresses the layers itself: the files are the
same (the image config, with the layers' uncompressed digests, does not
change), but another BuildKit writes other gzip bytes for the binaries' layer,
so another manifest digest. docker's built-in BuildKit (the `default` builder)
moves with every docker upgrade: the same commit gives one digest with docker
29.7.2 and another with 29.9.2. So `mainbus image` and `mainbus image-oci`
never use it. They build in the buildx builder `mainbus` (`IMAGE_BUILDER`),
driver `docker-container`, running the release file's
`toolchain.buildkit.image` (moby/buildkit by digest; the CLI's
`BUILDKIT_IMAGE`, `mainbus test` checks they agree).
`scripts/image-builder.sh` creates it on the first build, leaves it alone
while it runs the pin, and removes and creates it again (its cache with it)
when the pin changes. It is never made the default builder, so plain `docker
build` on the workstation is untouched. `mainbus image` loads into docker with
`type=docker,oci-mediatypes=true`: the same digest as `mainbus image-oci`
(docker's containerd image store shows it as the image ID).

Footprint: the BuildKit image is about 110 MB to download (linux/amd64), 360
MB unpacked; the container peaks at about 440 MiB during a build without
cache, 115 MiB with it; its cache volume (`buildx_buildkit_mainbus0_state`)
holds some 600 MB after a few builds, bounded by BuildKit's default garbage
collection; `docker buildx rm mainbus` drops this builder and its cache only,
and the next build creates it again. Each build stops it afterwards (`docker
buildx stop mainbus`), so it costs no memory between builds. Two builds at the
same time on one workstation share the builder, and the first to finish stops
it under the other: run one at a time (`mainbus up` already does).

### Where it lives: the installation's own registry (ADR-0029)

Self-contained per installation. The image is
`git.<domain>/mainbus-operator/mainbus:<version>@sha256:<digest>` in the
installation's Forgejo registry, owned by the operator's private
organisation `mainbus-operator`. The release file pins `mainbus.repository`,
`mainbus.version` and `mainbus.digest`; the Ansible inventory turns them into
the Flux variable `mainbus_image` (`ansible/inventory/group_vars/all.yml`,
`mainbus_own_image`), which the Deployment and the CronJob use. `mainbus test`
checks the variable and both workloads.

| | |
|---|---|
| Account | `mainbus-images`: Forgejo machine account (restricted, private, never an administrator, never an authentik user), the only member of the team `images` of `mainbus-operator`, whose one unit is packages, write. Created and converged by the Job `forgejo-customer-objects` ([platform/forgejo/README.md](../forgejo/README.md), "Customer objects") |
| Its password | generated: `clusters/<env>/secrets/customer-objects/forgejo-images.sops.yaml` (Secret `forgejo-images` in `mainbus-forgejo`) |
| Push | `mainbus up`, last step (`ansible/playbooks/47-mainbus-image.yml`, role `mainbus_image`), from the workstation through `kubectl port-forward svc/forgejo-http` (git.<domain> is VPN-only), basic authentication on every request |
| Pull | the nodes' containerd, as `mainbus-images`: `/etc/rancher/rke2/registries.yaml` (rke2_server), trusting mainbus-ca from `/etc/rancher/rke2/mainbus-ca.crt` (cluster_access); no imagePullSecrets |
| Order | `forgejo-customer-objects` Ready, then the push; the two Kustomizations depend on it and wait for the image |

**The push** (role `mainbus_image`): it asks the registry for the pinned
digest (HEAD of the manifest); when it is there, nothing is built. Otherwise
`mainbus image-oci` builds the OCI layout, the role refuses a build whose
digest is not the release file's (the sources changed since the pin: run
`mainbus image`, put the digest in the release file, commit, push, `mainbus up`),
uploads each missing blob in one POST and puts the manifest by tag. The
password reaches the script on stdin and curl through a file descriptor,
never an argument or the disk. Basic authentication is sent on every
request because Forgejo's container routes accept it (Forgejo 15.0.10,
`routers/api/packages/api.go`, `verifyContainerAuth`); a client that
follows the 401 challenge, as docker or skopeo would, asks
`https://git.<domain>/v2/token` (ROOT_URL), which the workstation reaches
only through the VPN. `mainbus test` runs the push against a stub registry
(`tests/mainbus_image`).

**The pull:** RKE2 renders `registries.yaml` into containerd's
configuration at its start: the account as the registry's credential, and
`hosts.toml` naming the CA file. The node resolves git.<domain> to
traefik-vpn through `/etc/hosts`, as the API server does for authentik
(https://docs.hardstaq.com/mainbus/cluster-access.html). The CA file appears only after Flux (step 7 of
`mainbus up`); containerd reads it at each pull from that host, so no restart
is needed for it. rke2_server writes `registries.yaml` before RKE2's first
start; on a running server its one restart per run also covers a changed
file or a containerd without the registry's `hosts.toml`.

**After a change in `rust/` or the Dockerfile:** `mainbus image`, put the digest it prints in
`releases/<version>.yaml` (`mainbus.digest`), commit. The next `mainbus up`
pushes the new image in its last step and only then sets `mainbus_image`
in `mainbus-environment`; Flux then rolls the Deployment and the CronJob
(the ConfigMap's `reconcile.fluxcd.io/watch` label, no explicit
reconcile).

**Why in that order:** Flux rolls both workloads as soon as the variable
changes, and the image reaches the registry only at the end of `mainbus up`,
once Forgejo is Ready. So the `flux` role (step 5, `40-flux.yml`) keeps the
`mainbus_image` the ConfigMap already has (`roles/flux/tasks/image.yml`)
and writes the release file's image only into a ConfigMap without one (a
fresh install), since Flux 2.9 substitutes strictly. The `mainbus_image`
role, once the registry has the digest (pushed now or already there),
patches the value (field manager `mainbus-image`) when it differs. Until
then the running pod keeps serving the previous image; if the push fails
or Forgejo is not Ready in time, nothing changes and the next `mainbus up`
does it. A Git change to the workloads that needs the new binary still
reaches Flux at once, so it can run on the previous image for those few
minutes. On a fresh install the two components wait for their image.
`mainbus maintain` and `mainbus rebuild` do not write the ConfigMap.

## First deployment

1. `mainbus secrets-init` generates the component's files
   (`authentik-client-mainbus-ui`, `mainbus-ui-config`, the leavers job's two,
   `customer-objects/forgejo-ui.sops.yaml`,
   `mainbus-ui/mainbus-ui-forgejo.sops.yaml` and the registry account's
   `forgejo-images`); commit and push them in the environment repository
   before `mainbus up`: `authentik-secrets`, `customer-objects-secrets` and
   `mainbus-ui-secrets` health-check them, so authentik, the Job and the UI
   wait until they exist. `mainbus up` stops in its preflight until they exist
   and are pushed.
2. `mainbus up` (or playbook `40-flux.yml`) refreshes the ConfigMap
   `mainbus-environment` with `mainbus_ui_host` and
   `mainbus_ui_entrypoints` and `mainbus_image`, which Flux 2.9
   substitutes strictly; the
   CoreDNS block and the nodes' and workstation's DNS get `ui.<domain>`.
3. authentik gets the application `mainbus-ui` at once (its blueprint is not
   suspended); it shows in authentik's application list as "MainBus" before the
   UI runs.
4. The same `mainbus up` pushes the image once `forgejo-customer-objects` is
   Ready ("Image"); the Deployment pulls it from there. Commit the
   generated `forgejo-images.sops.yaml` with the rest.

## Operating

```sh
kubectl -n mainbus-ui get deploy,pod,svc,ingress,networkpolicy
kubectl -n mainbus-ui logs deploy/mainbus-ui      # JSON lines; sign-ins by username, never a secret
kubectl -n mainbus-ui port-forward deploy/mainbus-ui 9090 && curl -s localhost:9090/metrics
```

## Check the namespaces page

As the operator, open `https://ui.<domain>/namespaces`, create `c-probe`,
then:

```sh
kubectl -n mainbus-forgejo logs job/forgejo-customer-objects | grep mainbus-ui   # created, writes
kubectl auth can-i get kustomization/customer-objects -n flux-system --as system:serviceaccount:mainbus-ui:mainbus-ui  # yes
kubectl auth can-i list kustomizations -n flux-system --as system:serviceaccount:mainbus-ui:mainbus-ui                # no
flux get kustomization customer-objects
kubectl get ns c-probe --show-labels
```

In Forgejo, the commit in `mainbus-operator/customer-objects` is authored by
the operator and committed by `mainbus-ui`. `c-probe` stays until the
operator deletes it by hand (its directory first, then the namespace).

## Check the backups pages

As the operator, on a non-production installation:

1. `mainbus up`: `45-cluster-access.yml` writes the MainBus UI's line into
   the API server's authentication configuration and waits until it is
   applied (its check on `last_config_info`); the same run pushes the new
   image. Then, as a member of `customer-admins` with a customer namespace,
   `https://ui.<domain>/backups` must say "Kubernetes knows you as
   `oidc:...`, in `oidc:customer-admins`", the same as `kubectl auth
   whoami` through kubelogin. "The Kubernetes API did not accept your
   sign-in" means the line is not applied. Someone in none of the three
   groups gets 404 there.
2. In a probe namespace (`c-probe`, with the Secret `db-backup` from the
   operator): snapshot a claim and watch it become ready (an off-site Longhorn
   backup; the overview reloads until then), restore it into a new claim;
   create a database with one instance, see `ContinuousArchiving` True and its
   first base backup; restore it to a point in time into a new database. A
   refusal: the 11th snapshot, or a retention of 40 days sent by a crafted
   request, must stop at the form's own check (422, nothing sent); the
   cluster's own words appear only where the form's checks and the cluster's
   rules disagree, so a refusal page from the cluster during this check means
   that they do. Its text names the rule.
3. The UI still has no right of its own in the namespace:

```sh
kubectl auth can-i --list -n c-probe --as system:serviceaccount:mainbus-ui:mainbus-ui      # no right on the namespace's objects
kubectl auth can-i create volumesnapshots -n c-probe --as system:serviceaccount:mainbus-ui:mainbus-ui   # no
kubectl auth can-i list volumes.longhorn.io -n longhorn-system --as system:serviceaccount:mainbus-ui:mainbus-ui  # yes: get and list on volumes and backups there only
kubectl auth can-i list settings.longhorn.io -n longhorn-system --as system:serviceaccount:mainbus-ui:mainbus-ui  # no
```

4. Where the API server's audit policy records requests, its log names
   `oidc:<sub>`, the person, for the UI's creates, never the
   ServiceAccount (RKE2's own default policy records nothing, so this needs
   an installation that audits). Either way `kubectl get volumesnapshot
   -n c-probe -o yaml --show-managed-fields` shows the field manager
   `mainbus-ui` on what the pages created.

## Check the command line page

After `mainbus up`:

1. `kubectl -n flux-system get cm mainbus-environment -o jsonpath='{.data.api_server_url}'`
   says the administrator's kubeconfig's server, and the UI's log line
   "mainbus-ui started" has `"kubectl":true`. In authentik's admin
   interface the provider `mainbus-ui` shows the access token validity
   `hours=1`.
2. Signed in to `https://ui.<domain>` as a member of `customer-developers`
   and as a member of `mainbus-admins`: "Command line" shows the same page,
   `mainbus kubeconfig --domain <domain>` with the installation's domain,
   no token.
3. `curl https://ui.<domain>/kubectl/cluster` answers the document, and
   `mainbus kubeconfig --domain <domain>` on a machine on the VPN writes a
   kubeconfig that `kubectl auth whoami` accepts.
4. The Backups pages work for a customer admin (their cookie lives
   the token's hour; after it, a silent sign-in through authentik).

## Dashboard

[mainbus-ui.json](../monitoring-metrics/dashboards/mainbus-ui.json), in Grafana's folder MainBus: requests by status class, sign-ins, version and pods ready ("Metrics" above; [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards").
