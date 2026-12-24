"""Offline checks of scripts/customer-sizing.py, the starting node size for
a customer from the interview (examples/sizing-interview.yaml). Run by mainbus test;
needs no cluster and no network.
"""

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/customer-sizing.py"
TEMPLATE = ROOT / "examples/sizing-interview.yaml"
spec = importlib.util.spec_from_file_location("customer_sizing", SCRIPT)
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)
FAILED = []
NO_APPS = {"present": "no"}


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILED.append(msg)


def size(raw):
    return cs.size(*cs.resolve(raw))


def rec(result):
    r = result["recommendation"]
    return (r["type"], r["nodes"]) if r else None


def checks_of(t_name, n, raw):
    inp, _ = cs.resolve(raw)
    return {c["name"]: c for c in cs.evaluate(cs.type_by_name(t_name), n, cs.demand(inp), inp)}


def raises(raw, words):
    try:
        cs.resolve(raw)
    except cs.InputError as e:
        return all(w in str(e) for w in words)
    return False


def run(*args, stdin=""):
    r = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


# >>> a small company with no apps fits the smallest type at three nodes >>>
small = size({"people": {"total": 30}, "apps": NO_APPS})
smallest = [t["name"] for t in cs.catalog("hcloud", "shared") if t["ram_gb"] >= cs.COEF["min_node_ram_gb"]][0]
# The platform alone (the database at 3072 MiB, two Prometheus
# and two Grafana) is about 36 GiB of use: the smallest supported type
# fails on memory only, and the next one up is picked, still at 3 nodes.
small_fails = sorted(n for n, c in checks_of(smallest, 3, {"people": {"total": 30}, "apps": NO_APPS}).items()
                     if not c["ok"])
next_type = [t["name"] for t in cs.catalog("hcloud", "shared") if t["ram_gb"] >= cs.COEF["min_node_ram_gb"]][1]
check(small_fails and all("memory" in n for n in small_fails) and rec(small) == (next_type, 3),
      f"30 people, no apps: {smallest} fails on memory only ({small_fails}), so 3 x {next_type} ({rec(small)})")
check(all(c["ok"] for c in small["recommendation"]["checks"]), "every check of the recommendation passes")
check(small["next_option"] and small["next_option"]["type"] != smallest,
      f"a next option is shown, a larger type ({small['next_option']})")
check(small["scaling"]["max_people"] > 30, f"the headroom says how many people it holds ({small['scaling']})")
check(all(t["ram_gb"] >= 16 for t in cs.catalog("hcloud", "shared") if t["name"] in
          [o["type"] for o in small["options"] if o["eligible"]]), "no type under 16 GB is eligible")
check(any(not o["eligible"] for o in small["options"]), "the types under the RAM floor are listed as not eligible")
# >>> unknown is not none >>>
unknown = size({"people": {"total": 30}})
check(unknown["inputs"]["apps"]["cpu_cores"] > 0 and unknown["inputs"]["databases"]["count"] == 1
      and unknown["sources"]["apps.cpu_cores"].startswith("derived: assumed"),
      f"apps not discussed take the assumed small set, not zero ({unknown['inputs']['apps']})")
check(any("not discussed" in n["customer"] for n in unknown["notes"])
      and "Your own applications were not discussed" in cs.render_markdown(unknown, "customer"),
      "the summary says the apps were assumed")
check(not any("applications" in n["customer"] for n in small["notes"]), "apps.present no assumes nothing")
cpu_only, cpu_meta = cs.resolve({"apps": {"cpu_cores": 2}})
check(cpu_only["apps"]["memory_gib"] == 2 * cs.COEF["app_gib_per_core"]
      and cpu_meta["sources"]["apps.memory_gib"].startswith("derived")
      and any("memory was not given" in n["customer"] for n in cpu_meta["notes"]),
      f"CPU alone derives the memory at the stated ratio, and says so ({cpu_only['apps']})")
mem_only, _ = cs.resolve({"apps": {"memory_gib": 64, "services": 1}})
check(mem_only["apps"]["cpu_cores"] == 64 / cs.COEF["app_gib_per_core"], "memory alone derives the CPU")
zero_cpu = cs.demand(cs.resolve({"apps": {"cpu_cores": 0, "memory_gib": 8, "services": 4}})[0])
check(zero_cpu["apps"]["cpu_m"] >= 8 * cs.COEF["container_default_cpu_m"],
      f"a CPU of 0 still gets the LimitRange default per pod ({zero_cpu['apps']['cpu_m']:.0f}m)")
