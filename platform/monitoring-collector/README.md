# Grafana Alloy: the collector, and what it redacts

Alloy runs on every node (ADR-0012) and ships metrics to Prometheus and logs
to Loki. This page is about the logs, and about one thing the collector does
to them: **a credential that reaches a log line is replaced by `<redacted>`
before the line leaves the node.** The pipeline is `config.alloy`; the rules
are in its `loki.process "redact"`.

| | |
|---|---|
| What | Alloy v1.22.0 (the release file's `monitoring.alloy`), chart `alloy` 1.16.0, one pod per node |
| Where | `DaemonSet/alloy` in `mainbus-monitoring`; the configuration is the ConfigMap `alloy-config`, generated from `config.alloy` by `kustomization.yaml`, and Alloy's config reloader picks a change up without a restart |
| Pod logs | `loki.source.file` reads the node's `/var/log/pods`, `loki.process "pod_logs"` parses the CRI format and moves the pod name into structured metadata |
| The journal | `loki.source.journal` reads `/var/log/journal` (rke2-server, containerd, the kernel, sshd) with the labels `job="node/journal"`, `node`, `unit` and `level` |
| Redaction | both end in `loki.process "redact"`, which forwards to `loki.write "monitoring"`: the only way to Loki |
| Certificates | `prometheus.exporter.blackbox` "rke2" and "ingress": TLS handshakes that read certificate expiry dates ("Certificates" below) |
| Tests | the suite `collector` (`tests/collector/`), on the pinned Alloy of the release file |

## Dashboard

The "Alloy" dashboard ([`alloy.json`](../monitoring-metrics/dashboards/alloy.json),
[platform/monitoring-metrics](../monitoring-metrics/README.md), "Component
dashboards") shows what the collector sends: samples written to Prometheus,
lines written to Loki, its components' health.

## Why

Loki has one tenant and no authentication, and Grafana reads it for everybody
who may open it. authentik logs every request path with its query string at
info level, and the password recovery link carries a flow token that opens
the account for up to 30 minutes: whoever could read that value in the logs
could take the account over. The same kind of value reaches the logs
from other components (an OAuth code in a callback URL, a typed name that is a
password, the text of a query that somebody pasted a token into), and Explore
is open to a customer's developers. So the values are removed on the way
in: what Loki never receives nobody can read in Grafana, however they ask.

The components keep logging what they log. Raising their log levels would
lose the request audit (authentik at warning drops every request line and
"Created Event"), Forgejo cannot strip a query from its router log, and
Vaultwarden at warn would lose its request log; none is cheap enough.

## What a reader sees

The line, with the value replaced and nothing else changed (the key stays, a
JSON line is still JSON, the other fields are intact):

```
in:  {"event": "/if/flow/default-recovery-flow/?flow_token=FAKEFLOW0123&next=%2F", "status": 200, ...}
out: {"event": "/if/flow/default-recovery-flow/?flow_token=<redacted>&next=%2F", "status": 200, ...}
```

The stream labels and the structured metadata are as they were without the
redaction. A search for `flow_token` still finds the line (that is why the
line stays); a search for the value finds nothing. No hash replaces the value:
a hash of a code, a typed password or any short value is guessable offline, and
nothing needs to compare values across lines (authentik's lines carry
`request_id`, Loki's `query_hash`).

## The rules

Each rule is a group of `stage.match` blocks (one per literal guard) in
`config.alloy`, under a comment `// rule: <name>`. First the specific rules, one
component's shape in its namespace (the e-mail body and the typed names first,
so that the generic rules do not half-redact them), then the generic rules, for
every pod and the journal, then one drop.

| Rule | Scope | What it protects |
|---|---|---|
| `authentik_email_body` (S1) | `mainbus-authentik` | the whole `body` of an `email_sent` event: the recovery e-mail with its link; replaced as a whole, in JSON and in JSON inside JSON |
| `authentik_identifier` (S2) | `mainbus-authentik` | `username`, `email`, `for_user` and `identifier` in `login_failed`, `invalid_identifier` and "Updated score" lines: people type passwords in the name box |
| `forgejo_failed_login` (S3) | `mainbus-forgejo` | the name in "Failed authentication attempt for NAME from IP" and in `[uid: 0, name: NAME]` |
| `loki_query_text` (S4) | `mainbus-monitoring`, container `loki` | the text of `query="..."` (metrics.go) and of `?query=...` in the request URI that Loki logs at warn for a query that times out (`caller=logging.go`, status 504, the LogQL percent encoded: the pasted text, a token in it included); `query_hash`, the status, the times and the rest stay |
| `vaultwarden_sso_state`, `vaultwarden_send` (S5) | `mainbus-vaultwarden` | the OIDC state in "Failed to decode STATE using base64"; the secret in a Send's path (`/api/sends/access/ID`, the file's id) |
| `postgres_values` (S6) | `mainbus-db` | the `query` (the INSERT or UPDATE with its literal values: authentik binds on the client), `detail` (`Key (key)=(VALUE) already exists`, `Failing row contains (...)`), `internal_query` and `context` (the data row of a `COPY`) fields of every PostgreSQL record of the platform database, **whatever the table or the error**: every database in it (authentik, Forgejo, Grafana, Vaultwarden, wg-portal) holds credentials or personal data, and a list of tables always lags behind an upgrade. The `message` (it names the constraint), the SQLSTATE, the database and user and the rest of the record stay, except the value of a message that quotes one: `invalid input syntax for type uuid: "VALUE"` and `invalid input value for enum ...: "VALUE"` lose the quoted value only. What an operator loses is in "What the redaction costs an operator" below |
| `authentik_token_warnings` (S7) | `mainbus-authentik` | `token=`, `"token": "..."` and `code=` in the warnings about a refused token or code (whatever its length: R2's bare `token` wants 16 characters); the key in `/recovery/use-token/KEY/`, the break-glass link of `ak create_recovery_key` (authentik deletes the key on first use, but the line stays) |
| `authentik_path_token` (S8) | `mainbus-authentik` | a token as a path segment of a request line: the RAC connection token (`/if/rac/TOKEN/`, `/ws/rac/TOKEN/`, the routes of authentik's own source), and, for any other route, a segment of 32 or more letters and digits between slashes (authentik's keys are letters and digits only, 60 by default). Slugs and UUIDs have hyphens, static files dots: none matches |
| `forgejo_invite_path` (S9) | `mainbus-forgejo` | the token of `/org/invite/TOKEN`, the one Forgejo route (v15.0.10, `routers/web/web.go`) with a credential in its path. Forgejo has no bounded long-segment rule: commit SHAs, LFS object ids and avatar hashes are 32 to 64 hexadecimal characters in ordinary paths |
| `query_param` (R1) | every pod, the journal | a named credential in a query string or a form: `flow_token`, `itoken`, anything with token, secret, password, api key, signature or credential in the name, `code`, `state`, `nonce`, `key`, `sid`, `session`, `otp`, `invite`, `assertion`, `SAMLResponse`; also percent encoded (`%3Fflow_token%3D...%26`), double and triple encoded, `&`, `&amp;`, inside `?query=` and `query%3D` (the flow executor URL in a `next=`), and as the first parameter of a `"query_string": "code=..."` field; the guards `sig%` and `key%` take the encoded names, and `_`, `-` and `.` inside a name may be written `%5F`, `%2D`, `%2E` (any case of the hex digits, also double encoded: Django and Go decode names), guard `api%5` for `api%5Fkey` |
| `structured` (R2) | the same | a name that **ends** in `token`, `secret`, `password`, `passwd` or `api_key` (`api-key`, `apikey`), with any prefix of letters, digits and `_ . -`: `"access_token": "..."`, `access_token=...`, `admin_token=...`, `session_token`, `db_password`, `webhook_secret`, the header `X-Api-Key: ...`, the escaped form `\"client_secret\":\"...\"`; the bare names `password`, `passwd`, `api_key`, `private_key`, `secret_key`, and a bare `secret` (`"secret": "..."` and `secret=...`, not `secret: ...`, not a value that starts with `{` or `[`); also camel cased (`accessToken`, `sessionToken`, `apiKey`) and in capitals (`"FLOW_TOKEN"`, `PASSWORD=`, `APIKey`, `Api_Key`, `X-API-Key`; the exact spellings are in item 8), also in a Python repr (`{'itoken': '...'}`, the closing quote stays); a value that **starts with a quote** is taken to its closing quote, whatever is inside (spaces, `,` `;` `}` `&`), with the backslash escapes of its form: plain (`"..."`, with `\"` and `\\` inside), JSON escaped once (`\"...\"`, with `\\\"` inside) and single quoted (`'...'`); an unquoted value stops at white space, `,`, `;`, `&`, `}` or a quote as before, and a quoted value with no closing quote (a line cut off) is read as an unquoted one; six characters at least, so `null` and `true` are left alone; a bare `token` (`"token": "..."`) at 16 or more. `secretName`, `token_ttl`, `token_type` and `max_tokens` do not end that way and stay |
| `bearer_basic` (R3) | the same | the credential of `Bearer` and `Basic`, and of an `Authorization` header with another scheme or none, in any case of the header name and the scheme (`AUTHORIZATION: BEARER ...`: HTTP header names and schemes are case insensitive; the guards have the capital forms) (the header name is followed by `"':=` and spaces only, so `rbac.authorization.k8s.io/v1` is left alone; `authorization: forbidden` and `Basic authentication` are redacted, listed as accepted) |
| `jwt` (R4) | the same | a JSON Web Token anywhere, expired or not |
| `cookie` (R5) | the same | the platform's session and CSRF cookies: authentik, Grafana, Forgejo, Headlamp, the MainBus UI, `sid` |
| `url_userinfo` (R6) | the same | the password in `https://user:PASSWORD@host/`, also JSON escaped (`https:\/\/user:PASSWORD@host`) and percent encoded as a whole, once or twice (`redirect_to=https%3A%2F%2Fgit%3APASSWORD%40github.com`; guards `%40` and `%2540`), the user of the encoded form holding an escape of its own (`alice%2540example.test`); and a **token as the whole userinfo**, no colon (`https://TOKEN@github.com/org/repo.git`, raw and encoded, 20 or more characters of `A-Za-z0-9._~-`: `git@` and `alice@` stay, a user name of 20 characters or more is redacted too) |
| `discord` (R7) | the same | a Discord webhook's secret |
| `age_sops` (R8) | the same | an age secret key, classic (`AGE-SECRET-KEY-1`) or post-quantum (`AGE-SECRET-KEY-PQ-1`); a SOPS encrypted value |
| `wg_private` (R9) | the same | a WireGuard private or preshared key (a public key has no such name and stays) |
| `sigv4` (R10) | the same | an AWS signature version 4 (64 hexadecimal characters) |
| `pem` (R11) | the same | the header line of a PEM private key |
| `explore_state` (R12) | the same | the **whole query string** of a URL whose path is Grafana's Explore (`/explore`, `/explore/...`), the Logs Drilldown app (`/a/grafana-lokiexplore-app...`) or any `/a/<plugin>/explore`; the path stays: `.../explore?<redacted>`. Not a list of parameters (`panes=`, `left=`, `right=`, `var-filters=`, `var-all-fields=`, `var-jsonFields=`..., which changes with Grafana's releases): whatever follows the `?` goes, raw (to the space or the quote that ends the URL, the `&` of the query string included), JSON escaped (`\u0026`, `\/`) and percent encoded (the URL in a parameter of another, `redirect_to=%2Fexplore%3F...`, also double encoded; there the next raw `&` ends it). In Grafana's `referer=`, in Traefik's request path and in a login redirect. Guard: the word `explore`. An ordinary dashboard URL (`/d/<uid>/<slug>?var-namespace=...`) keeps its text. The typed queries of a person in Explore, a token pasted into a filter included, are in no request log |
| `pg_key_detail` (R13) | the same | the value in a `Key (column)=(VALUE) already exists` sentence (also `is not present` and `is still referenced`) wherever it appears: S6 blanks the database's own records, this covers the same sentence in a client's error text (authentik's psycopg `IntegrityError`, Forgejo's). The guard is `Key (`; the column names, the table and the constraint stay |
| `drop_loki_noise` | `mainbus-monitoring`, container `loki` | the two lines that are dropped, for noise and not for a secret: see below |

A rule of the generic group can be wrong in the other direction. It redacts a
harmless value of a listed name: `?state=Running`, `?key=dashboard-uid`,
`?next_token=...` of a pagination (and `next_page_token` in JSON), `secret=loki-s3-credentials` of a flag or a mount line (a Secret's name where
R2 expects a value). The cost is a lost
detail in a debug line, never a lost line; the test lists these cases in a
group of their own (`accepted_over_redaction` in
`tests/collector/samples/redaction.json`) so that the cost is visible. R6 also
blanks the non-secret user and password of a URL in a document, and R4 any JWT.

### The only drops

Lines are redacted, never dropped, as a second line of defence: a drop keyed on
the same guard would hide exactly the lines an operator needs in an incident.
The only drops are for noise. While Loki's delete API is off (`deletion_mode:
disabled`, `platform/monitoring-logs`), Loki 3.7.8 writes two lines for every
sub-query of every search, which tell nobody anything: `error loading cache
generation numbers` at level error, and its warn twin, the gRPC answer
`method=/grpc.Compactor/GetCacheGenNumbers ... deletion is not available for
this tenant`. Left in, they can be 30% of the Loki container's lines. Each
drop is scoped to the Loki
container and comes last, after every rule; the twin is matched by its method
and its text together, so another refusal (a person calling the delete API)
stays visible. `kubectl logs loki-0` still shows both.

## What the redaction costs an operator

The line always stays; what an operator loses is the value, and a few fields
that cannot be told from a value. No hash replaces it, so two lines cannot be
matched by a value either (authentik's `request_id`, Loki's `query_hash` do
that job).

- **PostgreSQL (S6).** In every record of `mainbus-db` the `query`, `detail`,
  `internal_query` and `context` are `<redacted>`: the failed statement and
  the offending key (`Key (x)=(y)`) are gone, whichever table, and so is the text of a deadlock's `detail` (which processes wait for which). What stays is
  what tells an incident apart: the `message` (`duplicate key value violates
  unique constraint "x_key"`, `deadlock detected`, `canceling statement due to
  statement timeout`), the SQLSTATE, the database, the user, the application
  and the process, the time, and the CloudNativePG metrics and dashboards (they
  read no log field). The statement, when it is needed, is in
  `kubectl logs <pod> -n mainbus-db`, which only cluster administrators may
  run, or in the client's own log line (authentik names the request). Nothing
  of the platform logs slow statements (`log_min_duration_statement` is not set).
- **Loki's own query log (S4).** The text of a query is blanked; its hash,
  duration, range and status stay.
- **Request lines.** A parameter that is a credential loses its value, and a
  harmless one with a listed name too (`?state=Running`, `?key=dashboard-uid`:
  the `accepted_over_redaction` samples); an authentik path segment of 32 or
  more letters and digits loses the segment, not the route.
- **Explore and Logs Drilldown URLs.** A request log no longer shows what a
  person asked in Explore, only that they did, and where: the path stays, the
  whole query string goes (`/explore?<redacted>`, `.../logs?<redacted>`). The
  data source, the org id, the time range, the time zone and which service a
  person looked at in Logs Drilldown go with it: nobody could tell an
  innocent parameter of such a URL from a pasted token across Grafana's
  releases. The path of any service is read the same way: Forgejo's
  `/explore/repos?q=...` loses its search text too (`accepted_over_redaction`).
  A dashboard URL (`/d/<uid>/<slug>?var-...`) is untouched.
- **Names that end in token, secret, password or api key** (R2) lose the value
  in JSON and logfmt, a quoted value to its closing quote (the fields after it
  stay: `"password": "<redacted>", "status": 200`), and so does a bare `"secret": "..."` or `secret=...`: a
  Secret's name in such a key (`"secret": "logs-store"`) goes with it, while
  `secretName`, `secret_name` and `secret: {secretName: x}` stay.
- **A client's `Key (...)=(...)` sentence** (R13): the value goes, also when
  it is harmless (`Key (user_id)=(42) is not present`); the column, the table
  and the constraint stay.
- **A URL's user name** of 20 characters or more and no password
  (`https://svc-readonly-mirror-account@host`) looks like a token and is
  redacted; `git@` and `alice@` stay.

## How a rule is written

```alloy
// rule: my_rule
stage.match {
	selector = `{job=~".+"} |= "literal"`

	stage.replace {
		expression = `(?i)(?:\bkey=)([A-Za-z0-9]+)`
		replace    = "<redacted>"
	}
}
```

- **A guard.** A `stage.match` whose selector has at least one literal line
  filter (`|= "text"`). A substring test is the only cost of a line without a
  secret; the regular expression runs only on a line that passed it. No `|~`
  guard (an alternation measured four times slower), no rule on a label alone
  (every line would pay for the expression). The guard is case sensitive:
  `TOKEN=` does not pass a guard `"oken"`, although the expression itself is
  `(?i)`. Where the name is case insensitive (an HTTP header, a JSON key a
  component chooses: R2, R3) the capital forms are guards of their own
  (`"OKEN"`, `"EARER"`, `"UTHORIZATION"`...); where it is not (a query
  parameter: R1) they are not, see "What a regex cannot catch", item 8. A
  secret that has no stable literal needs a literal of its own, or is not a
  candidate.
- **One group, the value.** The expression has exactly one capturing group,
  the value; the key and the delimiter before it are in `(?:...)` and stay.
  The one exception is R2 (`structured`): its expressions have four groups,
  one per shape of the value (quoted `\"..\"`, `".."`, `'..'`, unquoted), as the
  alternatives of one expression, of which only one matches; a group that did
  not match is left alone, which the real Alloy proves in `tests/collector`.
  `stage.replace` replaces every match and every group, and with no group it
  does nothing, silently. The replacement is `"<redacted>"`.
- **RE2.** No lookahead, no lookbehind, no backreference. Written as a backtick
  string, so no backslash is doubled; one attribute per line.
- **A sample pair.** In `tests/collector/samples/redaction.json`, a line with a
  fake value (every fake value starts with `FAKE`, so a leak is greppable),
  its `expected` line and the `secrets` that must appear nowhere in the output;
  and in `must_pass` one line the rule must leave alone. Add the rule's name
  to the lists in `tests/render/validate.py` ("log gates: collector
  redaction"), which refuses a rule block without its `// rule:` comment, a
  rule without a guard, an expression with more or fewer than one group (R2: four), a
  replacement other than `<redacted>`, and any path from a source to
  `loki.write` that skips `redact`. It also leaves each `stage.replace` out in
  turn (Python's `re`, the pipeline's guards in order) and wants at least one
  `must_redact` sample to come out differently: every guard needs a sample of
  its own, with no other guard's name in the line, or another guard masks the
  one that went missing (a sample that combines `?otp=` with `?code=` would
  keep passing without the `otp` guard).
- **Test it.** `mainbus test --suite collector` (`mainbus tools` installs the
  pinned Alloy, a 167 MB download; 571 MB unpacked). The test pushes every
  sample through the real blocks of `config.alloy` and compares the output byte
  for byte; it fails, it never skips, without the pinned Alloy. A developer
  without it can point `MAINBUS_ALLOY` at a binary, or `MAINBUS_ALLOY_IMAGE`
  at an image, to run the same test.

### A bad expression

Alloy compiles every expression when it loads a configuration. On a reload (the
config reloader, `POST /-/reload`) it refuses a configuration with an
expression it cannot compile, answers HTTP 400 and **keeps running the old
pipeline**, so a typo in a rule never lets lines through unredacted on a running
collector. A collector that starts with such a configuration (a pod restarted
after the change reached the node) does not start at all, and ships nothing
until it is fixed: its logs stay in the node's files, and the test and CI stop
the change before that. The suite proves both halves on the pinned Alloy.

## What a regex cannot catch

The collector protects Loki only. What it cannot do:

1. **Shapeless secrets.** A password typed in a user box is handled only by
   blanking the field (S2, S3); a token pasted into a LogQL search only by
   blanking the query (S4: in metrics.go and in the URI of a 504) and the
   query string of an Explore or Logs Drilldown URL (R12, by path, not by
   parameter name). A token pasted into a text box of another page, whose
   URL parameter no rule knows, or into a place where the text is not logged
   at all, is out of reach. R12 reads the path `/explore`, `/a/grafana-lokiexplore-app`
   and `/a/<plugin>/explore`; a Grafana plugin that keeps typed text in a URL
   with another path (`/a/<plugin>/<other>`) is not covered until its path is
   added.
2. **A value with no name, or a name outside the list.** A custom parameter,
   and a customer application's own logs: the `c-*` namespaces get only the
   generic rules. In JSON and logfmt R2 reads a name that *ends* in `token`,
   `secret`, `password`, `passwd` or `api key` (any prefix), the bare list and a
   bare `secret`; a name that only contains the word (`token_value`, `pwd`,
   `credential`, `secretvalue`) is read in a query string (R1) and nowhere else.
   A bare `"secret: v"` (colon, no quotes) and a `secret` whose value starts with
   `{` or `[` are left alone on purpose (Kubernetes' prose, volume specs). R6
   reads a user name of 20 characters or more as a token, and a shorter one as
   a name: a short token as the whole userinfo is not covered.
3. **A value split across lines.** Multi-line PEM bodies and pretty-printed
   JSON: each CRI line reaches Alloy alone, and only the PEM header line is
   marked. **Quoted-printable soft breaks (`=` and a line break inside a
   token) cannot occur in what authentik logs**, which is why there is no
   rule for them: the `body` of the `email_sent` event is
   `get_email_body(message_object)` (`authentik/stages/email/tasks.py`, tag
   `version/2026.8.4`, the `send_mail` task), the HTML alternative as the
   message object holds it, before `backend.send_messages`; Django encodes
   quoted-printable only into a copy it builds while sending, and
   `EmailStage.backend_class` (`authentik/stages/email/models.py`) is always
   Django's SMTP backend, never the console backend that prints the encoded
   message. S1 also blanks that body as a whole, so no tail of it could stay.
   If a component ever logs a MIME-encoded body outside an `email_sent` event,
   R1 leaves the tail after `=\r\n`.
4. **A percent-encoded value that contains `%26`, `%22`, `%27` or `%25`**
   stops there and leaves a tail. Alphanumeric tokens, JWTs and codes are
   unaffected.
5. **Binary, compressed or base64-wrapped payloads**, and any format not seen.
6. **A secret in a URL path** is covered where the route is known and one
   bounded shape is guessed. Covered: Vaultwarden's Send routes (S5),
   `/recovery/use-token/` and the RAC routes `/if/rac/`, `/ws/rac/` of authentik
   (S7, S8; read in its source, `version/2026.8.4`), Forgejo's
   `/org/invite/TOKEN` (S9; its only route with a credential in the path,
   `v15.0.10`), and, in authentik's request lines, any segment of 32 or more
   letters and digits between slashes (S8): authentik's keys are made of
   letters and digits (`generate_id`, 60 by default) and no route of it has
   such a segment of its own (tested with its real shapes: UUIDs, the
   longest default flow slug, static files, outpost websockets, the flow
   executor). Not covered: a tenant whose `default_token_length` is below 32
   and a route of a future version that is not in the named list (below
   32 characters); two such segments next to each other (only the first is
   blanked); a path nested percent encoded in a parameter; Forgejo and the
   other components get no generic rule, because their ordinary paths hold
   what looks the same (a commit's 40 or 64 hexadecimal SHA, an LFS object's
   id, an avatar's hash, a package blob), and an operator needs those.
   Forgejo's registry upload UUIDs and Vaultwarden's attachment ids stay.
7. **Very long lines.** On the pinned Alloy (v1.22.0) `stage.cri` joins all the
   partial lines of one line into one before the redaction, however many: the
   suite joins 131 of 16 KiB (2.1 MB) and redacts a token across the 100th
   boundary, a token across a P and an F partial, and one at the end of a 65 KB
   line. The line arrives whole; Loki's own `max_line_size` then decides what
   it keeps.
8. **Capitals, and encodings of a name.** `|=` is case sensitive and the
   expressions are `(?i)`, so the guards must have each spelling a line may
   carry. Where a name is case insensitive the guards have the capital forms: an
   HTTP header and its scheme (`AUTHORIZATION: BEARER <v>`, RFC 9110: `earer`,
   `EARER`, `uthorization`, `UTHORIZATION`, `Basic `, `BASIC `), and a key a
   component chooses in JSON or logfmt (`oken`, `OKEN`, `ecret`, `ECRET`,
   `assw`, `ASSW`, `rivate`, `RIVATE`; `"FLOW_TOKEN"`, `PASSWORD=`, `accessToken`,
   `API_TOKEN`). The api key has twelve guards for its spellings: `pikey`,
   `pi_key`, `pi-key`, `APIKEY`, `API_KEY`, `API-KEY`, `piKey`, `PIKey`,
   `pi_Key`, `PI_Key`, `pi-Key`, `PI-Key`, which cover `apikey`, `Apikey`,
   `apiKey`, `ApiKey`, `APIKey` (a Go `%+v` struct), `Api_key`, `Api_Key`,
   `API_Key`, `X-Api-Key`, `X-API-Key`, `x-api-key` and `X-API-KEY`. Not
   covered there: another mixed case of the api key (`APIkey`, `aPiKey`), odd mixed case (`bEaReR`, `ToKeN`)
   without a spelling above beside it, and a bare lower case `basic <v>` with no
   header name (prose such as "basic authentication" would pay for the guard).
   **A query parameter's name gets no capital guards, on purpose:** authentik
   (Django's `QueryDict`), Forgejo, Grafana and Headlamp (Go's `url.Values`) and
   Vaultwarden (Rust, Rocket) read the names of query parameters case
   sensitively, so `?FLOW_TOKEN=` and `?TOKEN=` open nothing there; a guard per
   capital form of 21 names would cost every line. (An HTTP header name is the
   other case: RFC 9110 makes it case insensitive, and so a header rule has the
   capital guards.) A customer's own application (`c-*`) on a framework that
   reads them case insensitively (ASP.NET Core's query collection does) is the
   exception, and falls under item 2. A percent-encoded name is read by those
   same servers, so the underscore, the hyphen and the dot of a name written
   `%5F`, `%2D`, `%2E` are covered (R1, upper and lower case hex, also double
   encoded; R1 wants a separator before the name, so a form body that starts
   with an encoded name, `access%5Ftoken=...`, is not). Not covered: a letter of
   a name written as a percent escape (`%74oken`), which no literal guard can
   see, and encodings other than `%XX` (a UTF-7 name, an overlong UTF-8). The
   hyphenated `api-key` is R2's, in a header and in a query string. Nothing in authentik's or
   Forgejo's own links writes a name that way.
9. **Typed names beyond the two shapes.** S3 (Forgejo) stops at the first
   ` from <address>` or `]` of a typed name, and its tail survives; `sshd`'s
   `Invalid user NAME from IP` in the journal and Vaultwarden's
   `Username: NAME` are not covered (a password typed as a user name).
10. **PostgreSQL beyond the four fields.** The `Key (column)=(VALUE)` sentence
    of a client's error text is R13's (authentik's psycopg `IntegrityError`).
    Not covered: a message that quotes a value in another shape (`malformed array
    literal: "..."`, `syntax error at or near "..."`, `value "..." is out of
    range`, `invalid byte sequence`), the `hint` field, the `audit` record if
    `pgaudit.log` is ever turned on (not set), the plain text `DETAIL:` and
    `STATEMENT:` lines of a `psql` or `pg_restore` job (CloudNativePG's instance
    writes JSON), and the SQL a client logs itself (Forgejo's debug-level `[SQL]`
    lines, not on). Databases outside the platform's (the `c-*` namespaces) get
    only the generic rules.
11. **Not logged is not a problem.** A value in a body or a header that a
    component never logs needs no rule.
12. **JSON nested two string levels deep.** R2 reads a key and a quoted value
    in a line, and in one JSON that sits in a string of it (`\"password\":\"...\"`,
    S1 and S2 read two levels); JSON inside a string inside a string
    (`\\\"password\\\":\\\"...\\\"`) is not read by R2: its quote prefix
    allows one backslash. No component of the platform nests that deep.
13. **Partly encoded userinfo.** R6 reads a URL whose userinfo is plain,
    JSON escaped, or percent encoded as a whole once or twice. A URL encoded
    in part (`https:%2F%2Fgit:PASSWORD%40host`, `https://git:PASSWORD%40host`,
    `https%3A//git%3APASSWORD@host`), encoded three times, with its slashes
    escaped twice, or scheme-relative (`//git:PASSWORD@host`) is not: an
    encoder encodes all of a URL or none of it. A token of fewer than 20
    characters as the whole userinfo is item 2's.

`kubectl logs`, the files under `/var/log/pods` and the journal on the node
**still hold the raw values**. Only cluster administrators and root on a node
can read them, and they can already take an account over, so the threat this
closes (people who read Grafana and Loki) is covered without touching the
components. The corollary: nobody who is not a cluster administrator may get
`pods/log` on a `mainbus-*` namespace.

## Cost

Measured with the harness (`tests/collector/alloy_harness.py`, the pinned
Alloy; 30000 lines pushed in one request per run, in a mix of the platform's
components: 30 per cent authentik, 20 Grafana, 20 PostgreSQL, 15 calico,
10 Loki, 5 Forgejo, 2 per cent of the lines carrying a fake flow token; the
Alloy process's CPU read from `/proc`), rounded:

| Pipeline | Blocks (the two drops included) and stages | Lines per second | CPU per line |
|---|---|---|---|
| `redact` empty (no redaction) | 0 | 42000 | 23 microseconds |
| the redaction | 90 and 104 | 35000 | 165 microseconds |

The rate includes the harness's HTTP push and the echo of every line as JSON,
which cost the same in each row; the CPU column is the Alloy process's, and the
figure to use (the noise is about 5 per cent). A three node installation at
rest writes about 4 lines per second per node, so the whole pipeline,
redaction included, costs less than one millisecond of CPU per second on a
node, against about 40 mCPU the whole Alloy pod uses; one core keeps up with
about 6000 lines per second through all stages.

The price is almost all the fixed cost of a `stage.match` (about 1.5
microseconds of CPU per block and line); a line that passes a guard and runs
its expression costs little more, because RE2 is linear and every expression is
anchored on a delimiter or a literal. An expression with no guard costs several
times the whole block (10 s wall per 100000 lines for eight names in one
unguarded expression), a `|~` alternation guard four times more than the
literals. Keep new rules guarded by a literal, and prefer a guard that an
ordinary line does not carry (S8's `method` is on every request line of
authentik and is the one deliberately common guard: its expression is a literal
`/` and 32 letters). The api key family takes seven blocks for its spellings
(item 8); when a rule needs a handful more, merge guards before adding blocks.

Memory: the redaction adds about 150 MiB to an Alloy pod, which uses about
0.7 to 1.4 GiB on a three node installation, under the 2 GiB limit. Watch
`container_memory_working_set_bytes` of the `alloy` container after a change
that adds blocks; the limit is `alloy.resources` in `helmrelease.yaml`.
Those values are the code's defaults: an environment whose customers add
many series or log streams raises them in its environment.yml as
`sizing.monitoring-collector.alloy` (and `config-reloader` for the reloader
sidecar; ADR-0044,
[Environments](https://docs.hardstaq.com/mainbus/environments.html#the-sizing-section), "The sizing section").

## Certificates

Alloy also reads certificate expiry dates, for the alerts
`MainBusRKE2CertificateExpiringSoon`, `MainBusIngressCertificateExpiringSoon`,
`MainBusIngressCertificateExpiryImminent`,
`MainBusCustomerCertificateExpiringSoon` and `MainBusCertificateChecksBlind`
([Alerts](https://docs.hardstaq.com/mainbus/alerts.html#catalog), "Certificates").
No new component: the blackbox exporter built into
Alloy (`prometheus.exporter.blackbox`, blackbox_exporter
v0.24.1-0.20230623125439-bd22efa1c900 inside Alloy v1.20.1), one TCP probe
per target that completes a TLS handshake, records
`probe_ssl_earliest_cert_expiry` (the earliest `notAfter` of every
certificate the server sent) and closes. The chain is not verified
(`insecure_skip_verify`): the dates are wanted, and RKE2's CAs, the platform
CA and a customer's own CA are not in Alloy's trust store, so
`probe_ssl_last_chain_expiry_timestamp_seconds`, which needs a verified
chain, is meaningless here. No client certificate is sent. Of what a probe
gives, only `up`, `probe_success` and `probe_ssl_earliest_cert_expiry`
reach Prometheus (`prometheus.relabel "certificates"`, between both scrapes
and the remote write): 3 series per target
instead of 15 (DNS, IP, duration, TLS version, the chain's info, its
unverified last date and the scrape's own series are dropped).

| Job | Targets | Scraped by | Labels |
|---|---|---|---|
| `certificates/rke2` | the node's own RKE2 ports on 127.0.0.1 (hostNetwork): 6443 API server, 9345 supervisor, 10250 kubelet, 10257 controller manager, 10259 scheduler, 2379 etcd (not 2380, below) | each instance, its own node, every 2 min | `instance` the node, `component` |
| `certificates/ingress` | every Ingress host with TLS (`discovery.kubernetes`, role ingress), one target per host and namespace | the instance that owns it (clustering), every 2 min: each host once in the cluster | `instance` and `host` the host, `namespace` the Ingress's |

**RKE2's ports.** Each of the seven ports (2380 included) sends its leaf and
its CA without a client certificate (`kube-apiserver`, `rke2`, the node's
kubelet, `kube-controller-manager`, `kube-scheduler`, `etcd-server`,
`etcd-peer`), all over TLS 1.3. To see one on a node, read-only:
`openssl s_client -connect 127.0.0.1:<port>`. All but 9345 name the CAs they
take a client certificate from, and etcd requires one; over TLS 1.3 the
client's side of the handshake is over before the server reads the client's
empty certificate, so the probe gets the dates and the server refuses only
afterwards (`tests/collector/test_certificates.py` checks it with a server that
requires one). `rke2 certificate check` on the node lists the files behind them
and the client certificates made with them, all issued together for one year.

**Not 2380.** etcd's peer port logs every handshake that ends without a
client certificate: `{"level":"warn",...,"msg":"rejected connection on peer
endpoint",...,"error":"tls: client didn't provide a certificate"}`; 2379 logs
nothing, nor do the API server, scheduler, controller manager, kubelet or
supervisor. Probed every 2 minutes, 2380 would add 720 such lines a day per
node to etcd's log and Loki, and bury a real rejection on the peer port. The
`etcd-peer` certificate is issued and renewed with `etcd-server`, which 2379
serves, so leaving it out loses no date.

**Ingress hosts.** Each host is probed through `traefik-vpn` (the Service,
`traefik-vpn.kube-system.svc:443`, resolved through cluster DNS like the
remote write's addresses: `dnsPolicy: ClusterFirstWithHostNet`) with the host
as the TLS name: the blackbox exporter's `hostname` parameter, which the
scrape sends from `__param_hostname`, sets the tcp prober's server name. So
the date is what this installation's Traefik serves for that name, from its
one certificate store, whatever public DNS says about a customer's own
domain (a name that still points elsewhere is not probed there) and whichever
entrypoint the host's router is on: both entrypoints share the store
(platform/traefik/README.md). The Service's `internalTrafficPolicy: Local`
sends the probe to the probing node's Traefik pod. To see what a host gets,
from a node: `openssl s_client -connect <traefik_vpn_ip>:443 -servername
<host>`. A platform host sends its leaf and the installation's intermediate
CA (no root), an unknown name gets `TRAEFIK DEFAULT CERT`. A host whose
Ingress has no `tls` section (Traefik would answer with its default
certificate) and a wildcard host are left out.

**Once per host.** The Ingress targets carry no path and no Ingress name, so
the rule paths of one host and two Ingresses naming the same host in one
namespace (Forgejo's `forgejo` and `forgejo-git`, Headlamp's two) are one
target: the scrape drops identical targets. The scrape is clustered like the
ServiceMonitors: Alloy hashes a target's labels but the `__meta_` ones, and
an exporter's targets carry the same in-memory address on every instance,
so the instances agree on who owns each host (Alloy v1.20.1,
`internal/component/discovery/distributed_targets.go` and
`prometheus/exporter/exporter.go`). The RKE2 targets are per node by nature
and not clustered.

**RBAC.** The ClusterRole of `helmrelease.yaml` (`rbac.rules`) lists
`ingresses` in `networking.k8s.io` with get, list and watch for it.

**Cost.** Per node, 6 probes every 2 minutes for RKE2's ports. Per Ingress
host with TLS, added by whoever writes an Ingress, customers included (no
quota counts Ingresses): 0.5 probes a minute in the cluster. Each target gives
3 series after the filter: 84 for three nodes and 10 hosts. No `target_limit`:
over it, the scrape fails every target at once, which would blind every
Ingress alert to stop one customer's hosts. `discovery.kubernetes
"ingresses"` adds one watch on Ingresses per Alloy instance to the API server.
A probe costs about 1.4 ms of CPU, the handshake, the scrape and the remote
write together (measured outside a cluster with the pinned Alloy and ECDSA
P-256 chains), so about 5 probes a minute per node cost about 0.12 mCPU,
against the 30 to 40 mCPU of an Alloy pod. Memory: a collector with only a
remote write grows by about 50 MiB with 17 targets and 65 MiB with 57, part of
it scrape machinery the platform's configuration already runs.

**What it does not see.** A host whose Secret Traefik cannot load gets
Traefik's default certificate, whose date (a year from the pod's start)
reads as healthy. A certificate for a host that no Ingress names. The
date of a chain's root, which Traefik does not send.
