# Vaultwarden: password manager

Passwords for people, used from the official Bitwarden clients (browser
extension, desktop, mobile, CLI, the web vault), signed in through authentik
and nothing else (single sign-on only, below). ADR-0007.

| | |
|---|---|
| Vaultwarden | 1.38.0, image `ghcr.io/dani-garcia/vaultwarden:1.38.0` (Debian), pinned by digest; web vault 2026.11.5 |
| Deployed as | plain manifests in this directory: Deployment, Service, Ingress, PVC; no chart |
| Web | `https://pass.<domain>`, Ingress class `traefik`, certificate from `mainbus-ca` |
| Admin panel | `https://pass.<domain>/admin`, token in Secret `vaultwarden-admin`; it knows only the token, so it works with single sign-on only and while authentik is down |
| Sign-in | single sign-on through authentik only (`SSO_ONLY=true`), application `vaultwarden`, for `mainbus-vpn-users`, `mainbus-admins` and `customer-admins`: ["Sign-in through authentik"](#sign-in-through-authentik) |
| Database | `vaultwarden` on the platform database (`platform-rw.mainbus-db.svc:5432`), role `vaultwarden`, TLS (`sslmode=require`); pool `DATABASE_MAX_CONNS` 10, role limit 11 ([connection budget](../db/README.md#connection-budget)) |
| Start | waits until the database accepts connections: init container `wait-for-database` ([platform/db/README.md](../db/README.md#start-order), "Start order") |
| Storage | PVC `vaultwarden-data`, the environment's `vaultwarden.volume_gib` (1 GiB in the local environment), Longhorn, ReadWriteOnce, never pruned |
| Flux Kustomizations | `namespaces`, `vaultwarden-secrets`, `vaultwarden-certificate` (`certificate/`), `db-secrets`, then `vaultwarden` (this directory) |

The version comes from [the release file](../../releases)
(`passwords.vaultwarden`); `mainbus test` fails if the image in
[deployment.yaml](deployment.yaml) drifts from it.

## Why no chart

Vaultwarden has no official Helm chart. The community charts
(guerzon/vaultwarden is the most used) wrap one container, one Service, one
Ingress and one PVC in a values surface that is larger than the manifests it
renders, maintained by a third party on its own release cycle. That would be
a second version to track and review on every upgrade, for nothing the
platform needs. Four plain manifests are shorter than the values file would
be, show exactly what runs, and pin the image in one place. An upgrade is a
change of one digest here and in the release file.

The host name is `pass` (https://docs.hardstaq.com/mainbus/naming.html#hostnames), not `vault`:
`vault.` would read as HashiCorp Vault, and people looking for their passwords
should find them by name.

## Order

```
namespaces ──┬─> vaultwarden-secrets (vaultwarden-admin, -config, -sso) ─┐
             ├─> db-secrets (db-vaultwarden) -> role "vaultwarden"       │
             ├─> db (Cluster, Database "vaultwarden": Ready once the     ├─> vaultwarden
             │   role exists)  <- cnpg, longhorn                         │
             └─> vaultwarden-certificate (Certificate vaultwarden-tls) ──┤
longhorn, mainbus-ca (also before the certificate) ──────────────────────┘
```

Same pattern as Forgejo ([platform/forgejo/README.md](../forgejo/README.md)):
the namespace is in [platform/namespaces](../namespaces); `vaultwarden-secrets`
is Ready only once all three Secrets exist (explicit `healthChecks`), so the
Deployment never starts without them; `vaultwarden-certificate` is Ready once
the Certificate is, so the Secret `vaultwarden-tls`, whose `ca.crt` the pod
mounts, exists before the pod ("Trust and names"); `vaultwarden` waits for the
Deployment to be available, which needs `/alive`, which needs the database.

**`vaultwarden` does not depend on authentik**, unlike Forgejo, on purpose:
Vaultwarden reads authentik at every sign-in and never at start, so it
starts and serves the admin panel with authentik down, and a dependency would
stop Flux applying a change to `vaultwarden` exactly when the break-glass
change has to go through ("Break-glass"). On a new installation the first
sign-ins fail until authentik answers.

## Secrets

All generated per environment by `mainbus secrets-init` (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets),
declared in
`environments/<env>/inventory/group_vars/hypervisor/generated_secrets.yml`.
The first three share values and are generated together; the last two are a
second group, generated together, and a file of their own so that an
installation that is already up gets them without touching the first group:

| Secret (namespace) | Keys | Used for |
|---|---|---|
| `db-vaultwarden` (`db`) | `username`, `password` | the PostgreSQL role, set by CloudNativePG |
| `vaultwarden-config` (`vaultwarden`) | `database-url`, `admin-token-hash` | `DATABASE_URL` and `ADMIN_TOKEN` in the pod |
| `vaultwarden-admin` (`vaultwarden`) | `token` | the admin panel token in clear, for people; not mounted |
| `vaultwarden-sso` (`vaultwarden`) | `client-secret` | `SSO_CLIENT_SECRET`: the OIDC client secret, a `template` of the next row |
| `authentik-client-vaultwarden` (`authentik`) | `client-secret` | the same value, read by authentik's worker into the blueprint ("Secrets" under "Sign-in through authentik") |

`database-url` is
`postgresql://vaultwarden:<password>@platform-rw.mainbus-db.svc:5432/vaultwarden?sslmode=require`:
a libpq URI (Vaultwarden 1.37 refuses a `DATABASE_URL` without a known
scheme), the role password from a template, so it cannot drift from the
role's. `sslmode=require` encrypts without checking the certificate, which
works with CloudNativePG's own CA; `verify-full` would need that CA
(`Secret/platform-ca` in `mainbus-db`) in this namespace and
`sslrootcert=<path>` in the URL.

The pod reads its Secret only at start. After changing `vaultwarden-config`:
`kubectl -n mainbus-vaultwarden rollout restart deployment/vaultwarden`.

## Admin panel

`ADMIN_TOKEN` is an **Argon2id PHC string**, as Vaultwarden recommends, not
the token itself. `mainbus secrets-init` generates a 48-character token into
`vaultwarden-admin` and its hash into `vaultwarden-config` in the same run
(`hash: argon2id` in the declaration, an extension of the generator, with the
parameters `vaultwarden hash` uses). So the token never sits in the pod's
environment, in `/proc`, or in anything copied from the volume, and
Vaultwarden logs no plain-token warning.

To log in at `/admin`:

```sh
ENV=<env>                                       # from the code checkout
SECRETS=$(bin/mainbus locate $ENV --field secrets_dir)
DATA=$(bin/mainbus locate $ENV --field data_root)
SOPS_AGE_KEY_FILE=$SECRETS/age.key $(scripts/tools-bin.sh $ENV)/sops decrypt \
  --extract '["stringData"]["token"]' "$DATA/clusters/$ENV/secrets/vaultwarden/vaultwarden-admin.sops.yaml"
# or, from the running cluster:
kubectl -n mainbus-vaultwarden get secret vaultwarden-admin -o jsonpath='{.data.token}' | base64 -d
```

**Settings stay in Git.** Settings saved on the admin panel's settings page
would normally go to `config.json` on the volume and override the
environment from then on, silently and outside Git. `CONFIG_FILE` points at
a path on the read-only root file system instead, so saving fails with an
error. Caveat: Vaultwarden applies the new settings in
memory before it tries to write them, so they take effect until the pod
restarts. Change settings in [deployment.yaml](deployment.yaml), never on
that page; after a mistaken save,
`kubectl -n mainbus-vaultwarden rollout restart deployment/vaultwarden` returns to
Git's settings. That holds for every `SSO_*` setting too, and is also the
way to close the account window ("Sign-in through authentik"). It is
not a way to the break-glass: the switch that matters there does not reach
the web vault from the panel ("Break-glass"). The rest of the panel (users, organisations,
invitations, diagnostics) works normally, and with single sign-on only: it
checks nothing but the admin token.

**Rotating the token.** The two values must change together. Either delete
`vaultwarden-admin.sops.yaml`, `vaultwarden-config.sops.yaml` and
`../db/db-vaultwarden.sops.yaml` (the group, under
`clusters/<env>/secrets/vaultwarden/` of the environment repository) and run
`mainbus secrets-init -e <env>`, which also gives the role a new password that
CloudNativePG applies; or edit by hand: a new token in `vaultwarden-admin`
(`mainbus secret-edit -e <env> --file ...`), its hash from
`kubectl -n mainbus-vaultwarden exec -it deploy/vaultwarden -- /vaultwarden hash`
into `admin-token-hash` of `vaultwarden-config`. Then commit and push in the
environment repository and restart the pod.

## First users

Nobody registers with a password (`SIGNUPS_ALLOWED=false`), and with single
sign-on only (`SSO_ONLY`) the registration form is hidden. A person in
`mainbus-vpn-users`, `mainbus-admins` or `customer-admins` in authentik signs
in with single sign-on and their account is created at the first sign-in:
no invitation is needed (`SSO_SIGNUPS_ALLOWED=true`; "What it changes for
people" under "Sign-in through authentik"). The operator adds the person to
a group in authentik ([wg-portal](../wg-portal/README.md), "A peer for a new
user"), and tells them the server URL `https://pass.<domain>`.

An invitation is optional and still valid. Mail goes through the Mail Relay
([platform/mail-relay](../mail-relay/README.md), ADR-0018), so an
invitation from the admin panel is mailed (`send_invite` in 1.37.4's
`src/mail.rs`; with single sign-on the link carries `orgSsoIdentifier`, so it
leads to the single sign-on page, not a registration form):

1. The administrator logs in at `/admin`, **Users**, **Invite User**, with
   the person's address. Vaultwarden mails them an invitation link.
2. The person follows the link, signs in through authentik, and the account
   is linked to that sign-in and the person sets a master password.
3. Organisations and collections are created in the web vault by their
   users. An organisation's owner invites members by address
   (`INVITATIONS_ALLOWED=true`); they get the invitation by mail, the member
   signs in through authentik, and the owner then confirms them in the
   organisation.

If the relay itself is unreachable, sending fails and Vaultwarden shows the
error; the invitation is recorded, and is sent again from the panel once the
relay answers. If only the upstream is down, the relay accepts the mail and
delivers it later from its queue.

`SIGNUPS_DOMAINS_WHITELIST` is not used: it would open registration to anyone
who can reach the page and owns an address at that domain (and, 1.37.4
`is_sso_signup_allowed`, it would replace `SSO_SIGNUPS_ALLOWED` for single
sign-on too).

With mail, Vaultwarden also sends password hints (if the user set one),
new-device notices, email 2FA codes (if a user enables that method) and
emergency access notifications. The master password still cannot be
recovered by anyone, by design.

**Test mail:** `/admin`, **Settings**, **SMTP Email Settings**, **Send test
email** (the settings are read-only there: they come from the Deployment,
and saving is refused on purpose, `CONFIG_FILE` above).

**Only through the relay.** Even with other SMTP settings (a changed
Deployment), the pod reaches TCP 25, 465, 587 and 2525 only on the relay:
any other SMTP host times out
([../mail-relay/README.md#smtp-egress](../mail-relay/README.md#smtp-egress)).

## Configuration choices

- **One replica**, `strategy: Recreate` (ReadWriteOnce volume). Vaultwarden
  keeps WebSocket subscriptions and rate limits in memory, so a second
  replica would also need sticky sessions. An upgrade or a node failure is a
  short outage.
- **Hardened pod**: UID 1000 (the image runs as root by default and supports
  any user on a port above 1024, hence `ROCKET_PORT=8080`), read-only root
  file system, no privilege escalation, all capabilities dropped,
  RuntimeDefault seccomp, no service account token, no service links. `/tmp`
  is an emptyDir; Vaultwarden's own temporary files go to `/data/tmp`.
- **WebSocket notifications** (`ENABLE_WEBSOCKET=true`): live sync for open
  clients. Since 1.29 they are on the main port at `/notifications/hub`,
  so the one Ingress carries them. Traefik v3.7 proxies the upgrade without
  middleware; its entry point `readTimeout` (60 s) does not cut a WebSocket,
  because Go's HTTP server clears the connection's deadlines when the proxy
  takes it over. It does apply to slow uploads: an attachment that takes longer
  than 60 s to upload is cut, which is the Traefik configuration's concern
  (platform/traefik).
- **Mobile push off** (`PUSH_ENABLED=false`): it relays through Bitwarden's
  servers and needs an installation id from bitwarden.com. Mobile clients
  sync when opened.
- **Sizing** for a small installation: requests 50m CPU and
  64 MiB, memory limit 256 MiB (it idles under 40 MiB; an admin login runs
  Argon2 with 64 MiB); 1 GiB volume (2 GiB of Longhorn replicas with two
  replicas, 3 GiB with the default three), which grows online. The requests and
  limit are the code defaults, overridable as
  `sizing.vaultwarden.vaultwarden` (the init container:
  `sizing.vaultwarden.wait-for-database`; [platform/sizing.md](../sizing.md)).
- **Client IPs**: Traefik sets `X-Real-IP`, which Vaultwarden reads by
  default and trusts from private addresses (the pod network). That
  address is never the person's: over the VPN (`exposure.vaultwarden:
  vpn`, the default) wg-portal masquerades every peer to its own pod
  address ([platform/wg-portal](../wg-portal/README.md), "How it works"),
  and on the public entrypoint `externalTrafficPolicy: Cluster` makes it a
  node's. So the rate limits are the company's,
  not a person's: "Rate limits", below.
- **Product defaults kept**: Sends, emergency access, password hints (mailed
  to the account's address on request), organisation creation by any user
  (`ORG_CREATION_USERS`), 2FA methods, email 2FA among them.

## Rate limits

Vaultwarden 1.37.4 limits requests per client address with three buckets
(`src/ratelimit.rs`, `src/config.rs`): logins and 2FA codes
(`/identity/connect/token`), the unauthenticated endpoints (`prelogin`,
password hints, login with a device, account deletion by mail), and the admin
panel. Its defaults, burst 10 then one login a minute, and burst 50 then
one unauthenticated request a minute, are meant for one person per
address. Here every person shares one address ("Client IPs", above): with the
defaults, more than 50 people signing in together get 429
("Too many requests") on `POST /identity/accounts/prelogin`, the
unauthenticated bucket.

| Setting ([deployment.yaml](deployment.yaml)) | Default | Here | Why |
|---|---|---|---|
| `LOGIN_RATELIMIT_SECONDS`, `LOGIN_RATELIMIT_MAX_BURST` | 60, 10 | 1, 300 | 300 people can sign in at once (2FA codes count in the same bucket), then one login a second, 3600 an hour, for the whole company |
| `UNAUTHENTICATED_RATELIMIT_SECONDS`, `UNAUTHENTICATED_RATELIMIT_MAX_BURST` | 60, 50 | 1, 600 | a prelogin before every login, plus hints and device approvals, shared by everybody |
| `ADMIN_RATELIMIT_SECONDS`, `ADMIN_RATELIMIT_MAX_BURST` | 300, 3 | unchanged | only the operator signs in to `/admin` |

The same in every environment: the shape (one address for everybody) is
the same everywhere, and 1 s is the shortest period Vaultwarden takes
(whole seconds, not zero). A company well beyond 300 people needs larger
bursts.

**The tradeoff.** With single sign-on only, Vaultwarden refuses the
password grant before it counts or checks anything, so these limits do not
bound guessing at the token endpoint: they bound the single sign-on's calls (a
token exchange counts in the login bucket) and the API key logins, which
count in it as well and are not refused ("Break-glass" under "Sign-in
through authentik"). That does **not** make them guard nothing: `POST
/api/two-factor/send-email-login` is unauthenticated, is not gated by
`SSO_ONLY`, is on here because SMTP is configured, counts in the login bucket
and checks the master password hash it is given, with a different answer for a
wrong password. So the login limit is still the bound on online guessing of a
master password, and it is not relaxed further because single sign-on is on.
What follows is what it bounds, here and if single sign-on only is switched off
at the break-glass. The limit is the only bound on online guessing of a
master password: Vaultwarden has no lockout per account. With the
defaults, one address could try about 1440 passwords a day; with these,
about 86400. The defaults are no per-person limit here either:
one script on the VPN, or ten people mistyping, would lock the whole company
out of Vaultwarden for minutes. What stands besides: Vaultwarden is behind
the VPN (ADR-0026), so a guesser needs a working WireGuard peer, that is a
company account or a stolen device; each guess costs the guesser the
client's key derivation (PBKDF2 or Argon2, the account's own setting);
2FA, where a person has it, stops a guessed password (not at the API key
login, which bypasses it); and a strong master password stays the real
defence. No alert watches failed Vaultwarden logins: the dashboard counts them
from its log ("Dashboard"), which shows guessing that these limits allow.

**Why not the real client address.** Over the
VPN the address is lost in wg-portal's masquerade, which is there for two
reasons: the cluster has no route back to the peers' network
(`vpn.peer_cidr` lives only inside wg-portal's pod, and a route to a pod
address changes when the pod moves), and Traefik's `vpn` entrypoint and
NetworkPolicies admit VPN traffic by its source being wg-portal's
namespace. Without it, every node would need a route to the peers'
network through wg-portal's current pod and the policies would have to
admit `vpn.peer_cidr` instead. `externalTrafficPolicy: Local` on Traefik
would keep addresses only on the public entrypoint, which Vaultwarden does
not use by default.

## Outbound connections

The conservative default: Vaultwarden makes no outbound connection in normal
operation.

| Source | Setting | Effect |
|---|---|---|
| Website icons | `DISABLE_ICON_DOWNLOAD=true`, `ICON_CACHE_TTL=0` | The server would otherwise fetch the favicon of every site in every vault, which tells those sites (and anyone watching the network) which services the company uses. Clients show a generic icon. `ICON_SERVICE` pointing at an external service would instead send the browsers there, which leaks the same list to that service |
| Mobile push | `PUSH_ENABLED=false` (the default, explicit) | No relay through push.bitwarden.com |
| Have I Been Pwned | no `HIBP_API_KEY` | The server never queries it. The web vault's own exposed-password report runs in the browser, with k-anonymity, when a user asks for it |
| SMTP | the Mail Relay inside the cluster (`SMTP_HOST`, plain SMTP, no credentials) | Mail leaves only through the relay, enforced: no other host is reachable on an SMTP port ([../mail-relay/README.md#smtp-egress](../mail-relay/README.md#smtp-egress)) |
| authentik (single sign-on) | `SSO_AUTHORITY`, `https://auth.<domain>/application/o/vaultwarden/` | The discovery document, token and user-info endpoints, at every sign-in and refresh, through Traefik's `vpn` entrypoint inside the cluster (CoreDNS answers `auth.<domain>` with `traefik-vpn`); never at start. Trusts `mainbus-ca` ("Trust and names") |
| Duo, Yubico OTP | not configured | Nothing to contact |
| Admin diagnostics page | cannot be switched off | Opening `/admin/diagnostics` contacts github.com (latest version) and cloudflare.com (time check). Only when an administrator opens it |

Apart from the calls to authentik, Vaultwarden makes no connection but to the
database at start, during migrations, at an admin login, an invitation or an
icon request. No NetworkPolicy enforces it for hosts outside the SMTP ports:
the settings above do.

## Sign-in through authentik

Single sign-on is the only way to sign in (ADR-0007): people sign in through
authentik over OpenID
Connect, and Vaultwarden's own e-mail and master password sign-in is refused
(`SSO_ONLY=true`). The master
password still exists, as the key that encrypts the vault: single sign-on
replaces the sign-in, not the unlock. The admin panel knows
only the admin token.

The source references below are to Vaultwarden 1.37.4 (`src/config.rs`,
`src/sso.rs`, `src/sso_client.rs`, `src/api/identity.rs`, at the tag) and
authentik 2026.8.4, with Vaultwarden's wiki page "Enabling SSO support using
OpenId Connect". They hold for 1.38.0, line numbers aside: every
variable [deployment.yaml](deployment.yaml) sets has the same name and
default there; only the integer types of the rate
limits and `ICON_CACHE_TTL` are narrower, and the values set here fit them.
What 1.38.0 changes in the sign-in code: Vaultwarden checks the PKCE
verifier itself as well; the userinfo answer must be about the same subject
as the ID token, as authentik's is; and while authentik cannot be reached, or
answers with a server error, a refresh gets HTTP 503 and the session stays
("When authentik is down").

### What is configured

[deployment.yaml](deployment.yaml) sets every `SSO_*` variable that matters,
the defaults included, so that a different default in a later version
changes nothing silently; `mainbus test` pins each value. The line is where
1.37.4 defines it in `src/config.rs`.

| Variable | Set to | 1.37.4 default | Line |
|---|---|---|---|
| `SSO_ENABLED` | `true` | `false` | 818 |
| `SSO_ONLY` | `true`: the password grant answers "SSO sign-in is required", registration is hidden | `false` | 820 |
| `SSO_SIGNUPS_ALLOWED` | `true`: an account is created at the first sign-in of a person authentik admits | `true` | 822 |
| `SSO_SIGNUPS_MATCH_EMAIL` | `false`: an address never links a sign-in to an account that already has a master password | `true` | 824 |
| `SSO_ALLOW_UNKNOWN_EMAIL_VERIFICATION` | `false`: a provider that does not say the address is verified is refused | `false` | 826 |
| `SSO_CLIENT_ID` | `vaultwarden` | empty | 828 |
| `SSO_CLIENT_SECRET` | from Secret `vaultwarden-sso`, key `client-secret` | empty | 830 |
| `SSO_AUTHORITY` | `https://<authentik's host>/application/o/vaultwarden/`: exactly the issuer authentik publishes for the application, trailing slash included | empty | 832 |
| `SSO_SCOPES` | `email profile offline_access` (`openid` is implicit: listing it sends it twice) | `email profile` | 834 |
| `SSO_PKCE` | `true` | `true` | 838 |
| `SSO_AUTH_ONLY_NOT_SESSION` | `false`: the session follows authentik's tokens | `false` | 846 |
| `SSL_CERT_DIR` | `/etc/ssl/certs:/etc/mainbus-ca` | unset | not Vaultwarden's: the TLS stack's |

Not set, and why: `SSO_CLIENT_CACHE_EXPIRATION` (default `0`, line 848: the
discovery document is fetched at every sign-in and refresh, so nothing goes
stale when authentik rotates its keys, and the pod starts without authentik),
`SSO_AUTHORIZE_EXTRA_PARAMS` (836), `SSO_AUDIENCE_TRUSTED` (840: only the
client ID is a trusted audience, which is what authentik sends),
`SSO_CALLBACK_PATH` (842: generated from `DOMAIN` as
`<DOMAIN>/identity/connect/oidc-signin`, `generate_sso_callback_path`),
`SSO_MASTER_PASSWORD_POLICY` (844, optional: a policy on the master password
the person sets), `SSO_DEBUG_TOKENS` (850: it logs
every token). With `SSO_ENABLED`, Vaultwarden refuses to start unless client
ID, client secret and authority are set and parse (`src/config.rs`, 1106 to
1113): it checks nothing over the network.

authentik's side is [blueprints/vaultwarden.yaml](../authentik/blueprints/vaultwarden.yaml):
provider and application `vaultwarden`; confidential client with PKCE; the
only redirect URI, matched strictly, is `https://pass.<domain>/identity/connect/oidc-signin`,
whichever Bitwarden client signs in (the clients return to Vaultwarden, never
to authentik: `src/sso.rs`, `authorize_url`); grants `authorization_code` and
`refresh_token`; signing key RS256 (the self-signed key; with none authentik
signs with the client secret, HS256, which Vaultwarden does not read) and no
encryption key (a JWE fails to parse); access token valid one hour (the
Bitwarden clients treat an access token that expires within 5 minutes as
expiring; authentik's default, set here so a change in the UI is reverted),
refresh token 30 days, renewed on every use (`refresh_token_threshold`
`seconds=0`); scopes `openid`, the e-mail scope below, MainBus's profile
(`preferred_username` names the account; the groups claim keeps privileged
`mainbus-*` groups for the operator, ADR-0024) and `offline_access`.

### Who may sign in

Members of `mainbus-vpn-users` (the customer's people with VPN access:
Vaultwarden is behind the VPN, ADR-0026), `mainbus-admins` (the operator) and
`customer-admins` (ADR-0024). The same three groups as the VPN portal, by an
expression policy bound to the application, so authentik refuses anyone else
before it issues a token. Everyone else who has an authentik account is
refused at authentik and gets no Vaultwarden account. No user is created
by any of this.

### The e-mail address

Vaultwarden links an account to authentik's `{issuer}/{sub}`, once, and
then signs that account in whatever address authentik reports; it only
mails the person when the address changed (`src/api/identity.rs`,
`sso_login`). Every single sign-on sign-in needs an `email` claim, in the
ID token or from userinfo, returning accounts included ("Neither id token
nor userinfo contained an email", `src/sso.rs`, `exchange_code`, before the
account lookup). Its value matters only at the first sign-in, and there it
needs the claim `email_verified` to be **true**: false is refused for a
new account ("You need to verify your email with your provider before you
can log in") and for linking an existing one, and a missing claim is
refused unless `SSO_ALLOW_UNKNOWN_EMAIL_VERIFICATION` is on, which the
wiki says opens an account takeover together with `SSO_SIGNUPS_MATCH_EMAIL`.

authentik's default email scope (2026.8.4 and 2026.11.0) says
`"email_verified": False` for everybody (`blueprints/system/providers-oauth2.yaml`, `scope-email`),
so with it every first sign-in would be refused, and no Vaultwarden setting
fixes that safely: the claim is not missing, it is false. The provider
therefore has an email scope of its own (`MainBus: OpenID 'email'
(Vaultwarden)`), which says `true` only for what authentik really knows. It
does not verify addresses by mail, so what it knows is who can set one,
and authentik decides that per person, not only for the tenant. Its user
settings flow reads the attribute `goauthentik.io/user/can-change-email`
from `user.group_attributes(http_request)`, which merges the brand's
attributes, those of every group the user is in and the user's own (the
user's wins over a group's, a group's over the brand's), and falls back to
the system setting "users can change their email"
(`default_user_change_email`, **off by default**; a field of
`authentik/admin/models.py`, `SystemSettings`, since authentik 2026.11
removed multi-tenancy, the tenant's up to 2026.8) only where none of them
sets the attribute (`blueprints/default/flow-default-user-settings-flow.yaml`,
`authentik/core/models.py`, authentik 2026.11.0). The scope mapping reads it
the same way, request included (the request brings the brand's
attributes), through `authentik.admin.utils.get_system_settings()` as the
2026.11 flow does (only on an `ImportError`, on 2026.8,
it reads the tenant's, so the same mapping is right on both sides of an
upgrade; the imports sit inside the mapping's `try`, so a failed import
fails closed instead of dropping the claim, which would refuse every single
sign-on sign-in, returning accounts included), and says `true` only for an active internal user with an
address for whom that permission is off: then only an administrator of
authentik (the operator, and a customer admin for the users it created,
ADR-0024) ever set the address. If the permission is on for the person at
any of those places, or cannot be read, the claim is false: no new account
links and none is created for that person, and the accounts already linked
go on signing in, because the link is the subject, not the address.
The system setting alone would not do: a customer administrator who can
change groups can set the attribute on a group while the system setting stays
off, and the members of that group could then change their address.
`tests/customer_layer/test_vaultwarden_email.py` runs the expression against
fake users, with the attribute on the user, on a group and on the brand, the
system setting off and on, a failing read and a module that cannot be
imported; `mainbus test` pins the attribute and the call;
`tests/customer_layer/authentik_upgrade_live.py` evaluates it through
authentik's own userinfo code on 2026.11.0, on a fresh database and on one
upgraded from 2026.8.7, where the `sub` the account is linked to stays the
same.

**Why one person cannot take another's account by changing an address.**

1. An account is found by `{issuer}/{sub}`, and `sub` is authentik's hashed
   user ID for this application (`hashed_user_id`): it does not change with
   the address, and it is not the address.
2. A person who can change their own address in authentik (the
   permission above, wherever it is set: on them, on a group of theirs, on the
   brand, or the tenant setting where nothing sets it) gets `email_verified`
   false, so an address they set neither creates an account nor links to one;
   only addresses that nobody but an administrator of authentik could set are
   asserted.
3. `SSO_SIGNUPS_MATCH_EMAIL=false`: an address never attaches a sign-in to
   an account that already has a master password, so an address set to
   someone else's gets nothing (`Existing non SSO user with same email`), and
   to an account already linked to another person it gets a refusal
   (`Existing SSO user with same email`).

What is left: an administrator of authentik (who can already
create users, ADR-0024) who gives a new user the address of a person who
has not signed in yet takes that person's place on first sign-in (the stub
account of an invitation, or a new account). That account has no master
password yet, so nothing protects it: the impostor sets the master password
and receives whatever waits for the address, a pending organisation
invitation first, and the organisation's items once an owner confirms the
member. Organisation owners therefore check the member's **fingerprint
phrase** with the person (out of band) before they confirm. The person
is told "Existing SSO user with same email" and goes to the operator. This
is the same trust the VPN portal places in authentik's addresses
([wg-portal](../wg-portal/README.md)), and both depend on the
same permission: it is authentik's default and the repository does not pin it
(the tenant settings Job sets three other settings, [authentik
README](../authentik/README.md), "Tenant settings"), and the attribute on a
group or a user is set by whoever can edit them, which nothing watches. For
Vaultwarden that fails closed (the claim turns false); wg-portal's
identifier does not.

### What it changes for people

- **First sign-in.** A person in one of the three groups opens
  `https://pass.<domain>` (or a Bitwarden client with that server URL), enters
  their address, chooses the button "Sign in with MainBus", signs in at authentik
  (its password, its MFA) and comes back. Vaultwarden creates the account
  (address lowercased, name from `preferred_username`) and the client asks
  for a **master password**: the vault's encryption key, which nobody can
  recover (`/accounts/set-password`). After that, a sign-in is authentik, and
  unlocking the vault is the master password, as before. Vaultwarden's own
  two-factor methods still apply to a person who set one up
  (`twofactor_auth` runs in `sso_login`).
- **What the sign-in page offers.** With single sign-on on, the stylesheet
  Vaultwarden serves hides the "Continue" button, and with `SSO_ONLY` also
  the "or" and the "Other" menu that held the master password sign-in, so
  the page shows the address field and the sign-in button
  (`src/static/templates/scss/vaultwarden.scss.hbs`, `src/api/web.rs`). The button reads
  "Sign in with MainBus" ("Branding"). The server refuses the password grant
  whatever a client shows. Registration is hidden and stays off
  (`SIGNUPS_ALLOWED=false`).
- **Invitations.** Not needed: authentik decides who may sign in, and the
  account appears at the first sign-in (`SSO_SIGNUPS_ALLOWED=true`). An
  invitation from the admin panel is still valid and is still mailed (with
  mail on, `src/api/admin.rs`, `invite_user`), but its link leads to the
  single sign-on page, not to a registration form, and the address is
  linked at the first sign-in like any other. Organisation owners still
  invite members by address (`INVITATIONS_ALLOWED=true`); the member
  signs in through authentik and joins.
- **Existing accounts with a master password.** On an installation that turns
  single sign-on only on, sign-in by password stops
  working: Vaultwarden refuses the password grant and a
  refresh of a password session ("SSO is now required, Login again"), so
  every client is signed out once. Their accounts are not linked
  (`SSO_SIGNUPS_MATCH_EMAIL=false`): the operator opens a window once
  ("Accounts that already exist", below).
- **Bitwarden clients** (browser extension, desktop, mobile, CLI): server
  URL `https://pass.<domain>`, the VPN up, and the platform CA's root
  trusted on the device, since the sign-in runs in the system browser at
  `https://auth.<domain>` and the client talks to `https://pass.<domain>`
  (https://docs.hardstaq.com/mainbus/verify-installation.html, section 6, item 4, installs the root by hand). The
  browser extension returns through the server's own
  `sso-connector.html`, the desktop and mobile apps through
  `bitwarden://sso-callback` (on Linux the browser has to hand the link
  to the app, see the wiki's "Desktop Client"), the CLI through a
  `http://localhost:8065` to `8070` callback (`bw login --sso`; the CLI
  must be 2026.x, "Operating"). Try the clients your people use before you
  roll them out.
- **Offline.** The clients keep an encrypted copy of the vault on the
  device and unlock it with the master password without the server, as
  Bitwarden's clients do; sign-in, sync and a new device need Vaultwarden,
  and Vaultwarden needs authentik for them ("When authentik is down").
- **API keys.** A person can create a personal API key in the web vault
  (Account settings, Security, View API key; it asks for the master
  password), and an organisation has one of its own. `SSO_ONLY` refuses only
  the password grant: `client_credentials`, which `bw login --apikey` uses, is
  not gated (`src/api/identity.rs`), so an API key remains a sign-in under
  `SSO_ONLY`, while authentik is down and after the person is deactivated in
  authentik. It bypasses authentik's MFA and Vaultwarden's own two-factor
  ("API key logins bypass 2FA", `user_api_key_login`), and with the master
  password the holder reads and syncs the vault as before. A disabled
  Vaultwarden account is refused ("This user has been disabled (API key
  login)"). Nothing in MainBus switches personal API keys off.
- **Offboarding.** Removing a person from the three groups stops **new**
  sign-ins at authentik. In authentik 2026.8.4 the refresh grant checks that
  the token exists, has not expired or been revoked and that the scopes asked
  for were granted (`authentik/providers/oauth2/token/refresh_token.py`),
  with no policy or group check, so a person
  removed from a group keeps the session they have until its refresh token
  ends. **Deactivating the user in authentik
  deletes all their tokens** (`authentik/providers/oauth2/signals.py`,
  `user_deactivated`), so the next refresh fails and the session ends within
  the access token's hour. **That does not end their access**: a personal API
  key still logs in without authentik. So the same day, at `/admin`,
  **Users**, **Disable** the person's Vaultwarden account: that is the step
  that ends access, not an optional second one, and it is done by hand (the
  leavers job does not reach Vaultwarden). If the leaver was an
  owner of an organisation, rotate the organisation's API key as well (it is
  the organisation's, not theirs). What a leaver already copied or still has
  cached on a device stays: rotate the passwords they could see.

### Sessions and lifetimes

With `SSO_AUTH_ONLY_NOT_SESSION=false`, Vaultwarden hands the clients tokens
that wrap authentik's (`src/sso.rs`): the session lasts as long as
authentik's refresh token, which `offline_access` makes authentik issue
(30 days, renewed on every refresh, so a person who opens the vault within 30
days stays signed in), and a client refreshes the access token (one hour)
when it is within 5 minutes of expiring. A refresh calls authentik through
Vaultwarden. Without `offline_access` there is no refresh token and the
session ends with the access token. authentik's refresh token is opaque,
not a JWT, so Vaultwarden uses its own 30 day default for the session's
end where it cannot read one (`DEFAULT_REFRESH_VALIDITY`, `src/auth.rs`).
The alternative, `SSO_AUTH_ONLY_NOT_SESSION=true`, uses authentik only to
sign in and keeps Vaultwarden's own session (access 2 hours, refresh idle 7
days, extended by use): a session then survives an authentik outage but a
deactivated user keeps theirs until it idles out. Not chosen: authentik is
where access is decided here.

### When authentik is down

Vaultwarden starts, passes its probes and serves everyone's vault and the
admin panel (`/alive` and the `/admin` login answer 200). A sign-in, a new
device and a refresh fail with
"Failed to discover OpenID provider" (HTTP 503 since 1.38.0, 400 before). A
refresh that fails this way does not end the session: 1.37 answered it as a
rejected session, on which the clients sign out.
authentik itself is
replicated (two servers, two workers, ADR-0032) and the first break-glass
below needs no authentik.

### Break-glass

- **The admin panel** (`/admin`, the token in Secret `vaultwarden-admin`)
  works without authentik and with `SSO_ONLY` on: the admin token is the
  only thing it checks. It
  invites, disables and deletes users and shows diagnostics. It cannot sign
  in as anyone and it cannot read a vault: the vault is encrypted with the
  person's master password.
- **Not every login needs authentik, even with `SSO_ONLY` on.** API keys
  are a sign-in that stays (above, "What it changes for people"): they work
  while authentik is down or lost, they bypass its MFA, and they end only
  when the Vaultwarden account is disabled at `/admin`. The master
  password can still be guessed online as well: `POST
  /api/two-factor/send-email-login` is unauthenticated, is not gated by
  `SSO_ONLY`, is on here because SMTP is configured (`_enable_email_2fa` is
  automatic), counts in the login bucket and checks the master password hash
  it is given, answering "Username or password is incorrect" for a wrong one
  (`src/api/core/two_factor/email.rs`). So the login rate limits ("Rate
  limits", above) still bound guessing a master password and stay as they are.
- **If authentik is down for long or lost**, two ways back to the master
  password sign-in, both for the operator, and a third that is not one:
  1. **In the code, the supported one.** Set `SSO_ONLY` to `"false"` in
     [deployment.yaml](deployment.yaml) on the code the installation follows
     (its `code.ref`, [layouts/README.md](../../layouts/README.md), "How an
     environment applies one"), and let Flux apply it:
     `flux reconcile kustomization vaultwarden -n flux-system --with-source`.
     It applies while authentik is down because `vaultwarden` does not
     depend on authentik in Flux ([layouts/base/vaultwarden.yaml](../../layouts/base/vaultwarden.yaml)).
     The pod restarts (about 40 s). Every account, created by single
     sign-on or before, has a master password, so people sign in by address
     and master password. Set it back when authentik is back. It is a
     change of the product's code, reviewed as one, and it holds for every
     installation that follows that code: there is no per-environment switch.
  2. **For one installation, without a push: suspend Flux and set the
     variable on the Deployment.** The setting lives in the Deployment, so it
     survives restarts (the pod is replaced once, about 40 s):

     ```sh
     flux suspend kustomization vaultwarden -n flux-system
     kubectl -n mainbus-vaultwarden set env deployment/vaultwarden SSO_ONLY=false
     ```

     The way back, when authentik is back: set Git's value again (so that
     Flux finds the same value and nothing to fight over), then let Flux own
     the Deployment again:

     ```sh
     kubectl -n mainbus-vaultwarden set env deployment/vaultwarden SSO_ONLY=true
     flux resume kustomization vaultwarden -n flux-system
     flux reconcile kustomization vaultwarden -n flux-system --with-source
     ```

     While it is suspended Flux applies no other change to `vaultwarden`.
     Do not run `mainbus up` meanwhile: it may resume the Kustomization.
     Rehearse this on a non-production installation before you need it.
  3. **The panel's switch is not a break-glass for people.** At `/admin`,
     **Settings**, "OpenID Connect SSO settings", clearing **Only SSO login**
     saves with an error ("Unable to save config": the file system is
     read-only on purpose, below) but Vaultwarden has applied the change in
     memory, and the server then accepts the password grant. It does **not**
     bring the password sign-in back to the web
     vault: `update_config` replaces the in-memory settings, fails to write the
     file and returns early, before `invalidate_css_cache()`
     (`src/config.rs`, 1486 to 1499), and `src/api/web.rs` keeps
     `/css/vaultwarden.css` cached for the life of the process, so the
     stylesheet rendered under `SSO_ONLY` goes on hiding "or" and "Other", the
     only way to the master password on the page. Restarting the pod to clear
     the cache discards the change
     in memory as well. It works only for a client that does not use the
     server's stylesheet (the CLI's `bw login` with an address and the master
     password): do not offer it
     to people, and use way 1 or 2.
- **If authentik is rebuilt** (a new database, a new domain, a new secret
  key), every `sub` or issuer changes and every link breaks: sign-in fails
  with "Existing SSO user with same email". Empty the links and open the window
  ("Accounts that already exist"): `TRUNCATE TABLE sso_users;` (the wiki's
  instruction for a changed provider; it does not touch the accounts). For one
  person (a rebuilt user, not a rebuilt authentik), the link can be removed
  without SQL: at `/admin`, **Users**, **Delete SSO Association** beside the
  account (it asks for the address; `DELETE /admin/users/<id>/sso`,
  `src/api/admin.rs`); the person then signs in once through single sign-on
  while the window is open.
  authentik's own break-glass is [authentik README](../authentik/README.md),
  "Break-glass".

### Accounts that already exist

An account with a master password is linked to its authentik user once, at
the person's first single sign-on, only while `SSO_SIGNUPS_MATCH_EMAIL` is
`"true"` (and authentik says their address is verified, above). The
operator opens that window deliberately:

1. Open it. At `/admin`, **Settings**, "OpenID Connect SSO settings", switch on **Allow
   email association** and save: the save fails ("Unable to save config",
   "Saved settings override the environment", below) but the setting applies
   in memory (it changes no stylesheet, unlike `SSO_ONLY`: "Break-glass"), and
   the next restart closes the window by itself, back to Git's `"false"`. Or set `SSO_SIGNUPS_MATCH_EMAIL` to `"true"` in
   `deployment.yaml` on the code the installation follows, which stays open
   until it is set back.
2. Tell each person with an account to sign in once through single sign-on
   (their authentik address must be the one of their Vaultwarden account).
3. Which accounts are linked:

   ```sh
   kubectl -n mainbus-db exec -it "$(kubectl -n mainbus-db get pod \
     -l cnpg.io/cluster=platform,cnpg.io/instanceRole=primary -o name)" -c postgres -- \
     psql -U postgres vaultwarden -c \
     'SELECT u.email, s.identifier IS NOT NULL AS linked FROM users u LEFT JOIN sso_users s ON s.user_uuid = u.uuid ORDER BY 1'
   ```
4. When everyone is linked, close it: restart the pod (the panel's way), or
   set the value back to `"false"` in the code.

The window is an exposure: while it is open, whoever authentik says owns an
address that matches an unlinked account is linked to it. Keep it short.
An account whose person will not or cannot link is deleted at `/admin`,
**Users** (its vault goes with it: the person exports it first, while a
password sign-in still works, that is before the rollout).

### Trust and names

Vaultwarden's HTTP client (rustls, with the system's roots) calls
authentik's discovery, token and user-info endpoints itself, and
authentik's certificate comes from `mainbus-ca`, which the image does not
trust. It trusts it the way Forgejo, Grafana, Headlamp and wg-portal do
([authentik README](../authentik/README.md), "Trust"): cert-manager puts
the issuing CA into every certificate Secret as `ca.crt`, so the pod's own
Ingress certificate `vaultwarden-tls` holds `mainbus-ca` in this namespace,
and the pod mounts only that key at `/etc/mainbus-ca`. For that the Secret
must exist before the pod: the Certificate is declared in
[certificate/](certificate), applied by the Flux Kustomization
`vaultwarden-certificate`, not made by cert-manager from an
annotation on the Ingress (the same name, Secret and spec, so on an
installation that had the annotation Flux takes the Certificate over and
nothing is reissued).

`SSL_CERT_DIR=/etc/ssl/certs:/etc/mainbus-ca` adds the CA to the public
roots. `SSL_CERT_FILE` pointing at the CA alone would replace
the public roots; with neither, a sign-in fails with "Failed to discover
OpenID provider: Request failed".

`auth.<domain>` resolves from pods: CoreDNS answers every platform host with
`traefik-vpn`'s address, and Traefik's `vpn` entrypoint admits only the
pods that call authentik. Vaultwarden's pod is one of them: a rule in
[platform/traefik/networkpolicy.yaml](../traefik/networkpolicy.yaml) names
`mainbus-vaultwarden` and the label `app.kubernetes.io/name: vaultwarden`.
Without that rule the discovery request would hang.

### Secrets

The client secret is generated once (`generate: password`, 64 characters) and
declared twice, the repository's pattern for a shared secret (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets):
`authentik-client-vaultwarden` in `mainbus-authentik`
(read by the authentik worker as `MAINBUS_VAULTWARDEN_CLIENT_SECRET`
into the blueprint, never in the file) and `vaultwarden-sso` in
`mainbus-vaultwarden` (a `template` of the first, read as `SSO_CLIENT_SECRET`
through `secretKeyRef`). Never in Git in clear (each is a SOPS file),
never on a command line, and Vaultwarden does not log it (the setting is
`Pass`, masked on the admin page; `SSO_DEBUG_TOKENS` stays off). A file of its
own, not a new key of `vaultwarden-config`: that file exists on a running
installation and `mainbus secrets-init` never touches an existing file, so
a new key in it would never appear and the pod would not start.

**Rotating the client secret.** Both files change together, because both
sides read the value from the environment at start. Delete
`authentik-client-vaultwarden.sops.yaml` and `vaultwarden-sso.sops.yaml`
(`clusters/<env>/secrets/authentik/` and `.../vaultwarden/`), run
`bin/mainbus secrets-init -e <env>` (a new value in both), commit and push in
the environment repository, and wait for Flux to apply them. Then restart
both readers, since neither notices a changed Secret: `kubectl -n
mainbus-authentik rollout restart deployment/authentik-worker` (the blueprint
takes the secret into the provider when the worker applies it) and
`kubectl -n mainbus-vaultwarden rollout restart deployment/vaultwarden`.
Sign-ins fail from the moment one side has the new value and the other does
not, so do both at once.

### Saved settings override the environment

Settings saved at `/admin` go to `config.json` and override the environment
from then on, silently, and that includes every `SSO_*` setting on the
page. `CONFIG_FILE=/etc/vaultwarden/config.json` is a path on the read-only
root file system, so a save fails (above): Git stays the
source of truth. The settings page still shows the environment's values,
`SSO_CLIENT_SECRET` masked. A change saved by mistake lives in memory until
the pod restarts (`kubectl -n mainbus-vaultwarden rollout restart
deployment/vaultwarden`), which is also the way back to Git's settings.

### Rolling it out

Adding single sign-on to an installation that is already up without it. The
order matters; the secrets come
first.

1. **Generate the two new Secrets** (from the code checkout, with the new
   code): `bin/mainbus secrets-init -e <env>`. It creates only the two new
   files, together, and lists them; it never touches an existing file:
   `clusters/<env>/secrets/authentik/authentik-client-vaultwarden.sops.yaml`
   and `clusters/<env>/secrets/vaultwarden/vaultwarden-sso.sops.yaml`.
2. **Commit and push them in the environment repository** (`git -C "$DATA"
   add clusters/<env>/secrets && git -C "$DATA" commit && git -C "$DATA"
   push`). Flux applies them with the Kustomizations it already has. Check:
   `kubectl -n mainbus-authentik get secret authentik-client-vaultwarden` and
   `kubectl -n mainbus-vaultwarden get secret vaultwarden-sso`.
3. **Then the code**: point the environment's `code.ref` at the commit with
   this change and run `mainbus up -e <env>`, which publishes it in
   `mainbus-environment` for the GitRepository `mainbus` to follow
   ([layouts/README.md](../../layouts/README.md), "How an environment applies
   one"); where `ref` is a branch, pushing to it is enough. No new Flux variable: `authentik_host` and
   `vaultwarden_host` are already in `mainbus-environment`, so the ConfigMap
   needs no refresh first.
4. What the apply does: authentik's worker restarts one pod at a time (a new
   environment variable) and applies the blueprint, which creates the
   provider, the application, the e-mail scope and the policy within a minute
   or two; Traefik's policy admits Vaultwarden's pod; `vaultwarden-certificate`
   takes over the existing Certificate; Vaultwarden restarts
   (`strategy: Recreate`, about 40 s down) and every client is signed out. Check
   the provider before telling people: `curl -s
   https://auth.<domain>/application/o/vaultwarden/.well-known/openid-configuration`
   (over the VPN) answers 200 with `"issuer"` ending in `/application/o/vaultwarden/`.
5. **Existing accounts:** "Accounts that already exist".

If the code goes first: `authentik-secrets` and `vaultwarden-secrets`
health-check the new Secrets, so they are not Ready; `vaultwarden` waits for
`vaultwarden-secrets` and does not apply, which leaves the old pod serving
(the reason for those health checks); but `authentik` waits for
`authentik-secrets`, so nothing downstream of authentik applies, and the
worker, if the HelmRelease runs anyway, starts a pod that cannot find
`authentik-client-vaultwarden` (`CreateContainerConfigError`) until the
Secret exists. Nothing is lost, but the installation is stuck until step 2.

### Checking a new version

Before a change of Vaultwarden's version or of these settings, start the
pinned image offline, read-only and as UID 1000, on a throwaway data directory
with the variables above, a private CA and an issuer that serves only a
discovery document. What it should show:

- the pod starts and `/alive` answers; `/api/config` and the stylesheet show
  single sign-on on;
- `POST /identity/connect/token` with the password grant
  answers "SSO sign-in is required";
- `GET /identity/connect/authorize` fetches
  the discovery document over TLS and redirects (307) to the issuer's
  authorization endpoint with the callback `https://<host>/identity/connect/oidc-signin`
  and the scopes `email profile offline_access`;
- with the issuer stopped the pod still starts, `/alive` and the admin login
  answer 200 and the authorize call answers 400;
- the admin login works with `SSO_ONLY` on; a
  save at `/admin/config` answers 400 "Unable to save config" and takes
  effect in memory.

That does not cover a sign-in against authentik or a Bitwarden client: try
both on a non-production installation.

## Branding

The sign-in page says "Sign in with MainBus" and carries the hardstaq mark with
the word MainBus, by Vaultwarden's own documented hook for a user stylesheet
(`scss/user.vaultwarden.scss.hbs` in `TEMPLATES_FOLDER`, since 1.33.0). The
file is MainBus's own CSS; nothing of the web vault, of Vaultwarden's
templates or of its image is changed or copied, so this is configuration and not a
modification of GPL or AGPL code (https://docs.hardstaq.com/mainbus/licences.html#the-rule-that-follows).
The stylesheet and the two lockups it embeds are in
[branding/](branding/README.md), which names the brand kit file each came from.

| What | How |
|---|---|
| The button | "Use single sign-on" reads "Sign in with MainBus": one rule shrinks the stock text, another draws the new text after it, both on the same element (`button.vw-sso-login > span > span > div`); its stock icon is hidden |
| The logo on the sign-in page | the stock inline logo of the page header is hidden and a box with the lockup drawn in its place, for the light and the dark theme |
| The logo on the loading screen | the file-based logo of the web vault's styles (`img.new-logo-themed`) replaced, for the light and the dark theme |
| Invitations | `INVITATION_ORG_NAME: MainBus`, the name an invitation from the admin panel says (default "Vaultwarden") |

**What stays.** The footer ("Vaultwarden Web", the version, and the sentence
that this is a modified Bitwarden web vault that is not associated with the
Bitwarden project): not ours to remove, and the product is called Vaultwarden
everywhere it is named. The tab title "Vaultwarden Web", the title "Log in",
the favicons and the page's illustration of a safe, the logo inside the vault
after sign-in, the admin page and the mails (their texts are templates, which
would be modified AGPL files), and the Bitwarden client apps' own login screens
stay as they are. The label is English whatever the browser's language.

**Mounted as a directory, optional.** The ConfigMap `vaultwarden-branding-<hash>`
has one key, `user.vaultwarden.scss.hbs`, and is mounted read-only at
`/etc/mainbus-branding/scss`, the folder `TEMPLATES_FOLDER` names. Not under
`/etc/vaultwarden`: a test refuses any mount there, to protect `CONFIG_FILE`. The
volume is `optional: true`, so a missing ConfigMap leaves an empty directory
and Vaultwarden starts with its stock stylesheet. The name carries a hash, so a
change rolls the pod (Vaultwarden reads the file at start and keeps the CSS it
rendered until then; `RELOAD_TEMPLATES` is for development and stays off).

**What can stop the server, and what cannot.** Vaultwarden compiles every
template in the folder at start, and a Handlebars parse error there stops it:
`register_templates_directory(..).unwrap()` in `src/config.rs` panics, the
process exits with 12, and with one replica and `SSO_ONLY` nobody reaches the
vault. Handlebars reads `{{` as the start of an expression anywhere in the file,
comments included, so a stray `{{` in a comment and an
unclosed `{{#if` each end in `Result::unwrap() on an Err value:
TemplateError`. Two other mistakes do not: an expression that renders badly
(`{{no_such_value}}`) or an SCSS error (a missing `}`) makes Vaultwarden warn
and serve its stock stylesheet instead, so the stock label comes back and
nothing breaks. `mainbus test` therefore refuses, in the file, any `{{` (and
any `${`, which Flux would substitute), any non-ASCII character and unbalanced
braces; it reads the rules and refuses a stylesheet that is not exactly nine
allowed flat rules (the stock icon and text of this one button, its new label,
the two loading-screen logos, the stock logo of the page header and the drawn
one, each with its listed declarations): any other declaration, selector,
nested rule or @-rule fails, so nothing can hide, shrink, move or blank a
sign-in control, whichever property does it; and it
decodes both lockups and compares them with the SVG files. That is a check of
the text. The start itself is checked by hand with the exact file before a push
([branding/README.md](branding/README.md)); it cannot run in the suite.

**If the web vault's page changes.** The rules match the classes and elements
of the bundled web vault (`vw-sso-login`, `bit-landing-header`, `new-logo-themed`).
After an upgrade that changes them, a rule that no longer matches does nothing:
the stock logo or the stock label shows. The one exception is the page
header: if the logo's element stays but its markup changes, the stock logo
stays hidden and the box may show nothing. Re-check the sign-in page in the
light and the dark theme at every Vaultwarden upgrade, as the pin of the
SSO settings is.

**Restart.** One restart of the pod when Flux applies it (strategy Recreate):
the password manager is down for the pod's start, and open clients reconnect.

**Rolling it back.** A `git revert` takes the volume, the mount, the
variables and the ConfigMap away and leaves nothing behind: the stylesheet is not
on the data volume.

**Checking it.** Start the pinned image with the exact file and look at
`/css/vaultwarden.css`, at the sign-in page in the light and the dark theme,
also at the width of a phone, and at the loading screen in both themes.

## Backups

Both halves are needed, and both are backed up to the backup store
(ADR-0031, https://docs.hardstaq.com/mainbus/backups.html). `mainbus
restore` brings both back, and restarts authentik after the database restore so
that people can sign in again.

- **The platform database**, database `vaultwarden`: users, the encrypted vault entries,
  organisations, collections. With the platform database's WAL archiving and daily base
  backups (platform/db/README.md, "Backups").
- **PVC `vaultwarden-data`**: attachments and Sends files (encrypted, but
  only here), and `rsa_key.pem`, the key that signs every login and refresh
  token and every invitation link. A restore without that key keeps the
  vaults but logs every client out and voids pending invitations. Restore it
  with the database, from the same point in time. Longhorn backs the volume
  up daily and weekly (its group `backup`,
  platform/longhorn/README.md).

Rehearse a restore, with a sign-in and an unlocked vault at the end, before
people depend on it (ADR-0007).

## Operating

```sh
kubectl -n mainbus-vaultwarden get deploy,pod,svc,ingress,pvc
kubectl -n mainbus-vaultwarden logs deploy/vaultwarden
kubectl -n mainbus-vaultwarden rollout restart deployment/vaultwarden   # after a Secret change
curl -s https://pass.<domain>/alive
```

The Bitwarden clients need the server URL
`https://pass.<domain>` (self-hosted), the VPN, and must trust
`mainbus-ca`, and sign in through authentik ("Sign-in through authentik").
The `bw` CLI must be 2026.x: 1.37.4 removed the endpoint older
versions log in with.

## Limits

- **No per-environment switch** for `SSO_ONLY`: the break-glass is a change of
  the code, or
  Flux suspended and the variable set on the Deployment ("Break-glass").
- **API keys under `SSO_ONLY`** remain a sign-in that bypasses
  authentik's MFA; Vaultwarden has no setting that switches them off.
  Disabling the account is the control.
- **Users changing their address in authentik**: the system setting is off
  by authentik's default, but the attribute `goauthentik.io/user/can-change-email`
  on a brand, a group or a user overrides it, and neither is pinned or
  watched by MainBus ([authentik README](../authentik/README.md), "Tenant
  settings"): the e-mail claim fails closed, wg-portal's identifier does not.
- **The environment's age key.** If you keep a copy of it in Vaultwarden
  (https://docs.hardstaq.com/mainbus/secrets.html), keep another one elsewhere:
  restoring Vaultwarden needs that key, and a sign-in needs authentik.
- **Outbound connections** are off by configuration, not by a network policy
  ("Outbound connections").

## Dashboard

[vaultwarden.json](../monitoring-metrics/dashboards/vaultwarden.json) in Grafana's folder MainBus. Vaultwarden has no metrics, so: requests, 5xx and latency from Traefik's service `mainbus-vaultwarden-vaultwarden-http`, failed sign-ins counted from its log lines "Username or password is incorrect" (Vaultwarden's wording), its volume from the kubelet, the rest from kube-state-metrics and cAdvisor.

Like every component dashboard it opens on the last hour and has the same skeleton: pods running and not ready, restarts and OOM kills, per container the busiest pod's CPU and memory against request and limit, CPU throttling, and its logs from Loki, error lines first. Written by `scripts/dashboard-components.py` (`mainbus test` fails when the JSON is not its output); how the MainBus dashboards are built and kept cheap: [monitoring-metrics/README.md](../monitoring-metrics/README.md), "Dashboards".