fp, _ = cs.resolve({"footprint": {"servers": 4, "vcpu_each": 8, "ram_gb_each": 32, "cpu_utilisation_percent": 25,
                                  "memory_utilisation_percent": 50}})
check(fp["apps"]["cpu_cores"] == 8 and fp["apps"]["present"] == "yes" and 59 < fp["apps"]["memory_gib"] < 60,
      f"the footprint derives the apps ({fp['apps']['cpu_cores']} cores, {fp['apps']['memory_gib']} GiB)")
check(raises({"apps": {"present": "no", "cpu_cores": 2}}, ["apps.present", "apps.cpu_cores"]),
      "apps.present no with app figures is refused")
check(cs.resolve({"apps": {"present": False}})[0]["apps"]["present"] == "no",
      "a bare YAML no (a boolean) is read as no")
# >>> one huge monolith pod forces a bigger node >>>
mono_raw = {"people": {"total": 30},
            "apps": {"cpu_cores": 8, "memory_gib": 28, "services": 1, "replicas_per_service": 1,
                     "largest_pod_cpu_cores": 6, "largest_pod_memory_gib": 24}}
mono = size(mono_raw)
mono_t = cs.type_by_name(mono["recommendation"]["type"])
check(mono["inputs"]["apps"]["shape"] == "monolith", "one service is a monolith (shape auto)")
check(mono_t["ram_gb"] >= 48, f"a 6 core / 24 GiB pod (30 GiB at month 12) needs a large node ({rec(mono)})")
mono_pod = checks_of(smallest, 3, mono_raw)["largest pod's memory fits one node"]
check(not mono_pod["ok"], f"on {smallest} the largest pod's memory does not fit ({mono_pod})")
check(any("Single-replica" in w for w in mono["warnings"]), "single-replica apps are warned about")
big = size({"people": {"total": 30, "growth_12m_percent": 0}, "nodes": {"cpu": "dedicated"},
            "apps": {"cpu_cores": 4, "memory_gib": 40, "services": 1, "replicas_per_service": 1}})
big_on_43 = checks_of("CCX43", 3, {"people": {"total": 30, "growth_12m_percent": 0}, "nodes": {"cpu": "dedicated"},
                                   "apps": {"cpu_cores": 4, "memory_gib": 40, "services": 1,
                                            "replicas_per_service": 1}})["largest pod's memory fits one node"]
check(rec(big) == ("CCX53", 3) and not big_on_43["ok"],
      f"a single 40 GiB pod does not fit a 64 GB node beside the platform after a node loss ({big_on_43}), "
      f"so a 128 GB one ({rec(big)})")
# A CPU-heavy, memory-light pod: the CPU check fails and shows cores, need above capacity.
heavy = checks_of(smallest, 3, {"people": {"total": 30}, "apps": {"cpu_cores": 7, "memory_gib": 0.5, "services": 1,
                                                                  "replicas_per_service": 1}})
hc = heavy["largest pod's CPU fits one node"]
check(not hc["ok"] and hc["unit"] == "cores" and hc["need"] > hc["capacity"] and "the customer's" in hc["why"]
      and heavy["largest pod's memory fits one node"]["unit"] == "GiB",
      f"a 7 core / 0.5 GiB pod fails on CPU, shown in cores ({hc['need']} > {hc['capacity']})")
check(mono["demand"]["apps"]["largest_pod_memory_mib"] == 24 * 1024 * 1.25, "the largest pod grows with the apps")
# The same load in many small pods passes the pod rule.
micro = size({"people": {"total": 30},
              "apps": {"cpu_cores": 8, "memory_gib": 28, "services": 20, "replicas_per_service": 2}})
check(micro["inputs"]["apps"]["shape"] == "microservices", "20 services are microservices (shape auto)")
check(micro["demand"]["apps"]["memory_gib"] > 28 and micro["demand"]["apps"]["pods"] == 40,
      f"the microservices pay a per-pod overhead ({micro['demand']['apps']})")
