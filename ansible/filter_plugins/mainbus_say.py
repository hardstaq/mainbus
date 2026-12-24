"""One line on the run's output from inside a polled task's `until`, at each
poll: Ansible's own line per retry names only the task and the retries
left (its result is shown from -vv on), and a task's name is templated
once, before the first poll. Found through ansible.cfg's filter_plugins.

    value | mainbus_say -> value

Says value, when it is a non-empty string, and returns it unchanged, so an
`until` keeps its meaning:

    until: rc == 0 and node_rebuild_volume_wait_line | mainbus_say | length == 0

Display from the worker reaches the controller's output and log_path (the
Ansible log bin/mainbus names), as Ansible's own lines do. The line must
hold nothing secret: it goes wherever the run's output goes.

    page | mainbus_docs(heading=None) -> the page's address on the docs site

The documentation's address for a message, from DOCS_URL
(scripts/mainbus_docs.py, the one place Python holds it):

    msg: "... ({{ 'alerts' | mainbus_docs('Routing') }})"
    -> "... (https://docs.hardstaq.com/mainbus/alerts.html#routing)"
"""

import sys
from pathlib import Path

from ansible.utils.display import Display


def mainbus_say(value):
    if isinstance(value, str) and value:
        Display().display(value)
    return value


def mainbus_docs(page, heading=None):
    scripts = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import mainbus_docs as docs  # noqa: PLC0415

    return docs.url(page, heading)


class FilterModule:
    def filters(self):
        return {"mainbus_say": mainbus_say, "mainbus_docs": mainbus_docs}
