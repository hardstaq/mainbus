#!/usr/bin/env python3
"""The dependency licence check of mainbus lint: every dependency's licence
must be one MainBus, under AGPL-3.0-only, may combine with.

    uv run python scripts/licence_check.py [--cargo CARGO]

It reads, with the standard library only:

- the Rust packages of cli/ and rust/, from `cargo metadata --format-version 1
  --locked --offline --filter-platform <host>` (mainbus lint runs it after
  clippy, which has fetched every crate; CARGO names the pinned cargo);
- the Python packages of uv.lock that are installed in the environment it
  runs in (uv run: the project's), from their metadata: License-Expression,
  else the License field, else the trove classifiers.

A licence expression passes when it is allowed as a whole: every side of an
AND, one side of an OR, the licence before a WITH. A licence it does not
know fails as unknown, so a new one is a decision, made here, not a silent
pass. Each workspace package of cli/ and rust/ must say AGPL-3.0-only.
Exit 0 when everything passes, 1 with one line per finding otherwise.
"""

import argparse
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWN = "AGPL-3.0-only"

# Licences whose code may be combined with AGPL-3.0 code and distributed
# under it (the FSF's list of GPLv3-compatible licences). GPL-2.0 alone
# is not: only its -or-later form, which allows GPL-3.0; LGPL-2.0-or-later
# likewise allows LGPL-2.1 and later (libvirt-python, the libvirt extra).
ALLOWED = {
    "0BSD", "AGPL-3.0", "AGPL-3.0-only", "AGPL-3.0-or-later", "Apache-2.0", "BSD-2-Clause",
    "BSD-3-Clause", "BSL-1.0", "CC0-1.0", "GPL-2.0-or-later", "GPL-2.0+", "GPL-3.0", "GPL-3.0-only",
    "GPL-3.0-or-later", "GPL-3.0+", "ISC", "LGPL-2.0-or-later", "LGPL-2.0+", "LGPL-2.1", "LGPL-2.1-only", "LGPL-2.1-or-later",
    "LGPL-2.1+", "LGPL-3.0", "LGPL-3.0-only", "LGPL-3.0-or-later", "LGPL-3.0+", "MIT", "MIT-0",
    "MPL-2.0", "PSF-2.0", "Unicode-3.0", "Unicode-DFS-2016", "Zlib",
}
# Known and incompatible, so reported as such rather than as unknown.
INCOMPATIBLE = {
    "GPL-2.0", "GPL-2.0-only", "LGPL-2.0-only", "EPL-1.0", "CDDL-1.0", "CDDL-1.1", "SSPL-1.0",
    "BUSL-1.1", "CC-BY-NC-4.0", "CC-BY-NC-SA-4.0", "CC-BY-ND-4.0", "Commons-Clause", "JSON",
    "OpenSSL", "4-Clause-BSD", "BSD-4-Clause", "Proprietary",
}
# Python metadata that is no SPDX expression: the License field's common
# names and the trove classifiers, mapped to SPDX. "BSD License" does not
# say which BSD: it is taken as BSD-3-Clause, the common one.
NAMES = {
    "mit": "MIT", "mit license": "MIT", "bsd": "BSD-3-Clause", "bsd license": "BSD-3-Clause",
    "bsd-3-clause": "BSD-3-Clause", "new bsd license": "BSD-3-Clause", "apache 2.0": "Apache-2.0",
    "apache-2.0": "Apache-2.0", "apache license 2.0": "Apache-2.0", "apache license, version 2.0": "Apache-2.0",
    "apache software license": "Apache-2.0", "isc": "ISC", "isc license": "ISC", "isc license (iscl)": "ISC",
    "mozilla public license 2.0 (mpl 2.0)": "MPL-2.0", "mpl-2.0": "MPL-2.0", "mpl 2.0": "MPL-2.0",
    "python software foundation license": "PSF-2.0", "gnu general public license v3 (gplv3)": "GPL-3.0-only",
    "gnu general public license v3 or later (gplv3+)": "GPL-3.0-or-later",
    "lgpl-v2.0-or-later": "LGPL-2.0-or-later",
    "gnu lesser general public license v3 (lgplv3)": "LGPL-3.0-only",
    "gnu lesser general public license v3 or later (lgplv3+)": "LGPL-3.0-or-later",
    "gnu affero general public license v3": "AGPL-3.0-only",
    "gnu affero general public license v3 or later (agplv3+)": "AGPL-3.0-or-later",
    "the unlicense (unlicense)": "Unlicense", "zlib/libpng license": "Zlib",
}

# Python packages whose licence fails the rules above but that were
# reviewed and accepted, each with the reason and the exact licence seen:
# if the licence changes, the package fails again. Tools of the tests only,
# never distributed with MainBus nor linked into it, are the only kind.
REVIEWED_PYTHON = {
    "regex": ("Apache-2.0 AND CNRI-Python",
              "a dependency of cfn-lint in the aws-test group (tests/aws_stub): a test tool, run as a separate "
              "program, never distributed with MainBus"),
}

TOKEN = re.compile(r"\(|\)|[^\s()]+")


def _tokens(expr):
    # The legacy "MIT/Apache-2.0" of older crates means OR.
    return TOKEN.findall(expr.replace("/", " OR "))


