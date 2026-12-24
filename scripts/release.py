#!/usr/bin/env python3
"""MainBus release tags (ADR-0022). Run through uv: it needs PyYAML.

    uv run python scripts/release.py preflight VERSION [--force-branch]
    uv run python scripts/release.py tag       VERSION [--force-branch]
    uv run python scripts/release.py verify    TAG
    uv run python scripts/release.py notes     TAG

preflight  the checks `mainbus release-tag` runs before mainbus lint and mainbus test
tag        the same checks again, then the annotated tag, local only
verify     the checks the release workflow runs on a pushed tag
notes      the release notes: the tag's CHANGELOG.md entry, then the commits
           since the previous tag, newest first

A tag vX.Y.Z or vX.Y.Z-{alpha,beta,rc}.N maps to releases/vX.Y.Z.yaml at the
tagged commit. A pre-release needs that file's status: draft, a plain version
status: certified. Every tag needs its own entry in CHANGELOG.md at the
tagged commit, a heading "## [<tag>] - YYYY-MM-DD" with at least one item
(https://docs.hardstaq.com/mainbus/releasing.html#the-changelog). Nothing here pushes or talks to GitHub.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

# SemVer 2.0.0 restricted to what ADR-0022 allows: no build metadata, and a
# pre-release is exactly alpha.N, beta.N or rc.N with N from 1.
VERSION_RE = re.compile(
    r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(alpha|beta|rc)\.([1-9][0-9]*))?")
# A plain release sorts after every pre-release of the same version.
STAGE_RANK = {"alpha": 0, "beta": 1, "rc": 2, None: 3}
STATUSES = ("draft", "certified")


class Refused(Exception):
    pass


def parse(version):
    """(major, minor, patch, stage, n) or None. stage is None for a plain version."""
    m = VERSION_RE.fullmatch(version)
    if not m:
        return None
    major, minor, patch, stage, n = m.groups()
    return int(major), int(minor), int(patch), stage, int(n) if n else 0


def sort_key(version):
    major, minor, patch, stage, n = parse(version)
    return major, minor, patch, STAGE_RANK[stage], n


def base(version):
    """The release a tag belongs to: v0.1.0-rc.2 -> v0.1.0."""
    major, minor, patch, _, _ = parse(version)
    return f"v{major}.{minor}.{patch}"


def is_prerelease(version):
    return parse(version)[3] is not None


def release_file(version, root=ROOT):
    return root / "releases" / f"{base(version)}.yaml"


def release_file_errors(version, text):
    """Why the release file's content does not allow tagging version; [] if it does."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [f"it is not valid YAML ({e})"]
    if not isinstance(doc, dict):
        return ["it is not a mapping"]
    errors = []
    if doc.get("release") != base(version):
        errors.append(f"its release: is {doc.get('release')!r}, not {base(version)!r}")
    status = doc.get("status")
    if status not in STATUSES:
        errors.append(f"its status: is {status!r}, not one of {', '.join(STATUSES)}")
    elif is_prerelease(version) and status != "draft":
        errors.append(f"{version} is a pre-release, so status: must be draft (it is {status}); "
                      "a certified release is tagged without a suffix")
    elif not is_prerelease(version) and status != "certified":
        errors.append(f"{version} has no suffix, so status: must be certified (it is {status}); "
                      "until install, upgrade and restore pass, tag -alpha.N, -beta.N or -rc.N")
    return errors


CHANGELOG = "CHANGELOG.md"
# An entry's heading, Keep a Changelog's with the tag's own name:
# "## [v0.1.1-alpha.1] - 2026-11-25".
ENTRY_RE = re.compile(r"^## \[([^\]]+)\](?: - (\d{4}-\d{2}-\d{2}))?[ \t]*$", re.M)


