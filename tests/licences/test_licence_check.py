"""The dependency licence check, offline. Part of mainbus test.

scripts/licence_check.py runs in mainbus lint against the real cargo
metadata and the project's Python environment. This proves its judgement
on fixtures, without cargo:

- SPDX expressions: an allowed licence passes, an OR passes when one side
  does, an AND only when every side does, WITH keeps its licence, the
  legacy "MIT/Apache-2.0" is an OR, and a licence it does not know fails
  as unknown, a known incompatible one as incompatible;
- a cargo metadata document: MainBus's own packages must say
  AGPL-3.0-only, every other package's licence is judged;
- Python metadata: License-Expression first, then the License field, then
  the trove classifiers; uv.lock's virtual root is not a dependency.
"""

import email.message
import importlib.metadata
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("licence_check", ROOT / "scripts/licence_check.py")
lc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lc)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    print(("ok   " if cond else "FAIL ") + msg)


# >>> SPDX expressions >>>
for expr in ("MIT", "Apache-2.0", "MIT OR Apache-2.0", "MIT/Apache-2.0", "Apache-2.0 AND ISC",
             "(MIT OR Apache-2.0) AND Unicode-3.0", "Unlicense OR MIT", "Apache-2.0 WITH LLVM-exception",
             "GPL-3.0-or-later", "LGPL-2.1-or-later", "AGPL-3.0-only", "MPL-2.0", "BSL-1.0", "Zlib", "0BSD",
             "CC0-1.0", "GPL-2.0-or-later", "Apache-2.0 OR ISC OR MIT", "MIT-0"):
    check(lc.verdict(expr) is None, f"licence check: {expr!r} passes")
for expr, kind in (("GPL-2.0-only", "incompatible"), ("SSPL-1.0", "incompatible"),
                   ("MIT AND GPL-2.0-only", "incompatible"), ("WTFPL", "unknown"), ("Unlicense", "unknown"),
                   ("SSPL-1.0 OR BUSL-1.1", "incompatible"), ("", "unknown"), ("MIT AND", "unknown"),
                   ("(MIT", "unknown"), ("MIT OR", "unknown")):
    v = lc.verdict(expr)
    check(v is not None and kind in v, f"licence check: {expr!r} fails as {kind} ({v})")
check("GPL-2.0-only" in (lc.verdict("MIT AND GPL-2.0-only") or "")
      and "MIT" not in (lc.verdict("MIT AND GPL-2.0-only") or "").split(" in ")[0],
      "licence check: a finding names only the licences that fail")
# <<< SPDX expressions <<<

# >>> cargo metadata >>>
META = {
    "workspace_members": ["path+file:///x/rust#mainbus@0.1.0"],
    "packages": [
        {"id": "path+file:///x/rust#mainbus@0.1.0", "name": "mainbus", "version": "0.1.0",
         "license": "AGPL-3.0-only"},
        {"id": "a", "name": "ring", "version": "0.17.14", "license": "Apache-2.0 AND ISC"},
        {"id": "b", "name": "serde", "version": "1.0.0", "license": "MIT OR Apache-2.0"},
    ],
}
check(lc.cargo_findings(META, "rust/") == [], "licence check: a clean metadata document has no finding")
bad = {**META, "packages": META["packages"] + [
    {"id": "c", "name": "gpl2", "version": "1.0.0", "license": "GPL-2.0-only"},
    {"id": "d", "name": "nolicence", "version": "0.1.0", "license": None, "license_file": "LICENSE"},
]}
found = lc.cargo_findings(bad, "rust/")
check(len(found) == 2 and any("gpl2 1.0.0: incompatible" in f for f in found)
      and any("nolicence 0.1.0: no licence declared" in f for f in found),
      f"licence check: an incompatible crate and a crate without a licence are found ({found})")
