"""MainBus's alerts (https://docs.hardstaq.com/mainbus/alerts.html). Part of mainbus test.

- The catalog: every alert of platform/monitoring-alerts has a severity
  (critical, warning, info), an audience (operator, customer, both), a
  summary, and a runbook_url that is its own section of the alerts page.
- The runbook URLs are the docs site's (scripts/mainbus_docs.py,
  DOCS_URL): every runbook_url of the rules, of rules_test.yaml and of
  authentik's alert is the alerts page at the anchor mdBook makes for the
  alert's name; the anchor function agrees with mdBook's own test cases.
  The pages are the documentation repository's: its check, given this
  code as CODE_DIR, finds every alert's catalog row and runbook section,
  and every anchor these URLs name, on the built site.
- `promtool check rules` and `promtool test rules` (tests/alerts/
  rules_test.yaml), which must have a firing case for every alert.
- Alertmanager's configuration as the HelmRelease renders it for each
  environment: `amtool check-config`, and `amtool config routes test` for
  every kind of alert: critical and warning to the operator, info,
  Watchdog and audience customer to nowhere.
- The receiver is per environment (https://docs.hardstaq.com/mainbus/alerts.html#receivers): a
  webhook or Discord, the Component of environment.yml's alerting that
  monitoring-metrics and monitoring-alerts select, built as
  kustomize-controller builds it; each sample is checked with Discord too.
  A webhook agrees with Alertmanager's egress (alerting.webhook.cidr or
  cidrs, as Flux substitutes them) and its token is a generated Secret;
  Discord reads its URL from the typed secret alertmanager-discord and
  reaches Cloudflare's ranges on 443 only (scripts/cloudflare_ips.py's
  list); Discord's title and message are rendered with amtool. Alertmanager
  mounts only its receiver's Secret, and monitoring-secrets waits for it.
- Every alert names its installation: Prometheus's externalLabels,
  authentik's alert labels, grouping by mainbus_environment, and
  Alertmanager's externalURL.
- promtool and amtool are the release's Prometheus and Alertmanager.

promtool and amtool come from mainbus tools (~/.cache/mainbus/bin/<release>); without
them this test fails, it never skips.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from ipaddress import ip_address, ip_network

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests/render"), str((ROOT / "scripts/cloudflare_ips.py").parent), str(ROOT / "tests")]
import cloudflare_ips  # noqa: E402
import newest_release  # noqa: E402
from flux_build import flux_kustomize  # noqa: E402
from mainbus_docs import MDBOOK, RUNBOOKS, anchor, heading_anchors, runbook_url  # noqa: E402
# The environments that run the platform, those with a release (an
# environment without one has no Alertmanager yet): the samples (examples/,
# tests/README.md "The samples"). Each one's clusters/ is its data root's.
ENV_DIRS = [p for p in sorted((ROOT / "examples/environments").iterdir())
            if (p / "inventory/environment.yml").is_file() and (yaml.safe_load(
                (p / "inventory/environment.yml").read_text())["all"]["vars"]["mainbus_env"] or {}).get("release")]
# The pinned tools of the newest release, which mainbus test exports as
# MAINBUS_BIN (scripts/tools-bin.sh, also when run by hand).
BIN = Path(os.environ.get("MAINBUS_BIN") or subprocess.run(
    [str(ROOT / "scripts/tools-bin.sh")], capture_output=True, text=True).stdout.strip() or "/nonexistent")
RULES = ROOT / "platform/monitoring-alerts/rules.yaml"
RULES_TEST = ROOT / "tests/alerts/rules_test.yaml"
HELMRELEASE = ROOT / "platform/monitoring-metrics/helmrelease.yaml"
POLICY = ROOT / "platform/monitoring-alerts/networkpolicy.yaml"
BLUEPRINT = ROOT / "platform/authentik/blueprints/authentik-alerts.yaml"
SEVERITIES = {"critical", "warning", "info"}
AUDIENCES = {"operator", "customer", "both"}
# Alerts that are not Prometheus rules, sent to Alertmanager's API directly
# (platform/authentik/blueprints/authentik-alerts.yaml; tests/alerts/test_authentik_events.py).
EVENT_ALERTS = {"MainBusAuthentikInvariantChanged"}
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def hook_cidrs(hook):
    """alerting.webhook's networks: cidrs, or the one cidr as a list of one
    (ansible/inventory/group_vars/all.yml, mainbus_alerting_webhook_cidrs)."""
    return hook["cidrs"] if "cidrs" in hook else [hook.get("cidr", "")]


def webhook_peers(cidrs):
    """The Flux variable alerting_webhook_peers: one ipBlock per network, as
    JSON, the same text as Ansible's to_json (mainbus_alerting_webhook_peers)."""
    return json.dumps([{"ipBlock": {"cidr": str(c)}} for c in cidrs])