def changelog_entry(version, text):
    """The body of version's CHANGELOG.md entry (up to the next "## "
    heading), or None when it has none."""
    m = next((m for m in ENTRY_RE.finditer(text) if m.group(1) == version), None)
    if not m:
        return None
    nxt = re.compile(r"^## ", re.M).search(text, m.end())
    return text[m.end():nxt.start() if nxt else len(text)].strip("\n")


def changelog_errors(version, text):
    """Why CHANGELOG.md does not allow tagging version; [] if it does."""
    heads = [m for m in ENTRY_RE.finditer(text) if m.group(1) == version]
    if not heads:
        return [f"{CHANGELOG} has no entry \"## [{version}] - YYYY-MM-DD\": every tag lists what it "
                "adds, changes and fixes (https://docs.hardstaq.com/mainbus/releasing.html#the-changelog)"]
    if len(heads) > 1:
        return [f"{CHANGELOG} has {len(heads)} entries for {version}"]
    errors = []
    if not heads[0].group(2):
        errors.append(f"the entry for {version} has no date (\"## [{version}] - YYYY-MM-DD\")")
    body = changelog_entry(version, text)
    if not re.search(r"^### ", body, re.M) or not re.search(r"^- \S", body, re.M):
        errors.append(f"the entry for {version} is empty: at least one ### section with one item")
    return errors


def order_errors(version, others):
    """The local rule: version sorts after every existing release tag."""
    later = sorted((t for t in others if parse(t) and sort_key(t) >= sort_key(version)), key=sort_key)
    if later:
        return [f"{version} is not greater than the latest tag {later[-1]}"]
    return []


def previous(version, tags):
    """The greatest release tag that sorts before version, or None."""
    lower = [t for t in tags if parse(t) and sort_key(t) < sort_key(version)]
    return max(lower, key=sort_key) if lower else None


def git(*args, check=True):
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise Refused(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r


def tags():
    return [t for t in git("tag", "--list", "v*").stdout.split() if t]


def commit_of(ref):
    """The commit ref points to, or "" if there is no such ref."""
    return git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).stdout.strip()


