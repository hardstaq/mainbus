# headlamp: the cluster UI

Customers see their cluster in the browser: workloads, events, resources and
Flux state, signed in through authentik (ADR-0017). Part of the base installation
(Core), and one consumer of [cluster access through authentik](../cluster-access/README.md):
Headlamp holds no rights of its own and calls the Kubernetes API with the
signed-in user's ID token, so it can never do more than that user.

| | |
|---|---|
| Headlamp | 0.47.0, image `ghcr.io/headlamp-k8s/headlamp:v0.47.0`, pinned by digest |
| Chart | `headlamp` 0.47.0 from `https://kubernetes-sigs.github.io/headlamp/` (the official chart, Kubernetes SIG UI) |
| Plugins | Flux 0.7.0, image `ghcr.io/headlamp-k8s/headlamp-plugin-flux:v0.7.0`, pinned by digest; KubeVirt (community) 0.1.0, image `ghcr.io/stianfro/headlamp-plugin-kubevirt` at its build commit, pinned by digest ([below](#kubevirt-plugin)); `mainbus-branding`, MainBus's own, a ConfigMap ([below](#branding)) |
| Web | `https://console.<domain>`, Ingress class `traefik`, certificate from `mainbus-ca` |
| Sign-in | authentik, OIDC application `headlamp` ([blueprint](../authentik/blueprints/headlamp.yaml)), confidential client with PKCE |
| Storage | none: stateless, nothing to back up |
| Flux Kustomizations | `namespaces`, `headlamp-secrets`, `headlamp-certificate` (`certificate/`, after `mainbus-ca`), `authentik`, then `headlamp` (this directory) |

Versions come from [the release file](../../releases)
(`cluster_ui.headlamp`); `mainbus test` fails if the chart version or any
image drifts from it. Headlamp 0.47.0 is built on client-go v0.37.1
(Kubernetes 1.37).

## Sign-in

- **Client:** `headlamp`, confidential: the backend exchanges the code with
  the client secret, and PKCE as well (`config.oidc.usePKCE`). Redirect URI
  `https://console.<domain>/oidc-callback`, set explicitly
  (`config.oidc.callbackURL`), which Headlamp also uses as the origin
  to return to after signing out.
- **Sign-out** ends the authentik session too (RP-initiated logout, since 0.46):
  Headlamp sends the user to authentik's end-session endpoint with
  `post_logout_redirect_uri=https://console.<domain>/encoded-clusters/<context>/login`,
  which the blueprint registers as a logout URI. The in-cluster context is
  named after the environment (`${mainbus_environment}`, for example `local`),
  and `<context>` is its base64url without padding, the Flux variable
  `headlamp_context_b64` (`bG9jYWw` for `local`), since Flux cannot encode;
  `mainbus test` checks they match.
- **Scopes:** `profile,email,offline_access` (Headlamp adds `openid`).
  `profile` carries the `groups` claim the API server maps to `oidc:<group>`;
  `offline_access` gives Headlamp a refresh token, which it uses itself.
- **Token sent to the API:** the ID token (Headlamp's default), whose
  audience is `headlamp`: one of the audiences the API server accepts
  (`cluster_access_oidc_clients`).
- **Trust:** Headlamp calls authentik's discovery and token endpoints through
  Traefik. It trusts `mainbus-ca` through `-oidc-ca-file`, pointing at the
  `ca.crt` of its own Ingress certificate Secret `headlamp-tls`, the same
  pattern as Grafana (platform/authentik/README.md, "Trust"). The
  certificate is declared in `certificate/` and applied first, by
  `headlamp-certificate` (which waits for it to be Ready), so the Secret
  exists before the pod mounts it. Issued by ingress-shim from an Ingress
  annotation it would come after the pod, which would log
  `secret "headlamp-tls" not found` on every install.
- **Start-up:** Headlamp contacts authentik only when someone signs in
  (`oidc.NewProvider` in the `/oidc` handler, 0.47.0), so it starts and stays
  up while authentik is down. The `authentik` dependency only orders the first
  install.

## The health probe on hcloud

Without the rewrite below, every first sign-in to the console on hcloud ends in
a red banner, "Lost connection to the cluster. Cluster `<env>` is not healthy",
with Try Again and Check cluster settings, which goes away by itself after
some seconds. The console works throughout.

- **What Headlamp does** (v0.47.0, with the file and
  function): the layout mounts `AlertNotification`
  (`frontend/src/components/common/AlertNotification.tsx`), which polls
  `testClusterHealth` (`lib/k8s/api/v1/clusterApi.ts`) every 5 seconds once
  the URL names a cluster. That is `GET /clusters/<context>/healthz` to
  Headlamp's own backend, which forwards it to the API server and adds
  `Authorization: Bearer` only when the browser has a token cookie
  (`clusterRequestHandler`, `backend/cmd/headlamp.go`). Any non-2xx answer
  is the banner's text. The banner is hidden on the sign-in route
  (`ROUTES_WITHOUT_ALERT`) but the poll keeps running there, and each failure
  adds 5 seconds to the next interval (5, 10, 15 ...). The Sign In button
  opens authentik in a popup (`OauthPopup`), so the page and its stored
  failure survive the sign-in; when the page leaves the sign-in route the
  banner shows until the next poll, now with a token, clears it
  (`setError(false)`).
- **What the API server answers** without credentials: `/readyz` 200,
  `/healthz` 401, `/livez` 401, `/version` 401, on the API server's address and
  through the console's `/clusters/<env>/...` alike, since on hcloud anonymous
  requests are admitted on `/readyz` alone (ADR-0038,
  "The API's health check"). The first failed poll is 5 seconds after the page
  loads, and the banner stays from the end of the sign-in to the next poll,
  about 20 seconds. HTTP/2 has no status text, which is why the banner
  says "is not healthy:" and nothing after it.
- **The rewrite, [health-probe.yaml](health-probe.yaml):** a Traefik Middleware
  rewrites exactly `/clusters/<env>/healthz` to `/clusters/<env>/readyz`, on
  an Ingress of its own for that path (the same host, entrypoints and
  certificate as the chart's). `/readyz` answers anyone, signed in or not,
  and is the stronger check (it fails without etcd; `/healthz` is deprecated
  upstream). **Nothing is opened to anonymous callers and sign-in is
  untouched:** `cluster_access` still admits anonymous requests on `/readyz`
  alone, and `mainbus test` checks it. A Flux manifest only: a reconcile of the
  `headlamp` Kustomization applies it, with no `mainbus up` and no restart
  (Traefik picks the Ingress and the Middleware up itself).
  The same files apply on libvirt, where the API servers admit anonymous
  requests on `/healthz` too (ADR-0038); the rewrite changes nothing visible
  there.
- **If the Middleware goes missing,** Traefik drops that one router and the
  request falls through to the chart's Ingress: the console works and the
  banner is back, nothing else.
- **Checking it:**
  `curl -sk https://console.<domain>/clusters/<env>/healthz` returns `ok`
  (200) without credentials, and a first sign-in shows no banner.
- **Why not admit `/healthz`, `/livez` and `/version` to
  anonymous callers instead.** The API server's 6443 is reachable from the
  internet on hcloud (the Load Balancer's service), so it would show everyone
  the exact Kubernetes version (`/version`) and the names of the API server's
  internal checks (`/livez?verbose`, as `/readyz?verbose` does), and it needs a
  restart of every API server, since the API server refuses a reloaded
  `anonymous` stanza that differs from the one it started with. OIDC auto
  login (`config.oidc.autoLogin`) would also hide the banner, by replacing the
  popup with a redirect, but it changes the sign-out behaviour.

## Secrets

Generated per environment by `mainbus secrets-init`
(environments/&lt;env&gt;/inventory/group_vars/hypervisor/generated_secrets.yml):

| Secret (namespace) | Key | Used for |
|---|---|---|
| `authentik-client-headlamp` (`authentik`) | `client-secret` | the client secret, read by authentik's worker into the blueprint (`MAINBUS_HEADLAMP_CLIENT_SECRET`) |
| `headlamp-oidc` (`headlamp`) | `OIDC_CLIENT_SECRET` (the same value, from a template) | Headlamp's `-oidc-client-secret`, from the environment |

The chart has no "existing Secret for the client secret only". Its
`config.oidc.secret.create` writes the client secret into a Secret it
renders from values (so the value would be in Git in clear), and
`externalSecret` expects every OIDC setting in the Secret. So the
non-secret settings are plain values (`config.oidc.*` with
`secret.create: false`), and the secret is an `env` entry from
`headlamp-oidc`. The chart then adds `-oidc-client-secret=$(OIDC_CLIENT_SECRET)`
itself.

## No rights of its own

The chart creates a service account, up to 0.46 **bound to `cluster-admin`**
by default; from 0.47 a new installation has no binding and an upgrade keeps
the one it finds (`clusterRoleBinding.create: null`). Here the binding is
off explicitly (`clusterRoleBinding.create: false`) and the service account is bound to
nothing. Its token stays mounted, because Headlamp's in-cluster mode gets the
API address and CA from client-go's `InClusterConfig`, which needs the token
file. Headlamp never sends it: the in-cluster context has no credentials
unless `-unsafe-use-service-account-token` is set
(`backend/pkg/kubeconfig/kubeconfig.go`, 0.47.0), which stays off. `mainbus test`
checks both. Helm operations from the UI are off (`config.enableHelm: false`):
releases belong to Flux.

## Configuration choices

- **Flux plugin by init container,** the way Headlamp documents deploying
  plugins in a cluster (docs, "Plugins in Headlamp Deployments"): the
  published plugin image copies `/plugins/flux` into an `emptyDir`, mounted
  read-only into Headlamp at `/headlamp/plugins`. Not the chart's
  `pluginsManager`, which runs `npx @headlamp-k8s/pluginctl` (version
  `latest` by default) in a `node:lts-alpine` sidecar and downloads the
  plugins at every start: a moving tag, and a call out of the cluster
  (architecture.md, "the customer can leave").
- **Hardened:** runs as the image's user 100:101 (the plugin image's files
  are owned by the same IDs), no privilege escalation, every capability
  dropped, RuntimeDefault seccomp, read-only root file system (the chart then
  mounts an `emptyDir` at `/tmp`, where Headlamp keeps its configuration,
  cache and data directories). The plugins directory is the only other
  volume the init containers write.
- **Service proxy off:** Headlamp's own proxy to Services
  (`/clusters/<context>/serviceproxy`) follows the Helm setting from 0.47 on,
  so it is off here. None of the plugins above uses it.
- **Resources:** requests 50m CPU and 128 MiB, limit 256 MiB, no CPU limit
  (ADR-0017: about 50 to 150 MiB). The code defaults, overridable as
  `sizing.headlamp.headlamp`; the plugin init containers as
  `sizing.headlamp.plugin-flux`, `plugin-kubevirt` and `plugin-branding`
  ([platform/sizing.md](../sizing.md)).
- **Two replicas** (ADR-0032, https://docs.hardstaq.com/mainbus/replication.html), a
  PodDisruptionBudget
  with `minAvailable: 1` and required spreading one per node. The ID token is
  a cookie that any replica accepts until it expires, but two things are only
  in the memory of the pod that handled the sign-in: the refresh token, which
  renews the session (`backend/pkg/auth/auth.go`), and the pending OIDC login
  (state, PKCE verifier; `oauthRequestMap`, `backend/cmd/headlamp.go`). So
  Traefik's sticky cookie `headlamp_affinity` on the Service (annotations
  `traefik.ingress.kubernetes.io/service.sticky.cookie*`) keeps a browser
  on one pod. When that pod goes away, a pending login starts again, and a
  signed-in person signs in again when the ID token expires, within the hour.
- **Bundled plugins** that ship in the image (Prometheus metrics) stay at the
  chart's default (on); they work only where a user's RBAC lets them reach
  Prometheus.

## KubeVirt plugin

The cluster UI for KubeVirt's virtual machines ([platform/vms](../vms/README.md))
is a community plugin, not part of the Headlamp project. A Headlamp plugin
keeps ADR-0017's model, in which the UI acts with the signed-in user's rights;
kubevirt-manager acts through a broad service account of its own.

| | |
|---|---|
| Plugin | `stianfro-headlamp-kubevirt` 0.1.0 on Artifact Hub (package `headlamp_kubevirt`, verified publisher), Apache-2.0, from `github.com/stianfro/headlamp-plugins` (`kubevirt/`) |
| Built for | `@kinvolk/headlamp-plugin` 0.13, upstream KubeVirt 1.6.3 (its README); Artifact Hub's `version-compat` is `>=0.22`. MainBus runs it with Headlamp 0.47 and KubeVirt 1.10: if a view or an action fails, use `kubectl` or `virtctl` |
| Does | a **Virtualization** sidebar section: lists and details of VirtualMachines, VirtualMachineInstances, migrations and DataVolumes; start, stop, restart, migrate, pause, freeze, guest reboot; a serial console; guest OS information |
| Does not | create or edit forms (Headlamp's YAML editor does that), VNC, snapshots, clones, instance types, pools, volume hotplug |
| Image | `ghcr.io/stianfro/headlamp-plugin-kubevirt:37ea74111a39964d78896e2f80901523580fb7f4@sha256:b8b15fb6...` (linux/amd64 only): busybox 1.37.0 with `/plugins/kubevirt/{main.js,package.json}`, files root-owned and world-readable |

**How it is pinned.** The project publishes the release archive
`headlamp-plugin-kubevirt-0.1.0.tar.gz` (Artifact Hub's install target, with
its checksum `SHA256:2e73c2d8...`) and, for in-cluster Headlamp, an image
tagged only `latest` and with the commit it was built from. The image comes
from commit `37ea741`, the last code change before the `kubevirt-0.1.0` tag;
the tag's commit only adds metadata (licence, Artifact Hub files, `package.json`
fields). The archive matches its published checksum,
and the image's `main.js` is byte-identical to the archive's (sha256
`df9eba37...`); only `package.json` differs, by those metadata fields. So
the image is pinned by that commit tag and its index digest, and copied in by
an init container exactly like the Flux plugin. Downloading the archive at
start-up instead would be a call out of the cluster at
every start, the reason the chart's `pluginsManager` is not used either.

**No rights of its own.** Plugins run in the browser. This one calls the
API only through Headlamp's proxy (`ApiProxy.request` and `stream` to
`/apis/subresources.kubevirt.io/v1/...` in its `main.js`), which sends the
signed-in user's ID token; it has no service account, no backend and no
ClusterRole. What a user can do in it is their RBAC: admins everything,
viewers read only ([platform/vms](../vms/README.md), "Access").

**Replacing it:** a new plugin image beside `plugin-flux`, its
pin in the release file (`cluster_ui.headlamp.plugins`), the init container
here, and the check in `tests/render/validate.py`; then remove this one.

## Branding

The console carries MainBus's name and logo: the hardstaq mark with the word
MainBus (the brand kit's mark, only resized, shown 32 px high) in the top bar,
in the light and in the dark theme, and **MainBus** in the browser tab's title.
By configuration and one small plugin, as ADR-0017 says (a plugin, not a fork):
no image is built and no Headlamp file is replaced.

- **`-app-name=MainBus`** (`config.extraArgs`, Headlamp's own flag): the title
  of the page as first served, the name in the version output and in the
  User-Agent of Headlamp's requests to the API server (nothing here reads it).
  It is not enough for the tab: the 0.47.0 web build sets the title itself on
  every page, `<cluster> - <page> - Headlamp`, with the product name a constant
  of the bundle.
- **The plugin `mainbus-branding`** (`branding/main.js` and `package.json`,
  hand-written, no build): `registerAppLogo` (the documented plugin API)
  with the lockup for the light or the dark theme (by `themeName`) and the
  square icon for the collapsed sidebar (by `logoType`), the SVG files of
  `branding/assets` inlined as `data:` URIs; and a small observer that replaces
  the trailing `Headlamp` of the tab title by `MainBus`. It makes no request and
  sets no theme or colour. `package.json` must carry the
  `@kinvolk/headlamp-plugin` devDependency: without it Headlamp 0.46.0 did not
  replace the logo.
- **Delivery.** `branding/` is a Kustomize ConfigMap, `headlamp-branding` (a
  fixed name, Flux substitution off), and the third init container,
  `plugin-branding`, copies its two files into the plugins volume as
  `/headlamp/plugins/mainbus-branding/`. It runs the Flux plugin's image
  again (already pinned, only for its shell and `cp`). The ConfigMap is
  mounted as a whole directory, read only, not by `subPath` (a `subPath` mount
  leaves an empty file behind in the volume after a rollback); it is
  **optional**, and the command exits 0 when the files are absent, so a missing
  ConfigMap leaves the console unbranded and never stops it. The command is
  `cp -L`, because a mounted ConfigMap's files are symlinks (`..data`):
  Headlamp gets two real files. The pods carry the `checksum/branding`
  annotation, the sha256 of `main.js` followed by `package.json`, so that a change
  restarts them (the files are copied only when a pod starts); `mainbus test`
  checks the value and prints the one it expects.
- **The brand files** (`branding/assets`) are the kit's, copied byte for byte,
  never edited; their README names the kit paths. To change a logo: copy the new
  file, put its base64 into `main.js` (`mainbus test` decodes the three
  URIs and compares them with the files), update `checksum/branding`.

What stays Headlamp's: the favicon (Headlamp has no setting for it, and
replacing its files is a modification we do not make), the words "Sign In" and
"Use A Token" of the sign-in dialog (fixed strings of the bundle), and the
product name in the version dialog and the licence text. "Powered by" notices
and the licence are not touched; the name and logo are not used to suggest that
the Headlamp project endorses MainBus (ADR-0017).

With the ConfigMap in place, the three init containers leave `flux`, `kubevirt`
and `mainbus-branding` in the plugins volume; Headlamp lists the three plugins
(and its own `prometheus`), serves `<title>MainBus</title>`, shows the lockup
with carbon text in the light theme and with white text in the dark one, and
the tab reads `Choose a cluster - MainBus`. Without the ConfigMap the init
container exits 0 and Headlamp starts with its own logo. `mainbus test` checks
that the plugin's data URIs are the brand files. After changing them, look at
the console in both themes, with the sidebar open and collapsed.

The branding is the same on every installation; there is no per-customer logo
or colour.

## Replacing Headlamp with another UI

The API server's trust in authentik and the RBAC are the cluster-access layer and
stay as they are. A replacement is a new OIDC client of authentik:

1. Add the new UI under `platform/<ui>/`, with its Flux Kustomization in
   `clusters/<env>/` and, if it has a client secret, its generated Secrets.
2. Add its blueprint in `platform/authentik/blueprints/` (copy
   `headlamp.yaml`: same `sub_mode`, `issuer_mode` and scopes) and list it in
   `platform/authentik/kustomization.yaml`; its worker variable in
   `platform/authentik/helmrelease.yaml`.
3. In `ansible/roles/cluster_access/defaults/main.yml`, replace the line
   `{application: headlamp, client_id: headlamp}` with the new UI's, and run
   `mainbus up` (or `45-cluster-access.yml`). No restart: the API servers reload
   the file within a minute, once the new application answers.
4. Remove `platform/headlamp`, `clusters/<env>/headlamp*.yaml`,
   `platform/namespaces/mainbus-headlamp.yaml`, `blueprints/headlamp.yaml`, the
   worker variable, the `authentik-secrets` health check and the two
   generated-secret entries, and delete the two `*.sops.yaml` files.

`mainbus test` checks that every line of `cluster_access_oidc_clients` has a
matching blueprint, and the UI's own checks (in `tests/render/validate.py`,
"Cluster UI") go with it.

## Operating

```sh
kubectl -n mainbus-headlamp get helmrelease,pod,ingress
kubectl -n mainbus-headlamp logs deploy/headlamp
kubectl -n mainbus-headlamp logs deploy/headlamp -c plugin-flux       # what the init container copied
kubectl -n mainbus-headlamp logs deploy/headlamp -c plugin-kubevirt
kubectl -n mainbus-headlamp logs deploy/headlamp -c plugin-branding     # empty: it copies silently
kubectl -n mainbus-headlamp exec deploy/headlamp -- ls /headlamp/plugins   # flux, kubevirt, mainbus-branding
```

## Limits

- What a viewer sees in Headlamp follows from `view`, which has no Nodes or
  other cluster-scoped objects, so parts of the cluster overview stay empty for
  viewers ([cluster-access](../cluster-access/README.md), "RBAC").
- The KubeVirt plugin has no create or edit forms, VNC, snapshots or clones
  (above).

## Dashboard

[headlamp.json](../monitoring-metrics/dashboards/headlamp.json) in Grafana's folder MainBus. Headlamp is not scraped (platform/monitoring-coverage.yaml), so requests, 5xx and latency come from Traefik's service `mainbus-headlamp-headlamp-80`, the rest from kube-state-metrics, cAdvisor and its logs.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