def run(*cmd, cwd=None):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, cwd=cwd)
    return p.returncode, (p.stdout + p.stderr).strip()


tools = {name: BIN / name for name in ("promtool", "amtool")}
missing = [n for n, p in tools.items() if not os.access(p, os.X_OK)]
check(not missing, f"promtool and amtool are in {BIN} {missing or ''} (mainbus tools)")
if missing:
    sys.exit(1)

# >>> The pinned tools are the release's Prometheus and Alertmanager >>>
release = yaml.safe_load(newest_release.PATH.read_text())
bundles = release["monitoring"]["kube_prometheus_stack"]["bundles"]
ws = release["toolchain"]["workstation"]
check(ws["promtool"]["version"] == bundles["prometheus"] and ws["amtool"]["version"] == bundles["alertmanager"],
      f"promtool is Prometheus {bundles['prometheus']}, amtool Alertmanager {bundles['alertmanager']} "
      "(monitoring.kube_prometheus_stack.bundles)")
for name in ("promtool", "amtool"):
    _, out = run(tools[name], "--version")
    want = ws[name]["version"].removeprefix("v")
    check(f"version {want} " in out, f"{name} on disk is {want} (mainbus tools after a bump)")

# >>> The catalog >>>
rule_doc = yaml.safe_load(RULES.read_text())
alerts = [r for g in rule_doc["spec"]["groups"] for r in g["rules"] if "alert" in r]
names = [a["alert"] for a in alerts]
check(len(names) == len(set(names)) and names, f"every alert name is used once ({len(names)} alerts)")
for a in alerts:
    labels, notes, n = a.get("labels") or {}, a.get("annotations") or {}, a["alert"]
    check(n.startswith("MainBus"), f"{n}: named MainBus*")
    check(labels.get("severity") in SEVERITIES, f"{n}: severity is one of {sorted(SEVERITIES)}")
    check(labels.get("audience") in AUDIENCES, f"{n}: audience is one of {sorted(AUDIENCES)}")
    check(bool(notes.get("summary")), f"{n}: has a summary")
    check(notes.get("runbook_url") == runbook_url(n), f"{n}: runbook_url is its section of the alerts page")

# >>> The runbook URLs on the docs site >>>
# mdBook's own cases for its id_from_content (crates/mdbook-html/src/utils.rs
# at MDBOOK), and one heading of this page.
MDBOOK_CASES = {"`--passes`: add more rustdoc passes": "--passes-add-more-rustdoc-passes",
                "Method-call 🐙 expressions \U0001f47c": "method-call--expressions-",
                "_-_12345": "_-_12345", "12345": "12345", "中文": "中文", "にほんご": "にほんご", "한국어": "한국어",
                "": "", "中文標題 CJK title": "中文標題-cjk-title", "Über": "über",
                "authentik's invariant alerts": "authentiks-invariant-alerts"}
bad = {k: anchor(k) for k, v in MDBOOK_CASES.items() if anchor(k) != v}
check(not bad, f"scripts/mainbus_docs.py's anchor is mdBook {MDBOOK}'s id_from_content {bad or ''}")
check(heading_anchors("# A\n## B\n```\n# not a heading\n```\n### `B`\n#### [B](x.md) {#own}\n### B *b*\n")
      == ["a", "b", "b-1", "own", "b-b"],
      "heading_anchors skips fenced code, takes an explicit {#id}, reads a heading's text and numbers repeats "
      "as mdBook's unique_id does")


def runbook_urls(node):
    """Every runbook_url value in a YAML document, at any depth."""
    if isinstance(node, dict):
        return [u for k, v in node.items() for u in ([v] if k == "runbook_url" else runbook_urls(v))]
    return [u for v in node for u in runbook_urls(v)] if isinstance(node, list) else []


