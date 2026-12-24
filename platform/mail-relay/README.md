# Mail Relay

The one way mail leaves a MainBus cluster (ADR-0018). Postfix in relay-only
mode (smarthost), from the docker-postfix project (chart `mail` 5.2.1, image
`boky/postfix` 5.2.1, Postfix 3.10.13 on Debian trixie), pinned in
`releases/<version>.yaml` (`mail_relay.postfix`). It holds no mailboxes,
receives nothing from outside the cluster, never uses port 25 outbound and
does not sign (the upstream provider signs with DKIM for its domain).

## Data flow

```
Forgejo, authentik, Vaultwarden, Grafana, Alertmanager
  -> mail-relay.mainbus-mail-relay.svc:587     plain SMTP inside the cluster, no credentials,
                                       sender = mail.from, admitted by the NetworkPolicy
  -> Postfix queue                     on a 1 GiB Longhorn volume (/var/spool/postfix)
  -> [mail.upstream.host]:port         STARTTLS required, certificate verified,
                                       SASL login from the Secret mail-relay-upstream
  -> the provider delivers             (Proton Mail in the example below)
```

Components never see the provider's credential and only know the relay's
address. Switching provider is one change in `environment.yml` and one
Secret. No other way out: no platform pod but the relay's reaches an SMTP
port anywhere (below, "SMTP egress").

## Configuration