def is_ancestor(a, b):
    return git("merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def commits_since(prev, ref):
    rng = f"{prev}..{ref}" if prev else ref
    out = git("log", "--format=- %h %s", rng).stdout
    return [ln for ln in out.splitlines() if ln]


def message(version, ref="HEAD"):
    """Tag annotation and release notes: the same text."""
    prev = previous(version, [t for t in tags() if t != version])
    lines = commits_since(prev, ref)
    kind = "Pre-release" if is_prerelease(version) else "Certified release"
    status = "draft" if is_prerelease(version) else "certified"
    head = [f"MainBus {version}", "",
            f"{kind} of {base(version)}: releases/{base(version)}.yaml, status: {status} (ADR-0022).", ""]
    entry = changelog_entry(version, changelog_text(None if ref == "HEAD" else ref) or "")
    if entry:
        head += [entry, ""]
    since = f"since {prev}" if prev else "since the start of the repository"
    return "\n".join(head + [f"Commits {since} ({len(lines)}), newest first:", ""] + lines) + "\n"


def changelog_text(ref):
    """CHANGELOG.md at ref (a commit), or in the working tree when ref is None; None if absent."""
    if ref is None:
        path = ROOT / CHANGELOG
        return path.read_text() if path.is_file() else None
    r = git("show", f"{ref}:{CHANGELOG}", check=False)
    return r.stdout if r.returncode == 0 else None


def check_changelog(version, ref):
    text = changelog_text(ref)
    if text is None:
        raise Refused(f"{CHANGELOG} does not exist{f' at {ref}' if ref else ''}: every tag has its entry there")
    errors = changelog_errors(version, text)
    if errors:
        raise Refused("; ".join(errors))


def check_syntax(version):
    if not parse(version):
        raise Refused(f"{version!r} is not vX.Y.Z or vX.Y.Z-alpha.N, -beta.N, -rc.N (N from 1)")


def check_release_file(version, ref):
    """The release file at ref (a commit), or in the working tree when ref is None."""
    path = release_file(version)
    rel = path.relative_to(ROOT)
    if ref is None:
        if not path.is_file():
            raise Refused(f"{rel} does not exist: every version is tagged from its release file")
        text = path.read_text()
    else:
        r = git("show", f"{ref}:{rel}", check=False)
        if r.returncode:
            raise Refused(f"{rel} does not exist at {ref}: every version is tagged from its release file")
        text = r.stdout
    errors = release_file_errors(version, text)
    if errors:
        raise Refused(f"{rel}: " + "; ".join(errors))


def preflight(version, force_branch):
    check_syntax(version)
    if commit_of(f"refs/tags/{version}"):
        raise Refused(f"tag {version} exists already")
    if git("status", "--porcelain").stdout.strip():
        raise Refused("the working tree is not clean (git status): commit or remove the changes first")
    branch = git("symbolic-ref", "--short", "--quiet", "HEAD", check=False).stdout.strip()
    if branch != "master" and not force_branch:
        where = f"on {branch}" if branch else "detached"
        raise Refused(f"HEAD is {where}, not on master (FORCE_BRANCH=yes to tag it anyway)")
    check_release_file(version, None)
    check_changelog(version, None)
    errors = order_errors(version, tags())
    if errors:
        raise Refused("; ".join(errors))


def verify(tag):
    """On a pushed tag: what preflight checked, at the tagged commit.

    Ordering is checked against history rather than strictly: `git push --tags`
    can push several new tags at once, and each one's run then sees the later
    ones. A tag that sorts after this one is accepted only if it is on a
    descendant of (or the same as) this commit."""
    check_syntax(tag)
    commit = commit_of(f"refs/tags/{tag}")
    if not commit:
        raise Refused(f"tag {tag} does not exist in this checkout")
    if commit != commit_of("HEAD"):
        raise Refused(f"the checkout is not at {tag}")
    check_release_file(tag, tag)
    check_changelog(tag, tag)
    for t in tags():
        if t != tag and parse(t) and sort_key(t) > sort_key(tag) and not is_ancestor(commit, commit_of(t)):
            raise Refused(f"{tag} sorts before {t}, which is not later in history")
    for t in tags():
        if t != tag and parse(t) and sort_key(t) < sort_key(tag) and is_ancestor(commit, commit_of(t)) \
                and commit != commit_of(t):
            raise Refused(f"{tag} sorts after {t}, which is later in history")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("preflight", "tag", "verify", "notes"))
    p.add_argument("version")
    p.add_argument("--force-branch", action="store_true", help="allow tagging a branch other than master")
    a = p.parse_args(argv)
    try:
        if a.command == "preflight":
            preflight(a.version, a.force_branch)
            print(f"release-tag: {a.version} passes the version, tree, branch, release file, changelog and order checks")
        elif a.command == "tag":
            preflight(a.version, a.force_branch)
            subprocess.run(["git", "-C", str(ROOT), "tag", "--annotate", "--cleanup=verbatim",
                            "--file=-", a.version], input=message(a.version), text=True, check=True)
            print(git("tag", "--list", "-n99", a.version).stdout)
            print(f"Tagged {a.version} locally at {commit_of('HEAD')[:12]}. Nothing was pushed.")
            print("Push it, which makes the GitHub release:")
            print(f"  git push origin {a.version}")
            print("(git push --tags pushes every local tag, not only this one.)")
        elif a.command == "verify":
            verify(a.version)
            print(f"{a.version}: version, release file and status, and changelog entry at the tagged commit, and order, are fine")
        else:
            check_syntax(a.version)
            sys.stdout.write(message(a.version, f"refs/tags/{a.version}" if commit_of(f"refs/tags/{a.version}")
                                     else "HEAD"))
    except Refused as e:
        print(f"release: refused: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