check(any("smaller than the average pod" in n["customer"]
          for n in cs.resolve({"apps": {"cpu_cores": 4, "services": 1, "replicas_per_service": 2,
                                        "largest_pod_cpu_cores": 0.1}})[1]["notes"]),
      "a largest pod smaller than the average pod is pointed out")
# >>> N-1 (ADR-0032): the lost node's own pods stay with it >>>
ded = {"people": {"total": 30}, "apps": NO_APPS, "nodes": {"cpu": "dedicated"}}
d_smallest = [t for t in cs.catalog("hcloud", "dedicated") if t["ram_gb"] >= 16][0]
n1 = checks_of(d_smallest["name"], 3, ded)
# The platform requests the average load of 50 people, which two 4 vCPU
# nodes do not hold. The arithmetic of a lost node is
# checked below, on the same demand.
check(not n1["CPU requests with one node down"]["ok"]
      and n1["CPU requests with one node down"]["need"] > n1["CPU requests with one node down"]["capacity"],
      f"{d_smallest['name']} x 3: the requests that move, the lost node's DaemonSets, static pods and "
      f"instance-manager left out, do not fit two nodes at the platform's requests "
      f"({n1['CPU requests with one node down']})")
check(not n1["CPU requests, fullest node, Longhorn upgrade room"]["ok"] and rec(size(ded))[0] != d_smallest["name"],
      f"{d_smallest['name']} fails on its fullest node's room for a Longhorn upgrade, so a larger type is picked "
      f"({n1['CPU requests, fullest node, Longhorn upgrade room']}, {rec(size(ded))})")
inp_ded, _ = cs.resolve(ded)
dm_ded = cs.demand(inp_ded)
full, _, _ = cs.requests(dm_ded, d_smallest, 3)
moved, _, per_node = cs.requests(dm_ded, d_smallest, 3, down=1)
check(abs(full - moved - per_node) < 1e-6 and per_node >= cs.COEF["platform_requests_node_cpu_m"],
      f"one node down leaves out exactly one node's per-node requests ({per_node:.0f}m)")
ded_all = size(ded | {"availability": {"tolerate_node_loss": False}})
check(not [c for c in ded_all["recommendation"]["checks"] if "node down" in c["name"]],
      "without tolerate_node_loss there are no node down checks")
check("One node down is **not** tolerated" in cs.render_markdown(ded_all)
      and "does **not** keep everything running" in cs.render_markdown(ded_all, "customer"),
      "the report says when a node loss is not tolerated")
check("One node down is **not** tolerated" not in cs.render_markdown(small), "and only then")
lost3 = cs.totals(cs.demand(cs.resolve({"apps": NO_APPS})[0]), 3, down=1)
lost5 = cs.totals(cs.demand(cs.resolve({"apps": NO_APPS})[0]), 5, down=1)
full5 = cs.totals(cs.demand(cs.resolve({"apps": NO_APPS})[0]), 4)
check(lost5["memory_mib"] == full5["memory_mib"] and lost3["memory_mib"] < cs.totals(
    cs.demand(cs.resolve({"apps": NO_APPS})[0]), 2)["memory_mib"],
      "a database instance waits only when fewer nodes are left than instances")
# >>> the requests count the platform at its use >>>
lab = {"people": {"total": 300, "growth_12m_percent": 0}, "apps": NO_APPS, "nodes": {"provider": "generic"}}
lab_inp, _ = cs.resolve(lab)
lab_req, _, _ = cs.requests(cs.demand(lab_inp), cs.type_by_name("6 vCPU / 24 GiB"), 3)
lab_checks = checks_of("6 vCPU / 24 GiB", 3, lab)
check(lab_req >= 16280 and not lab_checks["CPU requests, fullest node, Longhorn upgrade room"]["ok"],
      f"300 people on 3 x 6 vCPU request at least the 16280m measured, and the upgrade check fails as it did "
      f"({lab_req:.0f}m)")
# >>> the sign-in rush: more authentik pods are counted, and cap the headroom >>>
rush = size({"people": {"total": 300, "signin_rush_minutes": 0.5}})
r_dm = rush["demand"]
server = next(c for c in r_dm["components"] if c["name"] == "authentik server")
check(r_dm["burst"]["server_pods_needed"] > 2 and server["pods"] == r_dm["burst"]["server_pods_needed"]
      and server["memory_mib"] == 815 * server["pods"],
      f"a 30 s rush counts {r_dm['burst']['server_pods_needed']} authentik server pods and their memory")
