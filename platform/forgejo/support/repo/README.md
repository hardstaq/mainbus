# Support

This is where you ask the MainBus operator (Hardstaq) for help with this
installation. A ticket is an issue in this repository.

## How to ask for help

1. Sign in to Forgejo with the sign-in button: your account for every tool.
2. Open **Issues**, then **New issue**, and choose the form that fits:
   - **Incident**: something is broken or does not work as it should.
   - **Request**: something you want changed, for example more quota,
     deleting a namespace, or a change to a setting.
   - **Question**: anything else about using the platform.
3. Fill in the form and submit it. You get a mail on every answer; reply in
   the issue, not to the mail.

One problem per ticket. If a ticket already describes your problem, add to it
instead of opening a new one.

## Everything in a ticket is visible to all users

Every user of this installation can read every ticket here, including the
comments and attachments. **Never put secrets in a ticket**: no passwords,
tokens, keys, private certificates or personal data that does not need to be
there. If the operator needs a secret from you, they will ask you to share it
another way.

## When Forgejo cannot be used

Write to **@SUPPORT_EMAIL@** when:

- Forgejo, the sign-in or the whole installation is down, or
- you have no account on this installation.

Say which installation you mean and what you see. The operator copies the
request into a ticket here and answers you by mail.

## Priorities

The operator sets a priority on every ticket when reading it. The incident
form asks how bad it is for you, which helps.

| Label | Meaning |
|---|---|
| `priority/p1` | The platform or a core service is down for everyone. |
| `priority/p2` | A service is down or badly degraded for some users, and there is no workaround. |
| `priority/p3` | Something does not work as expected, and a workaround exists. |
| `priority/p4` | A question, a request or a minor issue with no impact on work. |

## Labels

- `status/new`: opened, not yet looked at by the operator.
- `status/triaged`: read and prioritised; work is planned or in progress.
- `status/waiting-customer`: waiting for an answer or an action from you.
- `status/resolved`: done on the operator's side; the ticket is closed once
  you confirm, or after a while without an answer.
- `type/incident`, `type/request`, `type/question`: what kind of ticket it is.

## Knowledge base

Before opening a ticket, look in the [wiki](/mainbus-support/support/wiki)
and in the [closed issues](/mainbus-support/support/issues?state=closed):
together they are the knowledge base of this installation. The wiki is
written by the operator.