used = runbook_urls(rule_doc) + runbook_urls(yaml.safe_load(RULES_TEST.read_text())) \
    + re.findall(r'"(https://[^"]*#[^"]*)"', BLUEPRINT.read_text())
own = {runbook_url(n) for n in set(names) | EVENT_ALERTS}
off = sorted({u for u in used if not u.startswith(RUNBOOKS) or u not in own})
check(len(used) >= len(names) and not off,
      f"every runbook URL ({len(used)} in rules.yaml, rules_test.yaml and authentik's alert) is {RUNBOOKS}<anchor> "
      f"with the anchor of an alert's own section as mdBook makes it {off or ''}")

# >>> promtool >>>
tests = yaml.safe_load(RULES_TEST.read_text())
fired = {t["alertname"] for case in tests["tests"] for t in case.get("alert_rule_test", []) if t.get("exp_alerts")}
check(set(names) <= fired, f"rules_test.yaml has a firing case for every alert {sorted(set(names) - fired) or ''}")
with tempfile.TemporaryDirectory() as d:
    rule_file = Path(d) / tests["rule_files"][0]
    rule_file.write_text(yaml.safe_dump({"groups": rule_doc["spec"]["groups"]}, sort_keys=False))
    (Path(d) / "rules_test.yaml").write_text(RULES_TEST.read_text())
    code, out = run(tools["promtool"], "check", "rules", rule_file)
    check(code == 0, "promtool check rules" + ("" if code == 0 else f"\n{out}"))
    code, out = run(tools["promtool"], "test", "rules", "rules_test.yaml", cwd=d)
    check(code == 0, "promtool test rules" + ("" if code == 0 else f"\n{out}"))

# >>> Alertmanager's routing and receiver, per environment >>>
# The operator's receiver is the environment's
# (https://docs.hardstaq.com/mainbus/alerts.html#receivers):
# environment.yml's alerting has webhook or discord, and the Flux
# Kustomizations monitoring-metrics and monitoring-alerts select the
# Component of that name (components: [${alerting_receiver}]). Each
# environment is checked as kustomize-controller builds it, its Component
# appended (tests/render/flux_build.py), then substituted as Flux does; each
# sample also with Discord instead of its webhook, so both receivers are
# checked whatever the samples use.
VARNAME = r"[_A-Za-z][_A-Za-z0-9]*"
hr = yaml.safe_load(HELMRELEASE.read_text())
am = hr["spec"]["values"]["alertmanager"]
ROUTES = [  # labels, receiver
    ({"alertname": "MainBusAuthentikDown", "severity": "critical", "audience": "operator"}, "operator"),
    # The chart's alerts carry no audience: they are the operator's.
    ({"alertname": "KubePodCrashLooping", "severity": "warning"}, "operator"),
    ({"alertname": "MainBusCustomerQuotaNearlyFull", "severity": "warning", "audience": "both"}, "operator"),
    ({"alertname": "MainBusAuthentikInvariantChanged", "severity": "critical", "audience": "operator"}, "operator"),
    ({"alertname": "CPUThrottlingHigh", "severity": "info"}, "null"),
    ({"alertname": "MainBusCustomerPodCrashLooping", "severity": "warning", "audience": "customer"}, "null"),
    ({"alertname": "Watchdog", "severity": "none"}, "null"),
    ({"alertname": "InfoInhibitor", "severity": "none"}, "null"),
]
RECEIVERS = ("webhook", "discord")
DISCORD_URL_FILE = "/etc/alertmanager/secrets/alertmanager-discord/webhook_url"
DISCORD_EGRESS = ROOT / "platform/monitoring-alerts/discord/kustomization.yaml"
# The two platform directories whose Components are the receivers.
PLATFORM_DIRS = {"monitoring-metrics": ROOT / "platform/monitoring-metrics",
                 "monitoring-alerts": ROOT / "platform/monitoring-alerts"}


def substitute(text, values):
    """A YAML text as Flux substitutes it (fluxcd/pkg kustomize_varsub.go)."""
    return re.sub(r"(?<!\$)\$\{(" + VARNAME + r")\}", lambda m: values.get(m.group(1), m.group(0)), text)