check(any("web workers" in w for w in rush["warnings"]), "and warns of the connection budget")
default = size({"people": {"total": 100}, "apps": NO_APPS})
check(default["scaling"]["max_people_by_signin"] is not None
      and default["scaling"]["max_people"] <= default["scaling"]["max_people_by_signin"],
      f"the people headroom stops where the rush passes today's two server pods ({default['scaling']})")
storm = size({"people": {"total": 900}})
check(any("measured" in w for w in storm["warnings"]), "beyond 300 people the report warns of extrapolation")
huge = size({"people": {"total": 3000}})
check(huge["demand"]["users_memory_mib"] > 0 and "Indicative only" in cs.render_markdown(huge),
      "far beyond the measured range: memory grows per person, and the recommendation is marked indicative")
# >>> headroom in the interview's units >>>
ex = {"people": {"total": 120}, "git": {"developers": 40}, "apps": {"cpu_cores": 3, "memory_gib": 6, "services": 4},
      "databases": {"count": 1, "size_gb": 20}}
ex_r = size(ex)
t_ex, n_ex = cs.type_by_name(ex_r["recommendation"]["type"]), ex_r["recommendation"]["nodes"]
more = ex_r["scaling"]["extra_app_cpu_cores"]
grown, _ = cs.resolve(ex | {"apps": ex["apps"] | {"cpu_cores": 3 + more}})
too_much, _ = cs.resolve(ex | {"apps": ex["apps"] | {"cpu_cores": 3 + more + 1}})
check(cs.fits(t_ex, n_ex, cs.demand(grown), grown) and not cs.fits(t_ex, n_ex, cs.demand(too_much), too_much),
      f"'{more:g} more app cores' can be added to apps.cpu_cores as it is, and a core more does not fit")
more_m = ex_r["scaling"]["extra_app_memory_gib"]
grown_m, _ = cs.resolve(ex | {"apps": ex["apps"] | {"memory_gib": 6 + more_m}})
check(cs.fits(t_ex, n_ex, cs.demand(grown_m), grown_m), f"'{more_m:g} GiB more' fits added to apps.memory_gib")
devs_given = size(ex)["scaling"]["max_people"]
devs_derived = size(ex | {"git": {"developers": None}})["scaling"]["max_people"]
check(abs(devs_given - devs_derived) <= 30, f"developers given scale with the people in the headroom "
      f"({devs_given} given, {devs_derived} derived)")
check(ex_r["scaling"]["max_people"] % 10 == 0, "the people headroom is rounded")
check(ex_r["sensitivity"] and "type" in ex_r["sensitivity"], "a sensitivity line on per-person CPU")
# >>> defaults are reported >>>
empty_inputs, empty_meta = cs.resolve({})
check("people.total" in empty_meta["defaults_used"] and "apps.cpu_cores" in empty_meta["defaults_used"]
      and "availability.tolerate_node_loss" in empty_meta["defaults_used"],
      "an empty interview reports its defaults")
given_inputs, given_meta = cs.resolve({"people": {"total": 120}, "git": {"developers": 40}})
check("people.total" not in given_meta["defaults_used"] and "git.developers" not in given_meta["defaults_used"]
      and "people.signins_per_person_day" in given_meta["defaults_used"], "a field given is not reported as a default")
check(given_inputs["git"]["developers"] == 40 and empty_inputs["git"]["developers"] > 0,
      "developers default from the people, unless given")
report = cs.render_markdown(size({"people": {"total": 120}}))
check("## Defaults used" in report and "`people.signins_per_person_day`" in report,
      "the report lists the defaults it used")
check(not any(ch in report for ch in "\u2013\u2014"), "the report has no en or em dash")
check(report.startswith("# Starting size\n"), "no name: the title is just Starting size")
summary = cs.render_markdown(size({"people": {"total": 120}}), "customer")
check("# Operator appendix" in report and "# Operator appendix" not in summary
      and not any(w in summary for w in ("ADR", "Hetzner's current", "COEF", "docs/", "unconfirmed")),
      "the customer summary carries no internal references; the appendix holds them")