Everything environment-specific comes from the `mail` section of
`environments/<env>/inventory/environment.yml`, through the ConfigMap
`mainbus-environment` ([Environments](https://docs.hardstaq.com/mainbus/environments.html)):

| Setting in the relay | From |
|---|---|
| `RELAYHOST=[${mail_upstream_host}]:${mail_upstream_port}` | `mail.upstream.host`, `mail.upstream.port` |
| `ALLOWED_SENDER_DOMAINS=${mail_sender_domain}` | `mail.sender_domain`: any other sender is refused (`554 5.7.1 ... Access denied`) |
| `POSTFIX_myhostname=mail-relay.${mainbus_domain}` | `domain`: its HELO name to the upstream |
| NetworkPolicy egress port | `mail.upstream.port` |

Fixed for every environment, in [helmrelease.yaml](helmrelease.yaml):
`smtp_tls_security_level = secure` (TLS required and the certificate checked
against the host name; `encrypt` would not verify), TLS 1.2 or later, the
image's CA bundle, one log line per TLS session. With `RELAYHOST_USERNAME`
and a password present the image turns on SASL authentication
(`smtp_sasl_auth_enable`, `noanonymous`) and writes them to
`/etc/postfix/sasl_passwd` (mode 0600) before Postfix starts.

The components and their settings, each checked by `mainbus test`
(`tests/render/validate.py`, "Mail Relay"):

| Component | Where | Settings |
|---|---|---|
| Forgejo | [../forgejo/helmrelease.yaml](../forgejo/helmrelease.yaml) `gitea.config.mailer` | `PROTOCOL = smtp`, `SMTP_ADDR`, `SMTP_PORT = 587`, `FROM = "<from_name>" <from>`, `[mailer.override_header] Reply-To`; `[service] ENABLE_NOTIFY_MAIL` |
| authentik | [../authentik/helmrelease.yaml](../authentik/helmrelease.yaml) `authentik.email` | `AUTHENTIK_EMAIL__HOST`, `__PORT = 587`, `__USE_TLS = false`, `__USE_SSL = false`, `__FROM`; the recovery flow in [../authentik/blueprints/recovery.yaml](../authentik/blueprints/recovery.yaml) |
| Vaultwarden | [../vaultwarden/deployment.yaml](../vaultwarden/deployment.yaml) | `SMTP_HOST`, `SMTP_PORT = 587`, `SMTP_SECURITY = off`, `SMTP_FROM`, `SMTP_FROM_NAME` |
| Grafana | [../monitoring-metrics/helmrelease.yaml](../monitoring-metrics/helmrelease.yaml) `grafana.ini.smtp` | `enabled`, `host = mail-relay.mainbus-mail-relay.svc:587`, `from_address`, `from_name`, `startTLS_policy = NoStartTLS` |
| Alertmanager | same file, `alertmanager.config.global` | `smtp_smarthost`, `smtp_from`, `smtp_hello`, `smtp_require_tls: false`; receivers unchanged (below) |
| wg-portal | [../wg-portal/config.yaml](../wg-portal/config.yaml) `mail` | `host`, `port: 587`, `encryption: none`, `from = "<from_name>" <from>`, no credentials; peer configurations with the file and QR code attached |

None of them has a user name or password for mail. Reply-To is set only
where the component supports it (Forgejo); authentik, Vaultwarden and
Grafana have no such setting.

**Alertmanager** gets only the global SMTP settings: alerts go to the
receiver of the environment, a webhook or Discord. To send them by mail, add
a receiver with `email_configs: [{to: <address>}]` and a route to it; it
inherits everything else from `global`.

## Test domains: accepted and discarded

Load tests with simulated users (ADR-0027) create users at `@nauvis.test`, a
test domain, and the components mail them (Forgejo's notifications,
Vaultwarden's invitations). None of that may reach the upstream: a provider
that sees mail to junk addresses may close the account. On stage `lab` and
`pre`, and never on `prod`, the relay therefore accepts every recipient in
`nauvis.test` or below it and hands it to Postfix's `discard` transport, which
logs `status=sent (test-domain)` with `relay=none` and delivers nothing:

| Setting | lab and pre | prod |
|---|---|---|
| `smtpd_recipient_restrictions` | `reject_non_fqdn_recipient, check_recipient_access <access>, reject_unknown_recipient_domain, check_sender_access lmdb:/etc/postfix/allowed_senders, reject` | the same |
| `<access>` (`mail_discard_access`) | `inline:{ nauvis.test=test_domain_discard, .nauvis.test=test_domain_discard }` | `static:DUNNO`, a lookup that decides nothing |
| `test_domain_discard` (a restriction class) | `check_sender_access lmdb:/etc/postfix/allowed_senders, reject`: only the allowed sender domain | defined, never used |
| `transport_maps` (`mail_discard_transport`) | `inline:{ nauvis.test=discard:test-domain, .nauvis.test=discard:test-domain }` | empty: the image deletes the setting, Postfix's default (none) |

Without the access lookup the domain would still never leave, but the relay
would refuse it at `RCPT` with `450 4.1.2 Recipient address rejected: Domain
not found` (`reject_unknown_recipient_domain`: `.test` has no DNS), and the
components would log and retry a failure for every test user. That refusal is
this relay's own, at `RCPT`, before the mail is queued: the upstream is only
reached after a mail is accepted, so its refusal would come back as a bounce,
never as a reply the component sees. The transport is the rule that keeps mail
off the relayhost; the access lookup only turns the refusal into an accepted,
discarded mail. A mail with test and real recipients is split per recipient:
the test ones are discarded, the others relayed.

The domain list is `mainbus_mail_discard_domains` in
`ansible/inventory/group_vars/all.yml`, fixed, not an `environment.yml`
setting; the two Flux variables are built from it and the stage. The rest of
`smtpd_recipient_restrictions` repeats the image's own string
(`postfix_setup_sender_domains` in `scripts/functions.sh` of v5.2.1), which
this setting replaces: on an image update, compare them. `mainbus test`
checks both stages (tests/stage/judgements.yml; tests/render/validate.py,
the settings with each environment's values).

A load test tool can check this before it runs: the relay's ConfigMap
`mainbus-mail-relay/mail-relay` holds `transport_maps` (each test domain
and its subdomains to a `discard:` transport) and the `check_recipient_access`
table in `smtpd_recipient_restrictions`; an installation without them
(stage `prod`) has no discard rule.

**Any other address is relayed**, on lab and pre too: a typo or a test
address at a real domain reaches the upstream. Give test users addresses in
the test domain only.

## Inside the cluster: plain SMTP, on purpose

The hop from a component to the relay is plain SMTP without authentication. It
never leaves the cluster network, and the NetworkPolicy
([networkpolicy.yaml](networkpolicy.yaml)) admits only the namespaces of
authentik, Forgejo, the monitoring stack, Vaultwarden and the VPN, on 587
only. The relay itself reaches only CoreDNS and the upstream's port. Postfix
offers no STARTTLS inside the cluster (it has no certificate), so components
that default to requiring TLS (Alertmanager) are told not to. Forgejo logs
once at start that SMTP to a non-local address is not recommended; that
warning is expected.

**TLS on this hop** is not configured: the hop stays inside the cluster and
the policy limits it. If you need it, use a certificate from `mainbus-ca`
(the chart's `certs.existingSecret` mounts one and enables `smtpd_use_tls`),
and switch the components to STARTTLS with that CA. The chart then mounts
its `_enable_tls.sh` into `/docker-init.d/` with `subPath`, which cannot
sit inside the read-only `mail-relay-init` mount there: move that hook's
lines into `mail-relay-init` instead.

**NetworkPolicy enforcement.** RKE2's Canal runs Calico's Felix in
policy-only mode (`CALICO_NETWORKING_BACKEND=none`, flannel for the network).
After the first deployment, check that a pod in another namespace times out
on `mail-relay.mainbus-mail-relay.svc:587`.

## SMTP egress

Mail leaves the platform only through the relay, also when an administrator
configures a component by hand: an authentik email stage without the global
settings, Forgejo's or Grafana's mail settings, Vaultwarden's `/admin` page, a
chart's values. [egress/smtp.yaml](egress/smtp.yaml), the ClusterNetworkPolicy
`mainbus-smtp-egress`, applied by its own Flux Kustomization `mail-egress`
(after `calico-tiers`, not after `mail-relay`, so it holds from the first
`mainbus up` even while the relay waits for its credential):

| From a pod of any platform namespace but `kube-system` and `mainbus-mail-relay` | |
|---|---|
| TCP 587 to the relay's pods (`mail-relay.mainbus-mail-relay.svc:587`) | passed on to the NetworkPolicies |
| TCP 25, 465, 587 and 2525 to anything else: the internet, a node, any pod (a customer's included) | **denied** |
| every other port, UDP, ICMP | untouched: no rule matches, the NetworkPolicies decide |

The four ports: SMTP (25), submission over TLS (465), submission (587) and
the alternative submission port many providers offer (2525).

**Why a ClusterNetworkPolicy and not a NetworkPolicy per namespace.**
Kubernetes NetworkPolicies only allow. "Everything but SMTP" as one (port
ranges with `endPort` around the four ports, TCP and UDP, plus the relay)
would make every pod it selects egress-isolated, so ICMP and any other
protocol would stop; allow lists add up, so it would widen the pods that
already have one (Alertmanager's in `mainbus-monitoring` would reach the
internet on every port); and any other NetworkPolicy in the namespace that
allows egress (a chart's own included) would undo it. The ClusterNetworkPolicy
runs in Calico's tier `kube-admin`, before every NetworkPolicy, so nothing in
a namespace can reopen it, and it never accepts: the relay rule passes, the
rest matches nothing and is passed by the tier's default. It is the same
mechanism as the customer boundary, on RKE2's own Canal, with nothing
installed
([../customer-namespaces/README.md](../customer-namespaces/README.md),
"Network boundary", "How Calico runs it").

**Who is covered.** Every namespace without the customer label, so a new
platform component is covered the day it is added, with two exceptions:
`mainbus-mail-relay` (the relay must reach its upstream, on whatever port
`mail.upstream.port` names; its own NetworkPolicy allows only that and DNS)
and `kube-system` (RKE2's own components, none of which sends mail; kept
out so that Traefik reaches a customer pod on any port, and so that a
mistake in this policy cannot take CoreDNS or ingress with it). Customer
namespaces are the customer's, and the customer boundary already keeps
them off the relay.

**What each component reaches.** No rule touches a port other than the four;
the only platform traffic to one of the four is to the relay, which passes.

| Component (namespace) | Egress it needs | SMTP ports among them |
|---|---|---|
| Forgejo (`mainbus-forgejo`) | CoreDNS 53; the platform database `platform-rw.mainbus-db.svc:5432`; authentik's OIDC discovery and token endpoints as `auth.<domain>` (Traefik's vpn entrypoint, 8444 after kube-proxy); the internet on 443, 22 and 9418 for mirrors, migrations and `data.forgejo.org` (Actions); webhooks to whatever URL and port a repository names; the relay | the relay on 587 only |
| authentik (`mainbus-authentik`) | CoreDNS; its Pooler `platform-pooler-authentik.mainbus-db.svc:5432` and `platform-rw.mainbus-db.svc:5432`; the internet on 443 for federated sources and notification webhooks an administrator adds (update check, error reporting, Gravatar and GeoIP are off); the relay | the relay on 587 only; an email stage pointed elsewhere is refused |
| Vaultwarden (`mainbus-vaultwarden`) | CoreDNS; `platform-rw.mainbus-db.svc:5432`; the relay. Icons and push are off ([../vaultwarden/README.md](../vaultwarden/README.md), "Outbound connections"); `/admin/diagnostics` calls github.com and cloudflare.com on 443 | the relay on 587 only |
| Grafana (`mainbus-monitoring`) | CoreDNS; its datasources `monitoring-prometheus` 9090, Alertmanager 9093, `loki.mainbus-monitoring.svc:3100`; authentik's token and userinfo endpoints through Traefik's vpn entrypoint; the relay (update checks and reporting are off) | the relay on 587 only |
| Alertmanager (`mainbus-monitoring`) | its own NetworkPolicy: CoreDNS, the relay's namespace on 587, its peer on 9094, the alert receiver (webhook or Discord, 443) | the relay on 587 only |
| wg-portal, VPN leavers (`mainbus-vpn`) | their own NetworkPolicies: CoreDNS, Traefik, the platform database, the relay's pods on 587 (wg-portal) | the relay on 587 only |
| The rest of the platform (Headlamp, the MainBus UI, the database, the backup gateway, Longhorn, cert-manager, CloudNativePG, Flux, KubeVirt) | DNS, the API server 6443, the database 5432, HTTPS 443 (ACME, Git, registries, object storage), each other's ports | none |

`mainbus test` (`tests/render/validate.py`, "SMTP egress") checks the
policy's shape and evaluates it as the tier runs it, for every platform
namespace: the four ports are denied to the internet, a node and every pod
but the relay on 587, which passes; 22, 53, 80, 443, 3000, 3100, 5432,
6443, 8443, 8444, 9090, 9093, 9418 and the neighbours of each SMTP port,
TCP and UDP, match no rule. It also checks that no in-cluster address in
`platform/` (`<service>.<namespace>.svc:<port>`), no NetworkPolicy and no
Service outside the relay uses one of the four ports, that each
environment's pod network is IPv4 (inside the denied `0.0.0.0/0`) and that
`mail-egress` waits for `calico-tiers` only.

**Limits.**

- **Other ports stay open.** A provider listening on another port (8025,
  for example) or an HTTP mail API on 443 is not SMTP on these ports and
  is not blocked; closing those means an egress allow list per component,
  which MainBus does not set.
- **Host-network pods** (Alloy, `monitoring-collector`) are not pods to
  Calico's policies: their traffic is the node's, which the node firewall
  does not filter outbound (https://docs.hardstaq.com/mainbus/node-firewall.html). None sends mail.
- **IPv4 only.** The cluster has no IPv6 (RKE2's `cluster-cidr` is IPv4 in
  every environment, which `mainbus test` checks); a dual-stack cluster needs
  `::/0` next to `0.0.0.0/0`.
- **A rule Calico cannot convert becomes a deny-all** for every pod of the
  subject (libcalico-go `k8s/conversion/clusternetworkpolicy.go`,
  `k8sClusterNetPolHandleFailedRules`): the rules use only what that file
  converts (pods and networks peers, TCP port numbers), and `mainbus test`
  keeps them so. A new rule here must be checked against that file first.
- **A customer application served by the platform on one of the four
  ports** is not reachable from platform pods (Prometheus scraping a
  metrics port 2525, for example). Traefik is in `kube-system`, outside the
  subject, so ingress to customer pods is unaffected.

**Check it after the first deployment.** `mainbus test` checks the policy's
shape and decisions; `mainbus test-customer-policy` applies it to a
kind API server with rke2-canal's CRD, as a server dry run (a valid object
only: kind's CNI enforces nothing). That Calico enforces it on your cluster
shows from a pod in `mainbus-authentik`:

```sh
kubectl -n mainbus-authentik exec deploy/authentik-worker -- \
  python -c "import socket; socket.create_connection(('smtp.example.com', 587), 5)"   # your upstream's host: times out
kubectl -n mainbus-authentik exec deploy/authentik-worker -- ak test_email <address>      # arrives
```

## The upstream credential

The Secret `mail-relay-upstream` (Opaque, namespace `mainbus-mail-relay`) holds
`RELAYHOST_USERNAME` and `RELAYHOST_PASSWORD`, the names the image reads
(`scripts/functions.sh`, `postfix_setup_relayhost`). It is typed in by the
operator, not generated: the provider issues it. The host and port are not in
it.

It is **mounted as a volume** at `/run/secrets/mail-relay-upstream`
(read-only, mode 0400, the whole directory and never `subPath`, so kubelet
replaces the files when the Secret changes). The container gets
`RELAYHOST_USERNAME` from the Secret (`secretKeyRef`) and
`RELAYHOST_PASSWORD_FILE` pointing at the mounted file, which the image's
`file_env` reads at start: **the password is never an environment
variable**, so `kubectl exec ... env` does not show it.

The Flux Kustomization `mail-relay-secrets` applies
`clusters/<env>/secrets/mail-relay/` with decryption and health-checks the
Secret, and `mail-relay` depends on it: until the Secret is committed and
pushed, the relay does not start, rather than starting and failing every
delivery. Nothing else depends on `mail-relay` (below).

`mainbus test` knows the file from `typed_secrets.yml`
(`environments/<env>/inventory/group_vars/hypervisor/`) and, once it exists,
checks it is encrypted and holds exactly those two keys.

### Example: Proton Mail

A provider account that issues SMTP tokens, here Proton Mail for the example
environment `local`; the steps are the same for any provider with SMTP
submission and a user name and password.

1. In Proton Mail (a paid plan with a custom domain, here `example.com`),
   create the address `mainbus-local@example.com`.
2. **Settings**, **IMAP/SMTP**, **SMTP tokens**: generate a token for that
   address. Proton shows it once. (Menu names from Proton's documentation.)
3. Create the Secret: two hidden prompts, `RELAYHOST_USERNAME` (the
   address) and `RELAYHOST_PASSWORD` (the token); no editor, nothing in
   clear on disk ([Bootstrap secrets](https://docs.hardstaq.com/mainbus/secrets.html)):

   ```sh
   mainbus secret-set -e local --file clusters/local/secrets/mail-relay/mail-relay-upstream.sops.yaml
   ```

4. Commit and push the encrypted file in the environment repository
   (`mainbus-env-local`; `--file` is relative to it).

Proton accepts only the token's address as sender (without a login it
answers `553 5.7.1 ... Sender address rejected: not logged in`), so
`mail.from` is that address.

## Rotating the upstream credential

A new token (or a new address) takes effect **without a restart and without
any manual step in the cluster**:

```sh
ENV=<env>                                        # from the code checkout
DATA=$(bin/mainbus locate $ENV --field data_root)   # its environment repository
mainbus secret-set -e $ENV --file clusters/$ENV/secrets/mail-relay/mail-relay-upstream.sops.yaml --force
git -C "$DATA" add clusters/$ENV/secrets/mail-relay/mail-relay-upstream.sops.yaml
git -C "$DATA" commit -m "$ENV: rotate the mail relay token" && git -C "$DATA" push
```

Then, with nobody acting:

1. Flux's `mail-relay-secrets` applies the new Secret (its interval, or
   `flux reconcile kustomization mail-relay-secrets --with-source` to
   hurry it).
2. kubelet replaces the files in the pod's Secret volume, within about a
   minute (its sync period).
3. [sasl-watch.sh](sasl-watch.sh), in the relay's own container, compares
   the files with `/etc/postfix/sasl_passwd` every 30 s. On a difference it
   rewrites the map (mode 0600), runs `postmap`, `postfix reload` and
   `postfix flush`, and logs one line:
   `sasl-watch: upstream credential changed: SASL map rebuilt, Postfix
   reloaded, queue flushed`. It never prints the credential. Mail deferred
   with the old token leaves at once.

So within about two minutes of Flux applying the Secret. To check:

```sh
kubectl -n mainbus-mail-relay logs mail-relay-0 | grep sasl-watch
kubectl -n mainbus-mail-relay logs mail-relay-0 | grep -E 'status=(sent|deferred)' | tail
kubectl -n mainbus-mail-relay exec mail-relay-0 -- mailq
```

Revoke the old token at the provider only after the log shows the change
and a mail has gone out (`status=sent`).

**How it works.** No new service (ADR-0008: no Reloader), no sidecar and no
other image. The image runs every `*.sh` in `/docker-init.d/` after its
own set-up, before supervisord starts Postfix
(`execute_post_init_scripts`, `scripts/functions.sh` of v5.2.1); a file
that is not executable is run with `bash` rather than sourced into the
start-up. `sasl-watch.sh` comes from the ConfigMap `mail-relay-init`
(generated by [kustomization.yaml](kustomization.yaml), mode 0444, mounted
at `/docker-init.d`). At start it adds a `[program:sasl-watch]` section to
`/etc/supervisord.conf`, so supervisord runs the watcher next to Postfix,
restarts it if it dies, and sends its output to the pod log. It runs as
root in the same container, with the same capabilities; nothing was added
to the security context. If the files are unusable (a key missing or
empty) it logs that and leaves the map as it is.

**Why not another way.** A checksum annotation of the Secret on the pod
template: the chart only hashes its own ConfigMap, Helm cannot hash a
Secret another Kustomization applies (only through `lookup`, and then only
when helm-controller reconciles, not when the Secret changes), and
`valuesFrom` would put the secret into the release's values. A kustomize
`secretGenerator` with a hash suffix: the HelmRelease's values would need
a name rewrite kustomize does not do for them, and the Secret would have to
move into the platform Kustomization. A native sidecar: `postfix reload`
needs the master's process and `/etc/postfix`, which another container
does not share without `shareProcessNamespace` and a second image to pin.
Cron, which the image runs: Debian's cron goes through PAM, a known
source of failures in containers, and its jobs log nowhere useful.

**A change to the script** changes the pod's `checksum/sasl-watch`
annotation (in [helmrelease.yaml](helmrelease.yaml); `mainbus test` checks it
is the script's sha256), so the pod restarts once and runs the new
version. Update the annotation with `sha256sum sasl-watch.sh`.

## When the relay or the upstream is down

- **Two relays** (ADR-0032, https://docs.hardstaq.com/mainbus/replication.html): `mail-relay-0` and
  `mail-relay-1`, never on the same node (required anti-affinity), with a
  PodDisruptionBudget that keeps one up. Each keeps its own queue on its
  own 1 GiB volume and senders reach either through the Service, so a
  drain or a lost node leaves one relay accepting mail. Mail already queued
  on a relay whose node is down waits there until that pod is back. The
  commands under "Operating" name `mail-relay-0`; run them on
  `mail-relay-1` too.
- **No Flux Kustomization depends on the relay.** Mail is not needed to run:
  every component starts without it. While the relay is missing or down, their
  mail fails at their end and is logged there (Forgejo's mail queue,
  authentik's worker task, Grafana, Alertmanager); Vaultwarden shows the
  error, and an invitation stays recorded and can be sent again. Do not count
  on a component to retry such a mail: treat mail sent while the relay is down
  as lost.
- **Upstream down or refusing temporarily:** the relay has accepted the mail
  and keeps it in its queue on the volume, retrying with Postfix's backoff
  for up to 5 days (`maximal_queue_lifetime`, the default), then bounces it.
  A restart or a move to another node keeps the queue.
- **Upstream refusing permanently** (wrong credential, sender not allowed):
  the mail bounces at once. The bounce goes to the sender address through
  the same upstream, which refuses a bounce's empty sender, so it is
  dropped: read the relay's log.
- On a restart the chart's preStop hook flushes the queue; it is cut short
  after 30 s, which loses nothing since the queue is on the volume.

## Testing

1. **Forgejo:** sign in as an administrator, **Site Administration**,
   **Configuration**, **Mailer configuration**, **Send testing email** to
   your address.
2. **Vaultwarden:** `https://pass.<domain>/admin`, **Settings**, **SMTP
   Email Settings**, **Send test email**.
3. authentik (optional): `kubectl -n mainbus-authentik exec deploy/authentik-worker
   -- ak test_email <address>`.

Each should arrive from `mail.from_name` and `mail.from`, in the example
"MainBus (local)" `<mainbus-local@example.com>`. With Proton Mail it also
appears in that address's Sent folder.

## Operating

```sh
kubectl -n mainbus-mail-relay get helmrelease,statefulset,pod,pvc,networkpolicy
kubectl -n mainbus-mail-relay logs statefulset/mail-relay                 # postfix/smtp: to=, relay=, status=
kubectl -n mainbus-mail-relay logs statefulset/mail-relay | grep 'Verified TLS'
kubectl -n mainbus-mail-relay exec mail-relay-0 -- mailq                  # the queue
kubectl -n mainbus-mail-relay exec mail-relay-0 -- postfix flush          # retry now
kubectl -n mainbus-mail-relay exec mail-relay-0 -- postsuper -d <queue id>   # drop one mail
kubectl -n mainbus-mail-relay exec mail-relay-0 -- postconf relayhost smtp_tls_security_level smtp_sasl_auth_enable
kubectl -n mainbus-mail-relay logs mail-relay-0 | grep sasl-watch            # the credential watcher
kubectl -n mainbus-mail-relay exec mail-relay-0 -- bash /docker-init.d/sasl-watch.sh sync   # compare now
```

The logs also reach Loki through Alloy, like every pod's. A line
`warning: not set-gid ... /usr/sbin/postqueue` at start is expected: without
`CAP_FSETID` the image's `postfix set-permissions` cannot keep the set-gid
bits, and nothing here uses `sendmail` or `postqueue` as a non-root user.

## Security context

Postfix's master runs as root and drops to the `postfix` user per process,
and the image's start-up changes ownership in the queue, so it cannot run as
non-root. All capabilities are dropped except CHOWN, DAC_OVERRIDE, FOWNER,
SETUID, SETGID, NET_BIND_SERVICE and KILL; no privilege escalation;
RuntimeDefault seccomp; no service account token; no Service links. The root
file system stays writable (the start-up writes `/etc/postfix`, and
`sasl-watch.sh` the map and `/etc/supervisord.conf`). The credential watcher
needs nothing more.

## Updating the image or the chart

What MainBus relies on, to compare on every update:

- **The chart.** It has a `values.schema.json`: `helm template` with these
  values must pass it. Read the difference of the two renderings: the
  ConfigMap (`ALLOWED_SENDER_DOMAINS`, `RELAYHOST`, `POSTFIX_*`), the
  Service on 587, the StatefulSet with the pinned image, the 1 GiB
  `longhorn` claim, the Secret volume (mode 0400, no `subPath`),
  `RELAYHOST_USERNAME` from `secretKeyRef`, `RELAYHOST_PASSWORD_FILE`, the
  `mail-relay-init` ConfigMap at `/docker-init.d` and the security context.
- **The image's start-up functions** in `scripts/functions.sh`:
  `postfix_setup_sender_domains`, `postfix_setup_relayhost`,
  `execute_post_init_scripts`, and `postfix_custom_commands`, which skips
  Kubernetes' `MAIL_*` service variables (none here: Service links are off).
- **Memory.** `/tmp` is an emptyDir in memory (`sizeLimit: 128Mi`), which
  counts against the container's limit; the image writes a few KiB there.
  The container takes about 40 MiB with a limit of 192 MiB.
- **DKIM.** The image's DKIM backend is rspamd; without DKIM keys its
  supervisord program only sleeps (`scripts/rspamd.sh`).
- **The components' settings** ("Configuration") against the version you
  pin: Forgejo `modules/setting/mailer.go`; authentik
  `authentik/lib/default.yml`; Vaultwarden `src/config.rs`; Grafana
  `conf/defaults.ini`; Alertmanager `config/config.go`.

Then run the new image locally with exactly the capabilities of "Security
context" and a relayhost on a closed local port: `postconf -n` against the
old one, the health check, a mail from the allowed domain accepted and one
from another domain refused (`554 5.7.1`), and on stage `lab` the test domain
accepted and discarded. On the cluster, send a test mail ("Testing"), and
rotate the credential once ("Rotating the upstream credential").

## Known limits

- **The provider's sending limits** apply to the whole installation. Proton
  Mail's SMTP page states none; assume there is one, keep the volume low
  (ADR-0018), and watch the log for deferrals.
- **One sender address.** Use the address the credential belongs to as
  `mail.from`; whether another address of the domain is accepted with the
  same credential is the provider's rule.
- **No TLS on the hop inside the cluster** ("Inside the cluster").
- **No metrics:** the chart's exporter is unpinned and off, so no alert
  watches a growing queue. Look at the dashboard, or run `mailq`
  ("Operating").

## Dashboard

[mail-relay.json](../monitoring-metrics/dashboards/mail-relay.json) in
Grafana's folder MainBus. The relay has no metrics (the chart's exporter is
unpinned and off, a decision recorded in platform/monitoring-coverage.yaml),
so deliveries are counted from Postfix's lines in Loki by `status=` (sent,
deferred, bounced) and rejections from `NOQUEUE: reject` and `authentication
failed`; its error lines include warnings, rejections, deferrals and bounces.
Its volumes, pods and resources come from the kubelet, kube-state-metrics and
cAdvisor.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