def built(directory, receiver):
    """platform/<directory> with the receiver's Component appended, as
    kustomize-controller builds it, as text ('' when it fails)."""
    r = flux_kustomize(PLATFORM_DIRS[directory], [receiver])
    check(r.returncode == 0, f"platform/{directory} builds with the Component {receiver}"
          + ("" if r.returncode == 0 else f"\n{r.stderr.strip()[-400:]}"))
    return r.stdout if r.returncode == 0 else ""


# Both receivers' Components exist where the Flux Kustomizations look for
# them.
for d in PLATFORM_DIRS:
    for rcv in RECEIVERS:
        k = yaml.safe_load((PLATFORM_DIRS[d] / rcv / "kustomization.yaml").read_text()) or {}
        check(k.get("kind") == "Component", f"platform/{d}/{rcv} is a kustomize Component")
ks_comps = {n: (yaml.safe_load((ROOT / "layouts/base" / f"{n}.yaml").read_text())["spec"].get("components"))
            for n in ("monitoring-metrics", "monitoring-alerts")}
check(all(c == ["${alerting_receiver}"] for c in ks_comps.values()),
      f"monitoring-metrics and monitoring-alerts select the receiver's Component, ${{alerting_receiver}} {ks_comps}")
check(not [r for r in am["config"]["receivers"] if set(r) - {"name"}] and not am["alertmanagerSpec"].get("secrets"),
      "the HelmRelease itself names no receiver's integration and mounts no receiver's Secret: the Components do")

CASES = []  # (label, environment directory, mainbus_env, receiver, as written)
for env_dir in ENV_DIRS:
    e = yaml.safe_load((env_dir / "inventory/environment.yml").read_text())["all"]["vars"]["mainbus_env"]
    alerting = e.get("alerting") or {}
    rcv = "discord" if isinstance(alerting, dict) and "discord" in alerting else "webhook"
    check(isinstance(alerting, dict) and len(set(alerting) & set(RECEIVERS)) == 1 and not set(alerting) - set(RECEIVERS)
          and (rcv != "discord" or alerting["discord"] == {}),
          f"{env_dir.name}: alerting has exactly one receiver, webhook or discord ({sorted(alerting)})")
    CASES.append((env_dir.name, env_dir, e, rcv, True))
    if env_dir.is_relative_to(ROOT / "examples/environments") and rcv == "webhook":
        CASES.append((f"{env_dir.name} with alerting.discord", env_dir, {**e, "alerting": {"discord": {}}}, "discord", False))

