"""Flux's postBuild variable substitution, offline: the one helper every
tool of this repository that substitutes Flux variables uses
(tests/render/validate.py, tests/render/effective.py, scripts/backup-restore.py,
scripts/sizing-diff.py, scripts/mainbus_check.py, the sizing filters of
ansible/filter_plugins/mainbus_sizing.py; ADR-0044).

kustomize-controller substitutes a resource as text (fluxcd/pkg,
kustomize/kustomize_varsub.go, varSubstitution): it renders the resource as
YAML, runs envsubst (fluxcd/pkg/envsubst, a fork of drone/envsubst) over that
text with the variables of postBuild (substituteFrom, then the inline
substitute, which wins), and reads the result back through YAMLToJSON. So a
value that looks like a number after substitution becomes a number: a
default of 1 in `cpu: ${v:=1}` arrives as the integer 1, as a literal 1
would. What this module does the same way:

- ${name} is the variable's value; strict (Flux 2.9 and later) fails on one
  that is not set;
- ${name:=default}, ${name:-default}, ${name=default} and ${name-default}
  give the default when the variable is not set or is empty (toDefault), and
  are never refused in strict mode (isDefaultOp): no ConfigMap key is
  required for them. The default may hold a nested ${...};
- $$ is a literal $ (so $${name} is the literal ${name}), anywhere in the text
  (the scanner's dollar escape);
- a value loses its newlines (LoadVariables strips "\\n");
- a resource with the label or annotation
  kustomize.toolkit.fluxcd.io/substitute: disabled is left as it is.

The other operators of envsubst (${#v}, ${v/a/b}, ${v^^}, ${v:1:2}, ...)
are refused here: MainBus uses none (tests/render/validate.py checks every
${...} Flux sees is a plain key or a sizing_ variable with :=).

    flux_subst.py [--values CONFIGMAP] [--defaults-only] [--no-strict] < IN > OUT

substitutes standard input (YAML, one or more documents) as Flux would, with
the data of the ConfigMap file given (mainbus-environment as JSON or YAML;
none means no values), and prints the documents as Flux reads them back.
--defaults-only resolves only the variables that carry a default, each to
its value if the ConfigMap has it, else its default, and leaves every other
${...} as written: what a manifest becomes with no override (the self-check
of a sizing change, ADR-0044).
"""

from __future__ import annotations

import argparse
import json
import re
import sys

import yaml

# The operators that give a default (fluxcd/pkg envsubst isDefaultOp, the
# subset MainBus may use).
DEFAULT_OPS = (":=", ":-", "=", "-")
NAME = re.compile(r"[_A-Za-z][_A-Za-z0-9]*")
DISABLED = "disabled"
SUBSTITUTE_KEY = "kustomize.toolkit.fluxcd.io/substitute"


class SubstError(ValueError):
    """A substitution Flux would refuse: a bad ${...}, or in strict mode a
    variable that is not set and has no default."""


class _Ref:
    """One ${...} as parsed: name, op ('' for a plain ${name}), default
    (a list of text and _Ref parts), and the exact source text."""

    __slots__ = ("name", "op", "default", "source")

    def __init__(self, name, op, default, source):
        self.name, self.op, self.default, self.source = name, op, default, source


def _parse(text, pos=0, nested=False):
    """The parts of text from pos: strings and _Ref, until the end (or, when
    nested, until the } that closes a default). Returns (parts, end)."""
    parts, buf, i, n = [], [], pos, len(text)
    while i < n:
        c = text[i]
        if c == "$" and i + 1 < n and text[i + 1] == "$":
            buf.append("$")
            i += 2
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "{":
            if buf:
                parts.append("".join(buf))
                buf = []
            ref, i = _parse_ref(text, i)
            parts.append(ref)
            continue
        if nested and c == "}":
            break
        buf.append(c)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts, i


def _parse_ref(text, start):
    """The ${...} at start: (_Ref, the index after its closing })."""
    m = NAME.match(text, start + 2)
    if not m:
        raise SubstError(f"bad substitution at {text[start:start + 40]!r}: no variable name")
    name, i = m.group(0), m.end()
    if i < len(text) and text[i] == "}":
        return _Ref(name, "", [], text[start:i + 1]), i + 1
    op = next((o for o in DEFAULT_OPS if text.startswith(o, i)), None)
    if op is None:
        raise SubstError(f"unsupported substitution {text[start:start + 60]!r}: MainBus uses ${{name}} and "
                         "${name:=default} only")
    default, j = _parse(text, i + len(op), nested=True)
    if j >= len(text) or text[j] != "}":
        raise SubstError(f"missing closing brace in {text[start:start + 60]!r}")
    return _Ref(name, op, default, text[start:j + 1]), j + 1