own = {**META, "packages": [{**META["packages"][0], "license": "MIT"}] + META["packages"][1:]}
check(any("must say license = \"AGPL-3.0-only\"" in f for f in lc.cargo_findings(own, "rust/")),
      "licence check: MainBus's own package must say AGPL-3.0-only")
# <<< cargo metadata <<<


# >>> Python metadata >>>
def meta(**fields):
    m = email.message.Message()
    for k, v in fields.items():
        for one in (v if isinstance(v, list) else [v]):
            m[k.replace("_", "-")] = one
    return m


check(lc.python_licence(meta(License_Expression="MIT OR Apache-2.0", License="whatever")) == "MIT OR Apache-2.0",
      "licence check: License-Expression comes first")
check(lc.python_licence(meta(License="Apache License, Version 2.0")) == "Apache-2.0"
      and lc.python_licence(meta(License="MIT License\n\nCopyright (c) someone\n")) == "MIT"
      and lc.python_licence(meta(License="BSD-3-Clause")) == "BSD-3-Clause",
      "licence check: the License field's name or expression is read")
check(lc.python_licence(meta(Classifier=["License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)",
                                         "Programming Language :: Python"])) == "MPL-2.0"
      and lc.python_licence(meta(Classifier=["License :: OSI Approved :: BSD License"])) == "BSD-3-Clause",
      "licence check: without both, the trove classifiers are read")
check(lc.verdict(lc.python_licence(meta(Name="x"))) is not None,
      "licence check: a Python package that declares nothing fails as unknown")
LOCK = '''version = 1
[[package]]
name = "mainbus"
version = "0.1.0"
source = { virtual = "." }

[[package]]
name = "pyyaml"
version = "6.0.3"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "gplonly"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
'''
names = lc.locked_python_names(LOCK)
check(names == ["gplonly", "pyyaml"], f"licence check: uv.lock's packages without the project itself ({names})")


class Dist:
    def __init__(self, m):
        self.metadata = m


DISTS = {"pyyaml": Dist(meta(Name="PyYAML", Version="6.0.3", License="MIT")),
         "gplonly": Dist(meta(Name="gplonly", Version="1.0", License_Expression="GPL-2.0-only"))}


def find(name):
    if name not in DISTS:
        raise importlib.metadata.PackageNotFoundError(name)
    return DISTS[name]


found, checked, missing = lc.python_findings(["gplonly", "pyyaml", "absent"], find)
check(checked == 2 and missing == 1 and len(found) == 1 and "gplonly 1.0: incompatible" in found[0],
      f"licence check: an installed package is judged, one not installed is counted apart ({found}, {missing})")
found, _, _ = lc.python_findings(["gplonly"], find, reviewed={"gplonly": ("GPL-2.0-only", "a test tool")})
check(found == [], f"licence check: a reviewed package with the licence it was reviewed for passes ({found})")
found, _, _ = lc.python_findings(["gplonly"], find, reviewed={"gplonly": ("GPL-1.0-only", "a test tool")})
check(len(found) == 1, f"licence check: a reviewed package whose licence changed fails again ({found})")
DISTS["nolicence"] = Dist(meta(Name="nolicence", Version="2.0"))
try:
    found, _, _ = lc.python_findings(["nolicence"], find, reviewed={})
    ok = len(found) == 1 and "no licence declared" in found[0]
except KeyError as e:
    found, ok = repr(e), False
check(ok, f"licence check: a package with no licence and no review is a finding, not a crash ({found})")
DISTS["libvirtish"] = Dist(meta(Name="libvirtish", Version="12.9.0", License="LGPL-v2.0-or-later"))
found, _, _ = lc.python_findings(["libvirtish"], find, reviewed={})
check(found == [], f"licence check: libvirt-python's 'LGPL-v2.0-or-later' reads as LGPL-2.0-or-later, allowed ({found})")
check(all(isinstance(r, str) and r for v in lc.REVIEWED_PYTHON.values() for r in v),
      "licence check: every reviewed package has its licence and a reason")
# <<< Python metadata <<<

if failures:
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1)
