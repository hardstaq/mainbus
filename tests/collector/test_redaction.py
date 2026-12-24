"""Credentials in logs are redacted by the collector (platform/monitoring-collector/README.md). Part of mainbus test.

Pushes the fake lines of samples/redaction.json through the loki.process
blocks "pod_logs" and "redact" of platform/monitoring-collector/config.alloy,
as they are (cut out of the file, no copy), with the pinned Alloy
(alloy_harness.py: toolchain.workstation.alloy of the release file, from
mainbus tools), and reads what comes out of a loki.echo. It proves:

- every line comes out exactly once, but the one the config drops (Loki's
  cache generation noise, which does not come out at all);
- a line with a secret comes out as the expected line, byte for byte: the key
  stays, only the value is replaced by <redacted>, JSON stays JSON; and no
  fake value is anywhere in what comes out (line, labels, structured
  metadata);
- a line without a secret comes out byte for byte as it went in; the
  documented over-redactions (a harmless ?state=Running) are listed in a group
  of their own, so their cost is visible;
- the stream labels and the structured metadata are what pod_logs makes of
  them without the redaction (pod moved off the stream into structured
  metadata; journal lines keep theirs);
- the journal's lines are redacted too, through a journal source that this
  harness wires to redact by itself: that config.alloy's own
  loki.source.journal "node" forwards only to redact is proven by the static
  checks of tests/render/validate.py, not here;
- a token split over a CRI P and an F partial at 16 KiB is redacted, and so is
  one at the end of a 65 KB line, and one across the 100th of 131 partials (2 MB);
- an expression Alloy cannot compile (RE2: a lookahead) is refused at reload
  (HTTP 400) and the old pipeline keeps redacting;
- the check itself bites: a rule that puts the key in the group, instead of
  the value, fails the same comparison;
- config.alloy is `alloy fmt` clean.

Without the pinned alloy this test fails, it never skips (tests/README.md).
"""

import json
import sys
import time
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alloy_harness as h  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = json.loads((ROOT / "tests/collector/samples/redaction.json").read_text())
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


def pod_labels(sample):
    """The stream labels pod_logs leaves: pod moves to structured metadata, the CRI stage adds stream."""
    return {**{k: v for k, v in sample["labels"].items() if k != "pod"}, "stream": "stdout"}


def accepted_lines(sample):
    return [sample["expected"]] + sample.get("also_expected", [])


def problems(sample, out, check_labels=True):
    """What is wrong with the output for one sample (a list of messages)."""
    bad = []
    mine = [e for e in out if e.line in accepted_lines(sample)]
    if len(mine) != 1:
        bad.append(f"the expected line came out {len(mine)} times (not once)")
        return bad
    e = mine[0]
    if check_labels:
        if sample.get("journal"):
            want_labels, want_sm = sample["labels"], {}
        else:
            want_labels, want_sm = pod_labels(sample), {"pod": sample["labels"]["pod"]}
        if e.labels != want_labels:
            bad.append(f"labels {e.labels} (want {want_labels})")
        if e.structured_metadata != want_sm:
            bad.append(f"structured metadata {e.structured_metadata} (want {want_sm})")
    if sample.get("secrets") and sample["expected"].startswith("{"):
        try:
            json.loads(e.line)
        except ValueError:
            bad.append("the line is not JSON any more")
    return bad


def leaks(entries, samples):
    """(sample name, secret) for every fake value found anywhere in the output."""
    found = []
    for s in samples:
        for sec in s.get("secrets", []):
            for e in entries:
                if sec in e.line or any(sec in v for v in e.labels.values()) \
                        or any(sec in str(v) for v in e.structured_metadata.values()):
                    found.append((s["name"], len(sec), sec[:2]))
                    break
    return found