def refs(text):
    """Every ${...} of text, nested ones included, as (name, op, default
    text or None, source text). The default text is the default as written
    (its own ${...} unresolved)."""
    out = []

    def walk(parts):
        for p in parts:
            if isinstance(p, _Ref):
                out.append((p.name, p.op, _plain(p.default) if p.op else None, p.source))
                walk(p.default)

    walk(_parse(text)[0])
    return out


def _plain(parts):
    return "".join(p if isinstance(p, str) else p.source for p in parts)


def substitute(text, values=None, strict=True, keep_unknown=False, defaults_only=False):
    """text with its Flux variables substituted from values (a dict of
    strings). strict: a ${name} that is not set raises SubstError (Flux's
    strict mode); not strict, it becomes '' (Flux without strict), or with
    keep_unknown stays as written (for a caller that names what is left).
    defaults_only: substitute only the ${...} that carry a default (each to
    its value, else its default) and keep every other ${...} and every $$ as
    written."""
    values = {k: str(v).replace("\n", "") for k, v in (values or {}).items()}
    if defaults_only:
        return _defaults_only(text, values)

    def ev(parts):
        out = []
        for p in parts:
            if isinstance(p, str):
                out.append(p)
                continue
            if p.op:
                v = values.get(p.name, "")
                out.append(v if v != "" else ev(p.default))
            elif p.name in values:
                out.append(values[p.name])
            elif strict:
                raise SubstError(f"variable not set (strict mode): {p.name!r}")
            else:
                out.append(p.source if keep_unknown else "")
        return "".join(out)

    return ev(_parse(text)[0])


def _defaults_only(text, values):
    """Resolve the ${name<op>default} of text and nothing else."""
    out, i, n = [], 0, len(text)
    while i < n:
        if text.startswith("$$", i):
            out.append("$$")
            i += 2
            continue
        if text.startswith("${", i):
            ref, j = _parse_ref(text, i)
            if ref.op:
                v = values.get(ref.name, "")
                out.append(v if v != "" else _defaults_only(_plain(ref.default), values))
            else:
                out.append(ref.source)
            i = j
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def disabled(doc):
    """Whether Flux leaves this resource unsubstituted (its label or
    annotation kustomize.toolkit.fluxcd.io/substitute: disabled)."""
    meta = (doc or {}).get("metadata") or {} if isinstance(doc, dict) else {}
    return DISABLED in ((meta.get("labels") or {}).get(SUBSTITUTE_KEY),
                        (meta.get("annotations") or {}).get(SUBSTITUTE_KEY))


def split_docs(text):
    """The documents of a multi-document YAML text, each as its own text,
    split on the --- lines kustomize writes between resources."""
    docs, cur = [], []
    for line in text.splitlines(keepends=True):
        if line.rstrip("\r\n") == "---":
            docs.append("".join(cur))
            cur = []
        else:
            cur.append(line)
    docs.append("".join(cur))
    return [d for d in docs if d.strip()]


def substitute_docs(text, values=None, strict=True):
    """The resources of a kustomize build (YAML text) as kustomize-controller
    applies them with postBuild values: each resource substituted on its own
    YAML text, as kustomize wrote it, and read back; the disabled ones as
    they are. Returns a list of objects."""
    out = []
    for own in split_docs(text):
        doc = yaml.safe_load(own)
        if doc is None:
            continue
        out.append(doc if disabled(doc) else yaml.safe_load(substitute(own, values, strict=strict)))
    return out


def canonical(docs):
    """Objects as one deterministic text: one JSON line per object, keys
    sorted. Two builds that Flux applies alike have the same text."""
    return "".join(json.dumps(d, sort_keys=True, separators=(",", ":")) + "\n" for d in docs)


def configmap_data(text):
    """The data of a ConfigMap file (JSON or YAML, as kubectl prints it or
    as tests/render/render.yml writes it)."""
    doc = yaml.safe_load(text) or {}
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, dict):
        raise SubstError("the values file is a ConfigMap with data (mainbus-environment)")
    return {str(k): str(v) for k, v in data.items()}


def main(argv=None):
    cli = argparse.ArgumentParser(description="Substitute Flux variables as kustomize-controller does.")
    cli.add_argument("--values", help="the ConfigMap mainbus-environment, JSON or YAML")
    cli.add_argument("--defaults-only", action="store_true",
                     help="resolve only the ${name:=default} forms, keep everything else as written")
    cli.add_argument("--no-strict", action="store_true", help="an unset ${name} becomes '' instead of failing")
    args = cli.parse_args(argv)
    try:
        values = configmap_data(open(args.values, encoding="utf-8").read()) if args.values else {}
        text = sys.stdin.read()
        if args.defaults_only:
            sys.stdout.write(substitute(text, values, defaults_only=True))
        else:
            docs = substitute_docs(text, values, strict=not args.no_strict)
            sys.stdout.write("".join("---\n" + yaml.safe_dump(d, sort_keys=False) for d in docs))
    except (OSError, SubstError, yaml.YAMLError) as e:
        sys.exit(f"flux_subst: {e}")


if __name__ == "__main__":
    main()