for env, env_dir, e, rcv, written in CASES:
    values = {"mail_from": str(e["mail"]["from"]), "mainbus_domain": e["domain"]}
    if rcv == "webhook":
        hook = e["alerting"]["webhook"] or {}
        check(set(hook) in ({"url", "cidr", "port"}, {"url", "cidrs", "port"}),
              f"{env}: alerting.webhook has url, port and either cidr or cidrs ({sorted(hook)})")
        if set(hook) not in ({"url", "cidr", "port"}, {"url", "cidrs", "port"}):
            continue
        u = urlsplit(str(hook["url"]))
        check(u.scheme in ("http", "https") and u.hostname and isinstance(hook["port"], int)
              and (u.port or {"http": 80, "https": 443}[u.scheme]) == hook["port"],
              f"{env}: alerting.webhook.url is an http(s) URL on port {hook['port']}")
        cidrs = hook_cidrs(hook)
        check(isinstance(cidrs, list) and len(cidrs) > 0, f"{env}: alerting.webhook.cidrs is a list of one network or more")
        cidrs = cidrs if isinstance(cidrs, list) else []
        nets = []
        for c in cidrs:
            try:
                nets.append(ip_network(str(c)))
                check(re.fullmatch(r"[^\s]+/\d+", str(c)) is not None, f"{env}: alerting.webhook {c} is a network")
            except ValueError:
                check(False, f"{env}: alerting.webhook {c} is a network")
        try:
            host = ip_address(u.hostname)
        except ValueError:
            host = None  # a name: the networks cannot be checked against it here
        if host is not None and nets:
            check(any(host in n for n in nets), f"{env}: alerting.webhook's networks hold the URL's address {host}")
        values |= {"alerting_webhook_url": str(hook["url"]), "alerting_webhook_peers": webhook_peers(cidrs),
                   "alerting_webhook_port": str(hook["port"])}
        want_rule = {"to": [{"ipBlock": {"cidr": str(c)}} for c in cidrs],
                     "ports": [{"protocol": "TCP", "port": hook["port"]}]}
    else:
        want_rule = None  # Cloudflare's ranges on 443, checked below

    # The egress rule as Flux applies it: substituted in the YAML text, then
    # parsed. The base rules (DNS, the Mail Relay, the peers' gossip) and the
    # receiver's own, nothing else, and every rule names its peers.
    pol_text = substitute(built("monitoring-alerts", rcv), values)
    pol = next((d for d in yaml.safe_load_all(pol_text) if d and d.get("kind") == "NetworkPolicy"), {})
    egress = (pol.get("spec") or {}).get("egress") or []
    check("${" not in pol_text, f"{env}: Alertmanager's egress uses only variables this test knows")
    check(pol.get("spec", {}).get("policyTypes") == ["Egress"] and len(egress) == 4
          and not any(rule.get("to") is None or rule.get("to") == [] for rule in egress),
          f"{env}: Alertmanager's egress has the three base rules and the receiver's, each naming its peers")
    rule = egress[-1] if egress else {}
    if rcv == "webhook":
        check(rule == want_rule,
              f"{env}: Alertmanager's egress, as Flux substitutes it, reaches exactly {want_rule['to']} on port "
              f"{want_rule['ports'][0]['port']}")
    else:
        try:
            nets = [ip_network(p["ipBlock"]["cidr"]) for p in rule.get("to") or []]
        except (KeyError, TypeError, ValueError):
            nets = []
        check(rule.get("ports") == [{"protocol": "TCP", "port": 443}] and len(nets) == len(rule.get("to") or []) > 0
              and {n.version for n in nets} == {4, 6} and all(set(p) == {"ipBlock"} and set(p["ipBlock"]) == {"cidr"}
                                                              for p in rule["to"]),
              f"{env}: Alertmanager's egress to Discord is Cloudflare's IPv4 and IPv6 ranges on TCP 443 only "
              f"({len(nets)} networks)")
        _cf = cloudflare_ips.ranges(DISCORD_EGRESS)
        check(_cf["ipv4"] + _cf["ipv6"] == [str(n) for n in nets] and len(_cf["ipv4"]) > 0,
              f"{env}: that is the one list of {DISCORD_EGRESS.relative_to(ROOT)} (scripts/cloudflare_ips.py reads it)")

    # The configuration as Flux substitutes it, merged into the chart's
    # defaults (kube-prometheus-stack 96.9.5 values.yaml, alertmanager.config,
    # the same as 94.4.2's).
    hr_text = substitute(built("monitoring-metrics", rcv), values)
    env_hr = next((d for d in yaml.safe_load_all(hr_text) if d and d.get("kind") == "HelmRelease"), {})
    env_am = ((env_hr.get("spec") or {}).get("values") or {}).get("alertmanager") or {}
    text = yaml.safe_dump(env_am.get("config") or {}, sort_keys=False)
    check("${" not in text, f"{env}: Alertmanager's configuration uses only variables this test knows")
    operator = next((r for r in (env_am.get("config") or {}).get("receivers", []) if r.get("name") == "operator"), {})
    secrets = (env_am.get("alertmanagerSpec") or {}).get("secrets")
    if rcv == "webhook":
        hook_cfg = (operator.get("webhook_configs") or [{}])[0]
        mount = "/etc/alertmanager/secrets/alertmanager-webhook/token"
        check(set(operator) == {"name", "webhook_configs"} and len(operator["webhook_configs"]) == 1
              and hook_cfg.get("url") == values["alerting_webhook_url"] and hook_cfg.get("send_resolved") is True
              and (hook_cfg.get("http_config") or {}).get("authorization") == {"type": "Bearer",
                                                                                "credentials_file": mount},
              f"{env}: the operator receiver posts to the environment's URL, resolved alerts too, with the token "
              "from a file")
        check(secrets == ["alertmanager-webhook"], f"{env}: Alertmanager mounts the Secret alertmanager-webhook only")
    else:
        dc = (operator.get("discord_configs") or [{}])[0]
        check(set(operator) == {"name", "discord_configs"} and len(operator["discord_configs"]) == 1
              and dc.get("webhook_url_file") == DISCORD_URL_FILE and "webhook_url" not in dc
              and dc.get("send_resolved") is True and dc.get("title") and dc.get("message"),
              f"{env}: the operator receiver is Discord, its URL read from {DISCORD_URL_FILE}, resolved alerts too")
        check(secrets == ["alertmanager-discord"], f"{env}: Alertmanager mounts the Secret alertmanager-discord only")
    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d) / "alertmanager.yaml"
        merged = yaml.safe_load(text)
        merged.setdefault("templates", ["/etc/alertmanager/config/*.tmpl"])
        cfg.write_text(yaml.safe_dump(merged, sort_keys=False))
        code, out = run(tools["amtool"], "check-config", cfg)
        check(code == 0, f"{env}: amtool check-config" + ("" if code == 0 else f"\n{out}"))
        for labels, want in ROUTES:
            code, out = run(tools["amtool"], "config", "routes", "test", f"--config.file={cfg}",
                            *(f"{k}={v}" for k, v in labels.items()))
            check(code == 0 and out.splitlines()[-1:] == [want],
                  f"{env}: {labels['alertname']} ({labels['severity']}, {labels.get('audience', 'no audience')}) "
                  f"goes to {want} ({out})")
    # monitoring-secrets waits for the receiver's Secret, so Alertmanager
    # never mounts a missing one; with Discord that is the typed secret of
    # the environment's repository, declared with exactly the key the
    # receiver reads.
    _cdir = env_dir.parents[1] / f"clusters/{env_dir.name}"
    rs = yaml.safe_load(substitute(((ROOT / "layouts/base") if (_cdir / "platform.yaml").is_file() else _cdir)
                                   .joinpath("monitoring-secrets.yaml").read_text(), {"alerting_receiver": rcv}))
    check({"apiVersion": "v1", "kind": "Secret", "name": f"alertmanager-{rcv}", "namespace": "mainbus-monitoring"}
          in rs["spec"].get("healthChecks", []),
          f"{env}: monitoring-secrets waits for alertmanager-{rcv}, so Alertmanager never mounts a missing one")
    if rcv == "discord" and written:
        typed = []
        for f in sorted((env_dir / "inventory/group_vars").rglob("*.yml")):
            typed += (yaml.safe_load(f.read_text()) or {}).get("mainbus_typed_secrets", [])
        check({"file": "monitoring/alertmanager-discord.sops.yaml", "name": "alertmanager-discord",
               "namespace": "mainbus-monitoring", "keys": ["webhook_url"]} in typed,
              f"{env}: typed_secrets.yml declares monitoring/alertmanager-discord.sops.yaml, Secret "
              "mainbus-monitoring/alertmanager-discord with the one key webhook_url (mainbus secret-set)")