def main():
    t0 = time.monotonic()
    try:
        blocks = h.production_blocks()
        alloy = h.Alloy(blocks)
    except h.Unavailable as e:
        check(False, f"the pinned alloy is there ({e}; mainbus tools)")
        return 1
    except ValueError as e:
        check(False, f"config.alloy has the blocks loki.process pod_logs and redact ({e})")
        return 1
    must, passing = SAMPLES["must_redact"], SAMPLES["must_pass"]
    accepted, dropped = SAMPLES["accepted_over_redaction"], SAMPLES["dropped"]
    every = must + accepted
    with alloy as a:
        print(f"     alloy ({a.backend[0]}) up in {a.startup_seconds:.2f}s")
        pods = [s for s in must + passing + accepted + dropped if not s.get("journal")]
        journal = [s for s in must + passing if s.get("journal")]
        out = a.push([(s["labels"], s["line"]) for s in pods])
        out += a.push([(s["labels"], s["line"]) for s in journal], journal=True)
        check(len(out) == len(pods) + len(journal) - len(dropped),
              f"every line comes out once, the dropped ones not ({len(out)} of {len(pods) + len(journal)} - {len(dropped)})")
        check(len({e.line for e in out}) == len(out), "no line comes out twice")

        print(f"     {len(must)} lines with a secret")
        for s in must:
            bad = problems(s, out)
            check(not bad, f"{s['name']}: the line is kept and only the value is replaced {bad or ''}")
        check(not leaks(out, every), f"no fake value anywhere in the output ({leaks(out, every)})")

        for s in passing:
            n = [e for e in out if e.line == s["line"]]
            ok = len(n) == 1
            if ok:
                want = (s["labels"], {}) if s.get("journal") else (pod_labels(s), {"pod": s["labels"]["pod"]})
                ok = (n[0].labels, n[0].structured_metadata) == want
            check(ok, f"untouched, with its labels: {s['name']}")

        print(f"     {len(accepted)} documented over-redactions")
        for s in accepted:
            bad = problems(s, out)
            check(not bad, f"accepted over-redaction ({s['note']}): {s['name']} {bad or ''}")

        for s in dropped:
            check(not any(("cache generation" in e.line or "GetCacheGenNumbers" in e.line) for e in out
                          if e.labels.get("container") == "loki" and e.labels.get("namespace") == "mainbus-monitoring"),
                  f"dropped: {s['name']}")

        # a token split over CRI partials (stage.cri joins P lines before the redaction), at 16 KiB
        head, tail = "GET /", "?flow_token=FAKESPLIT0123456789abcdef&next=%2F"
        line = head + "a" * (16384 - len(head) - len("?flow_token=") - 10) + tail
        cut = line.index("FAKESPLIT") + 10
        assert cut == 16384
        labels = {"namespace": "mainbus-authentik", "app": "authentik", "container": "server", "pod": "authentik-server-0",
                  "job": "kubernetes-pods", "node": "node-1"}
        got = a.push([(labels, h.cri(line[:cut], flag="P")), (labels, h.cri(line[cut:], flag="F"))], raw=True)
        check([e.line for e in got] == [line.replace("FAKESPLIT0123456789abcdef", "<redacted>")],
              f"a token split over a CRI P and an F partial at 16 KiB is redacted (one line of {len(got)})")
        big = "GET /" + "a" * 65000 + "?flow_token=FAKEBIGLINE0123456789"
        got = a.push([(labels, big)])
        check([e.line for e in got] == [big.replace("FAKEBIGLINE0123456789", "<redacted>")],
              "a 65 KB line with the token at its end is redacted")

        # stage.cri on the pinned Alloy joins the partial lines of a container's line however many there are (130 of
        # 16 KiB here, 2 MB): the README once said it flushed after 100, and a token across that boundary leaked
        part = 16384
        tok = "?flow_token=FAKEHUNDRED0123456789abcdef&next=%2F"
        body = "GET /" + "b" * (100 * part - 5 - 20) + tok + "c" * (30 * part)
        cut = body.index("FAKEHUNDRED") + 12
        assert 100 * part - 12 < cut < 100 * part + 12, cut
        cuts = list(range(part, len(body), part))
        cuts = [c for c in cuts if c != 100 * part] + [cut]  # the 100th boundary is moved into the token
        cuts = sorted(set(cuts))
        pieces = [body[i:j] for i, j in zip([0] + cuts, cuts + [len(body)])]
        raw_lines = [(labels, h.cri(x, flag="P" if n < len(pieces) - 1 else "F")) for n, x in enumerate(pieces)]
        start = len(a.entries)
        a.push(raw_lines, raw=True, timeout=60)
        for _ in range(200):  # the joined line of 2 MB leaves after the sentinel of another stream
            got = [e for e in a.entries[start:] if e.line.startswith("GET /bbbb")]
            if got:
                break
            time.sleep(0.1)
        check([e.line for e in got] == [body.replace("FAKEHUNDRED0123456789abcdef", "<redacted>")],
              f"{len(pieces)} CRI partials ({len(body) / 1e6:.1f} MB) are joined into one line and a token across the 100th boundary is redacted (one line of {len(got)})")

        # the comparison bites: a rule that redacts the key, not the value, is caught
        pod_logs, redact = blocks
        key_group = r'''([^\s"\\,;&}]{5,}[^\s"'\\,;&}])'''
        # R2's value is a group in four places (a quoted value in \", ", ' and the unquoted one): all four lose it
        quoted_groups = [('\\\\"((?:', '\\\\"(?:(?:'), ('"((?:[^"\\\\]|\\\\.)', '"(?:(?:[^"\\\\]|\\\\.)'),
                         ("'((?:[^'", "'(?:(?:[^'")]
        mutated = redact.replace("(?:flow_token|", "(flow_token|").replace(key_group, "(?:" + key_group[1:])
        for was, now in quoted_groups:
            mutated = mutated.replace(was, now)
        check(mutated != redact, "the mutation changes the redact block")
        a.reload((pod_logs, mutated))
        structured = [s for s in must if s["name"] in ("JSON access_token", 'JSON {"client_secret": ...}')]
        got = a.push([(s["labels"], s["line"]) for s in structured])
        check(all(problems(s, got) for s in structured) and bool(structured),
              "a mutation (the key in the group, not the value) is caught by the same comparison")
        a.reload(blocks)
        got = a.push([(s["labels"], s["line"]) for s in structured])
        check(not any(problems(s, got) for s in structured), "the pipeline reloaded from config.alloy redacts again")

        # Alloy refuses an expression it cannot compile and keeps the old pipeline
        bad_stage = "\n\tstage.replace {\n\t\texpression = `a(?=b)(c)`\n\t\treplace    = \"x\"\n\t}\n"
        broken = redact.replace("\n", bad_stage, 1)
        try:
            a.reload((pod_logs, broken))
            refused = False
        except urllib.error.HTTPError as e:
            refused = e.code == 400
        check(refused, "a lookahead in an expression is refused at reload (HTTP 400, RE2)")
        s = structured[0]
        got = a.push([(s["labels"], s["line"])])
        check(not problems(s, got), "the old pipeline keeps running, still redacting, after a refused reload")
    print(f"     {time.monotonic() - t0:.1f}s in all")
    r = h.alloy_cli(["fmt", "--test", "-"], stdin=h.PRODUCTION_CONFIG.read_text())
    check(r.returncode == 0, f"config.alloy is alloy fmt clean ({r.stderr.strip()[:200]})")
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
