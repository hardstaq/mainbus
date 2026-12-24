"""The documentation's one address, for every link MainBus gives a person:
an alert's runbook_url, a message that says where to read on. The other
languages hold the same constant: DOCS_URL in bin/mainbus and in the CLI
(cli/src/lib.rs); Ansible says it with the filter mainbus_docs
(ansible/filter_plugins/mainbus_say.py, which reads this file).

The site is built by mdBook (MDBOOK, the version these anchors follow): a
page <page> (src/<page>.md of the documentation repository, the one source
of the pages) is served at DOCS_URL/<page>.html, and each heading's
anchor is mdBook's own (anchor below). Only the host changes here.

    url("alerts", "Routing")  -> https://docs.hardstaq.com/mainbus/alerts.html#routing
    runbook_url("MainBusAuthentikDown")
                              -> https://docs.hardstaq.com/mainbus/alerts.html#mainbusauthentikdown
"""

import html
import re

DOCS_URL = "https://docs.hardstaq.com/mainbus"
# The mdBook release whose anchors anchor() and heading_anchors() copy
# (crates/mdbook-html/src/utils.rs id_from_content and unique_id,
# crates/mdbook-html/src/html/tree.rs add_header_links).
MDBOOK = "v0.5.4"


def anchor(text):
    """The anchor mdBook gives a heading of this text, as its id_from_content:
    trimmed, lowercased, letters, digits, _ and - kept, each whitespace
    character a -, everything else dropped. ("authentik's invariant alerts"
    -> "authentiks-invariant-alerts".) Exact for ASCII; Python's and Rust's
    Unicode classes differ at the edges."""
    out = []
    for ch in text.strip().lower():
        if ch.isalnum() or ch in "_-":
            out.append(ch)
        elif ch.isspace():
            out.append("-")
    return "".join(out)


def url(page, heading=None):
    """The address of the page <page>, at the heading of that text if one is given."""
    return f"{DOCS_URL}/{page}.html" + (f"#{anchor(heading)}" if heading else "")


# Every alert's runbook is its own section of the alerts page, "### <alert name>".
RUNBOOKS = url("alerts") + "#"


def runbook_url(alert):
    """An alert's runbook_url: its section of the alerts page."""
    return RUNBOOKS + anchor(alert)


_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ATTRS = re.compile(r"[ \t]*\{([^}]*)\}$")
_CODE = re.compile(r"(`+)(.+?)\1")


def _inline_text(md):
    """The text of a heading's Markdown, as mdBook reads it out of the HTML:
    code spans' content, links' text, no image, no emphasis marks, no tags,
    escapes and entities resolved."""
    parts = []
    last = 0
    for m in _CODE.finditer(md):
        parts.append(_prose_text(md[last:m.start()]))
        code = m.group(2)
        both = code.startswith(" ") and code.endswith(" ") and code.strip()
        parts.append(code[1:-1] if both else code)
        last = m.end()
    parts.append(_prose_text(md[last:]))
    return "".join(parts)


def _prose_text(s):
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)               # an image has no text
    s = re.sub(r"\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])", r"\1", s)  # a link's text
    s = re.sub(r"<[^>]+>", "", s)                             # inline HTML tags
    s = re.sub(r"\*+", "", s)                                 # * and ** emphasis
    s = re.sub(r"(?<!\w)_+|_+(?!\w)", "", s)                  # _ emphasis, not snake_case
    s = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", s)              # backslash escapes
    return html.unescape(s)


def heading_anchors(markdown):
    """Every heading anchor mdBook makes on a page, in order: ATX headings
    outside fenced code, an explicit {#id} as given, the others from their
    text, made unique with -1, -2, ... as its unique_id does. (Setext headings
    and definition list terms, which mdBook also counts, are not read: a page
    whose links rely on this keeps to ATX headings and no definition lists.)"""
    used, out, fence = set(), [], None
    for line in markdown.splitlines():
        m = _FENCE.match(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not line.strip().lstrip(fence[0]):
                fence = None
            continue
        if m:
            fence = m.group(1)
            continue
        m = _ATX.match(line)
        if not m:
            continue
        text = m.group(2) or ""
        attrs = _ATTRS.search(text)
        explicit = None
        if attrs:
            text = text[:attrs.start()]
            explicit = next((a[1:] for a in attrs.group(1).split() if a.startswith("#")), None)
        if explicit:
            out.append(explicit)
            continue
        base = anchor(_inline_text(text))
        candidate, n = base, 0
        while candidate in used:
            n += 1
            candidate = f"{base}-{n}"
        used.add(candidate)
        out.append(candidate)
    return out