# Discord's message, rendered by the release's amtool with an alert of the
# kind MainBus sends: the installation, the severity, the alert's name, its
# summary and runbook, and the link to the installation's Grafana.
_dc = [op for p in yaml.safe_load((ROOT / "platform/monitoring-metrics/discord/kustomization.yaml").read_text())
       ["patches"] for op in yaml.safe_load(p["patch"])]
_dc = next(op["value"][0] for op in _dc if op["path"].endswith("/discord_configs"))
_data = {"receiver": "operator", "status": "firing", "externalURL": "https://grafana.example.test",
         "groupLabels": {"alertname": "MainBusAuthentikDown", "namespace": "mainbus-authentik",
                         "mainbus_environment": "sample"},
         "commonLabels": {"alertname": "MainBusAuthentikDown", "severity": "critical", "mainbus_environment": "sample"},
         "commonAnnotations": {},
         "alerts": [{"status": "firing", "labels": {"alertname": "MainBusAuthentikDown", "severity": "critical",
                                                    "namespace": "mainbus-authentik", "mainbus_environment": "sample"},
                     "annotations": {"summary": "authentik serves no login",
                                     "runbook_url": RUNBOOKS + "mainbusauthentikdown"},
                     "startsAt": "2026-11-19T10:00:00Z", "endsAt": "0001-01-01T00:00:00Z",
                     "generatorURL": "", "fingerprint": "0"}]}