named = cs.render_markdown(size({"customer": {"name": "A | B"}, "apps": NO_APPS}))
check("| `customer.name` | A \\| B |" in named, "a | in a value is escaped in the Inputs table")
# The template is the interview with nothing filled in.
tmpl = yaml.safe_load(TEMPLATE.read_text())
t_inputs, t_meta = cs.resolve(tmpl)
check(t_inputs == empty_inputs and t_meta["defaults_used"] == empty_meta["defaults_used"],
      "examples/sizing-interview.yaml is the interview with nothing filled in: every field takes its default")
tmpl_lines, tmpl_section = {}, None
for ln in TEMPLATE.read_text().splitlines():
    if ln[:1].isalpha():
        tmpl_section = ln.rstrip(":")
    elif "# default" in ln:
        tmpl_lines[f"{tmpl_section}.{ln.split(':')[0].strip()}"] = ln.replace('"', "")
tmpl_wrong = [f.path for f in cs.FIELDS if not f.derived
              and f"# default {str(f.default).lower()}" not in tmpl_lines.get(f.path, "")]
check(not tmpl_wrong, f"the template's comment on each field gives the tool's default ({tmpl_wrong})")
check(sorted(f.path for f in cs.FIELDS) == sorted(f"{s}.{k}" for s, v in tmpl.items() for k in v),
      "the template has every field of the tool, and no other")
# >>> growth, storage, CI >>>
grown_p = size({"people": {"total": 100, "growth_12m_percent": 100}, "databases": {"count": 2}})
flat_p = size({"people": {"total": 100, "growth_12m_percent": 0}, "databases": {"count": 2}})
check(grown_p["demand"]["total"]["cpu_cores"] > flat_p["demand"]["total"]["cpu_cores"]
      and grown_p["demand"]["databases"]["memory_mib"] > flat_p["demand"]["databases"]["memory_mib"]
      and grown_p["storage"]["parts_gib"]["forgejo"] > flat_p["storage"]["parts_gib"]["forgejo"],
      "growth raises the demand, the databases and the Git storage sized for")
big_disk = size({"people": {"total": 50}, "apps": {"cpu_cores": 1, "storage_gb": 600}})
check(big_disk["storage"]["data_volume_gb"] > 5 * small["storage"]["data_volume_gb"]
      and small["storage"]["data_volume_gb"] >= 100,
      f"600 GB of customer data grows the data Volume far past the platform's own (at least the 100 GB default; "
      f"{small['storage']['data_volume_gb']} GB with the second Prometheus volume) ({big_disk['storage']})")
st = big_disk["storage"]
usable = 1 - cs.COEF["longhorn_free_share"] - cs.COEF["ext4_reserved_share"]
check(st["data_volume_gb"] >= st["per_node_gib"] / usable * cs.GB_PER_GIB,
      f"the Volume in GB covers the GiB it must hold ({st['per_node_gib']} GiB, {st['data_volume_gb']} GB)")
# Longhorn's two limits on a disk (platform/longhorn/README.md, "Disk
# space") are the HelmRelease's, and the promised one is not the tighter:
# every claim at its full size fits what Longhorn lets a disk promise.
_lh = next(d for d in yaml.safe_load_all((ROOT / "platform/longhorn/helmrelease.yaml").read_text())
           if d and d.get("kind") == "HelmRelease")["spec"]["values"]["defaultSettings"]
_promise = (1 - cs.COEF["longhorn_reserved_share"]) * cs.COEF["longhorn_overprovisioning"]
check(_lh.get("storageMinimalAvailablePercentage") == round(cs.COEF["longhorn_free_share"] * 100)
      and _lh.get("storageOverProvisioningPercentage") == round(cs.COEF["longhorn_overprovisioning"] * 100)
      and "storageReservedPercentageForDefaultDisk" not in _lh and cs.COEF["longhorn_reserved_share"] == 0.30
      and _promise >= usable,
      f"sizing's Longhorn limits are the HelmRelease's, and a disk may promise more than the {usable:.0%} sized for "
      f"({_promise:.0%})")
ci = size({"people": {"total": 50}, "apps": NO_APPS, "ci": {"concurrent_jobs": 4}})
check(ci["demand"]["ci"]["cpu_m"] >= 4 * 2000 and not any("CI" in n["operator"] for n in ci["notes"]),
      "CI jobs in the cluster are counted")
check(any("CI runner capacity is not included" in n["operator"] for n in small["notes"]),
      "without the CI questions the report says CI is not included")