def evaluate(expr):
    """(passes, [licences that fail]) for an SPDX expression; ValueError if it does not parse."""
    toks = _tokens(expr)
    pos = 0

    def peek():
        return toks[pos] if pos < len(toks) else None

    def take():
        nonlocal pos
        pos += 1
        return toks[pos - 1]

    def primary():
        t = peek()
        if t is None:
            raise ValueError(f"unexpected end of {expr!r}")
        take()
        if t == "(":
            v = disjunction()
            if peek() != ")":
                raise ValueError(f"unbalanced parenthesis in {expr!r}")
            take()
            return v
        if t in (")", "AND", "OR", "WITH"):
            raise ValueError(f"unexpected {t!r} in {expr!r}")
        if peek() == "WITH":
            take()
            if peek() in (None, "(", ")", "AND", "OR", "WITH"):
                raise ValueError(f"WITH without an exception in {expr!r}")
            take()
        return (t in ALLOWED, [] if t in ALLOWED else [t])

    def conjunction():
        ok, bad = primary()
        while peek() == "AND":
            take()
            o, b = primary()
            ok, bad = ok and o, bad + b
        return ok, bad

    def disjunction():
        ok, bad = conjunction()
        while peek() == "OR":
            take()
            o, b = conjunction()
            ok, bad = ok or o, bad + b
        return ok, [] if ok else bad

    if not toks:
        raise ValueError("empty licence expression")
    result = disjunction()
    if pos != len(toks):
        raise ValueError(f"trailing {toks[pos]!r} in {expr!r}")
    return result


def verdict(expr):
    """None when expr passes, else why it fails."""
    if not expr or not expr.strip():
        return "no licence declared (unknown)"
    try:
        ok, bad = evaluate(expr)
    except ValueError as e:
        return f"unknown: {e}"
    if ok:
        return None
    kind = "incompatible" if all(b in INCOMPATIBLE for b in bad) else "unknown"
    return f"{kind}: {', '.join(sorted(set(bad)))} in {expr!r}"


def cargo_findings(meta, where):
    """Findings of one `cargo metadata` document; where is cli/ or rust/."""
    members = set(meta.get("workspace_members") or [])
    out = []
    for p in sorted(meta.get("packages") or [], key=lambda p: (p["name"], p["version"])):
        label = f"cargo {where}: {p['name']} {p['version']}"
        if p["id"] in members:
            if p.get("license") != OWN:
                out.append(f"{label}: a MainBus package must say license = \"{OWN}\" (it says {p.get('license')!r})")
            continue
        why = verdict(p.get("license") or "")
        if why:
            out.append(f"{label}: {why}")
    return out


def python_licence(meta):
    """The SPDX expression of a distribution's metadata, or "" when none can be read."""
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    field = (meta.get("License") or "").strip()
    if field:
        first = field.splitlines()[0].strip()
        if first.lower() in NAMES:
            return NAMES[first.lower()]
        if verdict(first) is None:
            return first
    found = []
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License ::"):
            name = c.split("::")[-1].strip().lower()
            if name in NAMES:
                found.append(NAMES[name])
            elif name not in ("osi approved",):
                found.append(c.split("::")[-1].strip().replace(" ", "-"))
    return " OR ".join(found)


def locked_python_names(lock_text):
    return sorted({p["name"] for p in tomllib.loads(lock_text).get("package", [])
                   if p.get("source", {}).get("virtual") is None and p.get("source", {}).get("editable") is None})


def python_findings(names, find=importlib.metadata.distribution, reviewed=None):
    """(findings, checked, not installed) for the locked names."""
    reviewed = REVIEWED_PYTHON if reviewed is None else reviewed
    out, checked, missing = [], 0, 0
    for name in names:
        try:
            meta = find(name).metadata
        except importlib.metadata.PackageNotFoundError:
            missing += 1
            continue
        checked += 1
        expr = python_licence(meta)
        why = verdict(expr)
        if why and name in reviewed and reviewed[name][0] == expr:
            print(f"licence check: python: {name} {meta.get('Version')}: {expr}, accepted: {reviewed[name][1]}")
        elif why:
            out.append(f"python: {name} {meta.get('Version')}: {why}")
    return out, checked, missing


def cargo_metadata(cargo, crate_dir):
    host = next((ln.split(":", 1)[1].strip() for ln in subprocess.run(
        [cargo, "-vV"], capture_output=True, text=True, check=True).stdout.splitlines()
        if ln.startswith("host:")), None)
    cmd = [cargo, "metadata", "--format-version", "1", "--locked", "--offline"]
    if host:
        cmd += ["--filter-platform", host]
    r = subprocess.run(cmd, cwd=crate_dir, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{' '.join(cmd)} in {crate_dir.name}/ failed (run mainbus rust-lint first, it fetches "
                           f"the crates): {r.stderr.strip()}")
    return json.loads(r.stdout)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cargo", default=os.environ.get("CARGO", "cargo"), help="the cargo to run (default: $CARGO)")
    a = p.parse_args(argv)
    findings, crates = [], 0
    for d in ("cli", "rust"):
        try:
            meta = cargo_metadata(a.cargo, ROOT / d)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
            print(f"licence check: {e}", file=sys.stderr)
            return 1
        crates += len(meta.get("packages") or [])
        findings += cargo_findings(meta, f"{d}/")
    py, checked, missing = python_findings(locked_python_names((ROOT / "uv.lock").read_text()))
    findings += py
    for f in findings:
        print(f"licence check: {f}")
    print(f"licence check: {crates} Rust packages, {checked} Python packages ({missing} locked but not installed "
          f"here, not checked): {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