with tempfile.TemporaryDirectory() as d:
    (Path(d) / "data.json").write_text(json.dumps(_data))
    (Path(d) / "none.tmpl").write_text("")
    rendered = {}
    for field in ("title", "message"):
        code, out = run(tools["amtool"], "template", "render", f"--template.glob={Path(d) / 'none.tmpl'}",
                        f"--template.text={_dc[field]}", f"--template.data={Path(d) / 'data.json'}")
        rendered[field] = out if code == 0 else ""
        check(code == 0, f"Discord's {field} renders with amtool" + ("" if code == 0 else f"\n{out}"))
check(rendered["title"] == "[FIRING:1] sample: MainBusAuthentikDown",
      f"Discord's title names the status, the installation and the alert ({rendered['title']!r})")
check(all(s in rendered["message"] for s in ("**FIRING** critical: MainBusAuthentikDown in mainbus-authentik",
                                             "authentik serves no login",
                                             f"<{RUNBOOKS}mainbusauthentikdown>",
                                             "Grafana: <https://grafana.example.test>")),
      f"Discord's message has each alert's status, severity, name, namespace, summary and runbook, then Grafana "
      f"({rendered['message']!r})")
# What Ansible gives Flux for both forms (ansible/inventory/group_vars/all.yml,
# mainbus_alerting_webhook_peers), as this test builds it: one cidr is a
# list of one, a list is one ipBlock per network.
check(hook_cidrs({"cidr": "192.0.2.1/32"}) == ["192.0.2.1/32"]
      and hook_cidrs({"cidrs": ["192.0.2.1/32", "198.51.100.0/24"]}) == ["192.0.2.1/32", "198.51.100.0/24"]
      and webhook_peers(["192.0.2.1/32", "198.51.100.0/24"])
      == '[{"ipBlock": {"cidr": "192.0.2.1/32"}}, {"ipBlock": {"cidr": "198.51.100.0/24"}}]',
      "alerting.webhook.cidr is a list of one; cidrs becomes one ipBlock per network, as JSON")

# >>> Which installation (https://docs.hardstaq.com/mainbus/alerts.html#customer-environment) >>>
INSTALLATION_LABELS = {"mainbus_environment": "${mainbus_environment}", "mainbus_stage": "${mainbus_stage}"}
prom = hr["spec"]["values"]["prometheus"]["prometheusSpec"]
check(prom.get("externalLabels") == INSTALLATION_LABELS,
      "Prometheus labels every alert it sends with the installation's name and stage (externalLabels)")
check(am["alertmanagerSpec"].get("externalUrl") == "https://${monitoring_metrics_host}"
      and not am["alertmanagerSpec"].get("routePrefix"),
      "Alertmanager's externalURL is the installation's Grafana, and its route prefix stays /")
check(am["config"]["route"]["group_by"] == ["alertname", "namespace", "mainbus_environment"],
      "Alertmanager groups by alertname, namespace and mainbus_environment: no notification mixes installations")
_blueprint = (ROOT / "platform/authentik/blueprints/authentik-alerts.yaml").read_text()
check(all(f'"{k}": ' in _blueprint for k in INSTALLATION_LABELS)
      and all(f'"{v}"' in _blueprint for v in INSTALLATION_LABELS.values()),
      "authentik's alerts, sent to Alertmanager directly, carry the same two labels from the same variables")
for env_dir in ENV_DIRS:
    # The environment's own copy where it has one (in group_vars/hypervisor/,
    # named after the shared inventory, so it wins), else the code's one
    # (https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets).
    gen = []
    for f in sorted((env_dir / "inventory/group_vars").rglob("*.yml")):
        gen += (yaml.safe_load(f.read_text()) or {}).get("mainbus_generated_secrets", [])
    if not gen:
        gen = yaml.safe_load((ROOT / "ansible/inventory/group_vars/hypervisor/generated_secrets.yml")
                             .read_text())["mainbus_generated_secrets"]
    tok = [g for g in gen if g.get("name") == "alertmanager-webhook"]
    check(len(tok) == 1 and tok[0]["namespace"] == "mainbus-monitoring" and tok[0]["file"].startswith("monitoring/")
          and tok[0]["data"].get("token", {}).get("generate") == "password",
          f"{env_dir.name}: the token is a generated Secret mainbus-monitoring/alertmanager-webhook, key token")

print(f"\n{len(failures)} failed" if failures else "\nall ok")
sys.exit(1 if failures else 0)
