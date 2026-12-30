# Contributing

## Setting up

What a machine needs, and how to get from a fresh clone to the offline
checks, is in the README:
[What you need](README.md#what-you-need) and
[The code and the offline checks](README.md#the-code-and-the-offline-checks).
No running environment, cloud account or git host account is needed to
change the code and run its checks.

## Issues

Issues are welcome: bug reports, questions and ideas alike. Say what you
ran, what you expected and what happened instead, and the MainBus version
(`mainbus --version`).

A security problem is the exception: report it in private, as
[SECURITY.md](SECURITY.md) says, never in an issue or a pull request.

## The Contributor License Agreement

A pull request needs the
[Hardstaq Contributor License Agreement](https://github.com/hardstaq/cla)
signed by its author. You sign it once, on your first pull request: the
CLA Assistant (cla-assistant.io) posts a link, you sign in with your GitHub
account, give your full name and an email address, confirm that you are 18
or older and accept the agreement. The signature covers every Hardstaq
project, so a later pull request, here or in another Hardstaq repository,
needs nothing more unless a new version of the agreement is published.

Everyone who wrote part of a pull request signs, each with their own GitHub
account. If your employer has rights in what you write, or you are under 18,
read
[the agreement's instructions](https://github.com/hardstaq/cla#co-authors-and-employers)
before you sign. What is stored about you is in its
[privacy notice](https://github.com/hardstaq/cla/blob/master/PRIVACY.md).

You keep the copyright of your contribution; the agreement is a licence,
not a transfer. It lets Hardstaq also license MainBus under other terms,
such as commercial licences, and your contribution stays available under
the GNU Affero General Public License version 3. A change is applied only
when all its authors have signed.

## Proposing a change

1. Work on a branch of your own, in your fork.
2. Run the checks below until they pass.
3. Open a pull request against `master`. CI runs `mainbus lint` (which
   includes the dependency licence check) and `mainbus test` on it.
4. Say in the pull request what the change does and why, and which issue
   it closes, if any.

Pull requests are reviewed here, in public. This repository receives one
snapshot commit per release, so a pull request is not merged as it is:
once it is accepted, it is applied as a patch to the development tree and
published with the next release. You are credited as its author with a
`Co-authored-by:` line in the commit, and the pull request is closed with a
pointer to the release that carries it.

## Tests

While iterating, run only the suites of what you changed:
`mainbus test-list` prints each suite with its time and paths, and
`mainbus test --suite render,<suite>` runs those: every suite whose paths name
a path you changed. Before the final commit, run
`mainbus lint` and the full `mainbus test`: CI runs both on every push. See
[tests/README.md](tests/README.md).

## Commit messages

Follow [How to Write a Git Commit Message](https://cbea.ms/git-commit/):

1. Separate the subject from the body with a blank line.
2. Limit the subject line to 50 characters.
3. Capitalize the subject line.
4. Do not end the subject line with a period.
5. Use the imperative mood in the subject line ("Add the VPN
   entrypoint", not "Added" or "Adds"; it completes "If applied, this
   commit will ...").
6. Wrap the body at 72 characters.
7. Use the body to explain what and why, not how.

No em dashes or en dashes, in messages as anywhere else in the
repository.

Example:

```
Pin the traefik-vpn Service address

The API server runs on the host network and resolves authentik's issuer
through /etc/hosts, which needs an address that survives a re-create
of the Service. A CoreDNS rewrite would only serve pods.
```
