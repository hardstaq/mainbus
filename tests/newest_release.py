"""The newest release file of releases/, the one in the making: NAME (v0.2.1)
and PATH. For the tests that read a pin, so that a new release names no test.
text(ref) is the newest release file of a git ref, for those that upgrade from it.
"""
import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("mainbus_release_script", ROOT / "scripts/release.py")
_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_release)

PATH = max((ROOT / "releases").glob("v*.yaml"), key=lambda p: _release.sort_key(p.stem))
NAME = PATH.stem


def text(ref):
    def git(*args):
        return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout
    names = [p for p in git("ls-tree", "--name-only", ref, "releases/").split() if Path(p).match("v*.yaml")]
    return git("show", f"{ref}:{max(names, key=lambda p: _release.sort_key(Path(p).stem))}")