# >>> rough numbers and ranges >>>
rough, rough_meta = cs.resolve({"people": {"total": "100-200"}, "git": {"developers": "~50"},
                                "apps": {"cpu_cores": "1.5k", "memory_gib": {"low": 2, "high": 4}}})
check(rough["people"]["total"] == 200 and rough_meta["ranges"]["people.total"] == (100, 200)
      and rough["git"]["developers"] == 50 and rough["apps"]["cpu_cores"] == 1500 and rough["apps"]["memory_gib"] == 4,
      "rough numbers and ranges are read, sized on the high end")
ranged = size({"people": {"total": "100-300"}, "apps": NO_APPS})
check(ranged["low_end"] and ranged["low_end"]["type"], f"the low end of a range is sized too ({ranged['low_end']})")
check(cs.resolve({"people": {"total": "200"}})[0]["people"]["total"] == 200
      and cs.resolve({"people": {"total": "2e2"}})[0]["people"]["total"] == 200, "a quoted number or 2e2 is a number")
# >>> invalid input is refused with the field's name >>>
check(raises({"people": {"totl": 3}}, ["people.totl"]), "an unknown field is refused")
check(raises({"peeple": {}}, ["peeple"]), "an unknown section is refused")
check(raises({"people": {"total": -5}}, ["people.total"]), "a negative number is refused")
check(raises({"people": {"total": "many"}}, ["people.total", "range"]), "text where a number belongs is refused")
check(raises({"people": {"total": "300-100"}}, ["people.total", "low to high"]), "a backward range is refused")
check(raises({"people": {"total": float("nan")}}, ["people.total", "finite"]), "NaN is refused with the field")
check(raises({"people": {"total": float("inf")}}, ["people.total", "finite"]), "infinity is refused with the field")
check(raises({"people": {"growth_12m_percent": float("nan")}}, ["people.growth_12m_percent"]), "NaN in a float field")
check(raises({"people": {"total": 2.5}}, ["people.total", "whole"]), "a fraction in a whole-number field is refused")
check(raises({"apps": {"shape": "blob"}}, ["apps.shape"]), "an unknown shape is refused")
check(raises({"availability": {"tolerate_node_loss": "maybe"}}, ["availability.tolerate_node_loss"]),
      "a non-boolean availability is refused")
check(raises({"apps": {"cpu_cores": 2, "largest_pod_cpu_cores": 4}}, ["largest_pod_cpu_cores"]),
      "a largest pod above the apps' total is refused")
check(raises({"nodes": {"provider": "aws"}}, ["nodes.provider"]), "an unknown provider is refused")
check(raises({"nodes": {"min_nodes": 4}}, ["nodes.min_nodes", "odd"]), "an even node count is refused")
check(raises(["people"], ["mapping"]), "an interview that is not a mapping is refused")
nine = size({"apps": NO_APPS, "nodes": {"min_nodes": 9}})
check(nine["scaling"]["horizontal"]["nodes"] is None and "past 9 nodes nothing was checked" in cs.render_markdown(nine),
      "at 9 nodes no larger node count is proposed")
top = size({"apps": {"memory_gib": 64, "services": 1, "replicas_per_service": 1},
            "nodes": {"cpu": "dedicated"}, "people": {"total": 2000}})
check(top["scaling"]["bigger_type"] is None and "rescale to" not in cs.render_markdown(top),
      f"the largest type of its line is never told to rescale to itself ({rec(top)})")
