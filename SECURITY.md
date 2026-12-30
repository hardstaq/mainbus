# Security policy

This policy applies to MainBus (`hardstaq/mainbus`) and to running MainBus installations operated by Hardstaq.

## Supported Versions

Security fixes are released for the latest minor release line only, in a new patch release. Older lines receive no
backports.

| Version | Supported |
| --- | --- |
| Latest minor release line (`v0.2.x`) | Yes, in its newest patch release |
| Anything older | No |

Customer installations operated by Hardstaq are updated by Hardstaq to the current supported release as part of normal
maintenance and security operations.

## Reporting a Vulnerability

Please report security vulnerabilities **privately**, in one of these ways:

- **GitHub private vulnerability reporting (preferred for code issues):** open the "Security" tab of the MainBus
  repository and choose "Report a vulnerability".
- **E-mail:** send the report to the address in
  [Hardstaq's imprint](https://hardstaq.com/imprint).

**Reports about a running customer installation** must go privately to the same address. Never
open a public GitHub issue, pull request, or discussion about a security problem in MainBus or in any running installation.

### What to include

To help reproduce and assess the problem quickly, please include:

- The affected release version or commit (or, for a running installation, the installation name or hostname).
- The affected component, manifest, role, CLI command, or service.
- Step-by-step instructions to reproduce the issue (or a minimal proof of concept).
- The potential impact and any preconditions an attacker needs.
- Any suggested fix or mitigation, if you have one, and whether you prefer credit in the public advisory.

## Response Timelines

Hardstaq is operated by one person ([imprint](https://hardstaq.com/imprint)), so response times reflect a single
maintainer:

- **Acknowledgement:** within **5 working days** of receiving the report.
- **Initial assessment:** within **14 days** of receiving the report, confirming whether the issue is reproduced and
  in scope, along with the expected plan for a fix.

If a fix takes longer than expected, you will receive periodic status updates until it is released.

## Coordinated Disclosure

Hardstaq follows coordinated vulnerability disclosure with a default **90-day disclosure window** from the date the
report is received:

- Please keep vulnerability details confidential until a fix is published or the 90-day window expires, whichever comes
  first.
- If a fix requires upstream coordination or more time, the maintainer and the reporter can agree in writing to adjust
  the disclosure date.
- When a fix is released, an advisory will be published summarizing the issue, affected versions, and remediation.
  Reporters who wish to be credited will be acknowledged.

## Scope

### In scope

- The `hardstaq/mainbus` repository: Ansible playbooks and roles, Flux manifests and layouts, the Rust CLI (`cli/`),
  the MainBus UI and VPN leavers service (`rust/`), release bills of materials, scripts, and CI workflows.
- Security issues affecting a running MainBus customer installation operated by Hardstaq (reported privately,
  as above).

### Out of scope

- Vulnerabilities solely in upstream third-party components deployed by MainBus (such as RKE2, authentik, Forgejo,
  Vaultwarden, Grafana, Loki, Longhorn, CloudNativePG, Traefik, or wg-portal) where the flaw is not in MainBus's own
  code, integration, or configuration. Please report those directly to the upstream project, though you may notify
  Hardstaq privately if a supported MainBus release ships an affected version that needs a
  version bump or mitigation.
- Unsupported or older release lines (see [Supported Versions](#supported-versions)).
- Automated scanner output or theoretical reports without a concrete reproduction path or demonstrated security
  impact.
- Social engineering, phishing, physical attacks, or denial-of-service testing against Hardstaq or customer
  infrastructure.

## Attribution

This security policy is adapted from the OpenSSF Guide to Coordinated Vulnerability Disclosure (`SECURITY.md`
template), maintained by the OpenSSF Vulnerability Disclosures Working Group at
https://github.com/ossf/oss-vulnerability-guide, licensed under CC BY 4.0
(https://creativecommons.org/licenses/by/4.0/). Hardstaq rewrote it for MainBus: the contacts, the supported versions,
the response times, the disclosure period and the scope are Hardstaq's.