fsn = cs.resolve({"nodes": {"location": "fsn1"}})[1]
check(any("NBG1" in n["operator"] for n in fsn["notes"]), "fsn1 with shared vCPU is warned about")
# >>> the command line >>>
with tempfile.TemporaryDirectory() as d:
    f = Path(d) / "i.yaml"
    f.write_text("people:\n  total: 80\napps:\n  cpu_cores: 4\n  memory_gib: 8\n  services: 6\n")
    rc, out, err = run(str(f))
    check(rc == 0 and out.startswith("# Starting size") and "## Summary" in out and "# Operator appendix" in out,
          f"Markdown to stdout {err}")
    rc, out, err = run(str(f), "--audience", "customer")
    check(rc == 0 and "## Summary" in out and "Operator appendix" not in out, f"--audience customer {err}")
    rc, out, err = run(str(f), "--json")
    data = json.loads(out) if rc == 0 else {}
    check(rc == 0 and data.get("recommendation", {}).get("nodes") == 3, f"--json prints the result as JSON {err}")
    jf = Path(d) / "i.json"
    jf.write_text(json.dumps({"people": {"total": 80}}))
    rc, out, err = run(str(jf), "--json")
    check(rc == 0 and json.loads(out)["inputs"]["people"]["total"] == 80, f"a JSON interview is read too {err}")
    rc, out, err = run("-", stdin="people: {total: 40}\n")
    check(rc == 0 and "40" in out, "the interview from stdin with -")
    f.write_text("people:\n  total: -1\n")
    rc, out, err = run(str(f))
    check(rc == 2 and "people.total" in err and not out, f"invalid input: exit 2, the field on stderr ({err.strip()})")
    f.write_text("people:\n  total: .nan\n")
    rc, out, err = run(str(f))
    check(rc == 2 and "people.total" in err and "Traceback" not in err, f"NaN: exit 2, no traceback ({err.strip()})")
    f.write_text("people:\n  total: 10\n  total: 20\n")
    rc, out, err = run(str(f))
    check(rc == 2 and "twice" in err, f"a key given twice is refused ({err.strip()})")
    rc, out, err = run(str(Path(d) / "missing.yaml"))
    check(rc == 2 and "missing.yaml" in err, "a missing file: exit 2")
    rc, out, err = run(str(f), "--save", str(Path(d) / "x.yaml"))
    check(rc == 2 and "--interactive" in err, "--save without --interactive is refused")
    # Answers: name, total ~60 (rough), peak share, growth "lots" (wrong, asked again) then 30, sign-ins 12.
    rc, out, err = run("--interactive", "--json", stdin="\n~60\n\nlots\n30\n12\n" + "\n" * 60)
    data = json.loads(out) if rc == 0 else {}
    check(rc == 0 and data["inputs"]["people"]["total"] == 60 and data["inputs"]["people"]["growth_12m_percent"] == 30
          and data["inputs"]["people"]["signins_per_person_day"] == 12 and "people.total" in err,
          f"--interactive asks on stderr, takes the answers on stdin, asks again after a bad one "
          f"{'' if rc == 0 else err[-300:]}")
    saved = Path(d) / "saved.yaml"
    rc, out, err = run("--interactive", "--save", str(saved), stdin="\n70\n" + "\n" * 60)
    check(rc == 0 and yaml.safe_load(saved.read_text()) == {"people": {"total": 70}},
          f"--save writes only the answers given {'' if saved.exists() else err}")
    # Gates: no Git, no CI, no apps, no databases skip their sections.
    rc, out, err = run("--interactive", "--json", stdin="\n50\n\n\n\n\n0\n0\nno\n0\n" + "\n" * 60)
    check(rc == 0 and "git.pushes_per_developer_day" not in err and "apps.cpu_cores" not in err
          and "footprint.servers" not in err and "databases.size_gb" not in err and "nodes.min_nodes" not in err,
          "a section's first answer skips it, and the operator's settings wait for --all")
    rc, out, err = run("--interactive", "--all", "--json", stdin="\n" * 80)
    check(rc == 0 and "nodes.min_nodes" in err, "--all asks the operator's settings too")
    rc, out, err = run(str(TEMPLATE))
    check(rc == 0, f"the template runs as it is {err}")

# A cut short interview keeps its answers: Ctrl-C after two answers.


class _Interrupting(io.StringIO):
    def readline(self, *a):
        line = super().readline(*a)
        if not line:
            raise KeyboardInterrupt
        return line


with tempfile.TemporaryDirectory() as d:
    saved = Path(d) / "partial.yaml"
    old_in, old_err = sys.stdin, sys.stderr
    sys.stdin, sys.stderr = _Interrupting("Acme\n45\n"), io.StringIO()
    try:
        rc = cs.main(["--interactive", "--save", str(saved)])
    finally:
        sys.stdin, sys.stderr = old_in, old_err
    check(rc == 130 and yaml.safe_load(saved.read_text()) == {"customer": {"name": "Acme"}, "people": {"total": 45}},
          "Ctrl-C mid-interview saves the answers so far")

sys.exit(1 if FAILED else 0)
