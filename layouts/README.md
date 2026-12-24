# layouts

The Flux wiring of the platform, per provider (ADR-0040): the Flux
Kustomizations an environment runs, one per component, in the code repository
instead of a copy in every environment's `clusters/<env>/`. Every environment
has two Git sources (a `code` section in its `environment.yml`) and applies
one of these layouts through the `clusters/<env>/platform.yaml` of its
environment repository. The code repository holds no environment and no
`clusters/` of its own; the samples in [examples/](../examples/README.md) are
the template.

| Path | What |
|---|---|
| `base/` | The Kustomizations every environment runs, whatever its provider |
| `libvirt/` | `base` plus Traefik and wg-portal behind kube-vip's LoadBalancer addresses (VMs on the workstation) |
| `hcloud/` | `base` plus Traefik and wg-portal with their hcloud Components: the Hetzner Load Balancer and the VPN Floating IP, no LoadBalancer Service (ADR-0038) |
| `aws/` | `base` plus Traefik and wg-portal with their aws Components, which include the hcloud ones unchanged: the Network Load Balancer (PROXY protocol v2 from its subnet) and the VPN's Elastic IP on a floating private address, no LoadBalancer Service (ADR-0046) |
| `components/vms/` | The VM component (KubeVirt and CDI), a kustomize Component: `vms-operators` and `vms` |

**The aws Components include the hcloud ones.** `platform/traefik/aws` and
`platform/wg-portal/aws` are kustomize Components whose only content is
`components: [../hcloud]`: what the two providers need of Traefik and
wg-portal is the same (a ClusterIP Service for Traefik, PROXY protocol and
forwarded headers trusted from `${ingress_trusted_ips}` alone; wg-portal's
Service a ClusterIP with `${vpn_ip}` in `externalIPs` on 51821), and only the
values differ: on aws `ingress_trusted_ips` is the load balancer subnet's CIDR
(an NLB's private address in it is AWS's choice) and `vpn_ip` the floating
private address `aws.network.vpn_private_ip` that the VPN's Elastic IP is
translated to. The pinned kubectl's kustomize builds a Component in a
Component, and there each aws build equals the hcloud one object for object.
A value for AWS alone is a patch in the aws Component, after `../hcloud`'s.

## How an environment applies one

`clusters/<env>/` in the environment's repository is the path its
FluxInstance syncs. It holds `kustomization.yaml` (listing `platform.yaml`),
`platform.yaml` and `secrets/`, the encrypted Secrets. Flux reads what is
**pushed** to the sync branch, not the local checkout. `platform.yaml` holds
two objects, which the FluxInstance's sync `flux-system` applies:

- the GitRepository `mainbus`: the code, `${mainbus_code_url}` at
  `${mainbus_code_ref}` (the ConfigMap's, from `environment.yml`'s `code`
  section, published by `mainbus up`), read with the deploy key in the Secret
  `mainbus-code`, fetching only `platform/` and `layouts/`;
- the Kustomization `platform`: `./layouts/<provider>` of that source, with
  `components: [../components/vms]` exactly where `environment.yml` has a
  `virtualization` section, `prune: true`, `deletionPolicy: Orphan` (removing
  `platform.yaml` never deletes the platform it applied) and
  `postBuild.substituteFrom` the ConfigMap `mainbus-environment`.

`examples/clusters/<sample>/platform.yaml` is the template: a new
environment's `clusters/<env>/` is the two files of its provider's sample,
and nothing in them changes (environments page:
[Creating an environment repository](https://docs.hardstaq.com/mainbus/environments.html#creating-an-environment-repository)).

## Environment values

No file here holds a value of an environment. The values are in
`environments/<env>/inventory/environment.yml` of its repository; the `flux`
role publishes the ones Flux needs as the ConfigMap
`flux-system/mainbus-environment` (`mainbus_environment`, `mainbus_domain`,
`storage_replicas`, `virtualization_infra_replicas` where `environment.yml`
has a `virtualization` section, the outbound mail settings as `mail_<key>`,
`<name>_ip` for each LoadBalancer address, `mainbus_code_url`,
`mainbus_code_ref` and `mainbus_release`; `mainbus_flux_variables` in
`ansible/inventory/group_vars/all.yml`).

- The sync substitutes `platform.yaml` from that ConfigMap
  (`${mainbus_code_url}`, `${mainbus_code_ref}`; the FluxInstance patches it
  to), and the Kustomization `platform` substitutes these files the same
  way: `./clusters/${mainbus_environment}/secrets/...` as paths,
  `'${ingress_ip}'` in Traefik's health check.
- Every Flux Kustomization of a component (path under `./platform/`) has
  exactly

  ```yaml
    postBuild:
      substituteFrom:
        - kind: ConfigMap
          name: mainbus-environment
  ```

  and no inline `substitute`.
- The Kustomizations of `secrets/` directories never substitute.

A variable that is not a key of the ConfigMap fails the Kustomization (Flux
2.9 substitutes strictly). `mainbus test` checks all three rules, that every
`${var}` here and in `platform/` is a key, and that no address, MAC, URL or
domain of an environment is written here.

## Which source each Kustomization reads

A Kustomization on `./platform/<component>` reads the code, `sourceRef:
{kind: GitRepository, name: mainbus}`. One on
`./clusters/${mainbus_environment}/secrets/<component>` reads the
environment's own repository, `flux-system`, where its encrypted Secrets
are. Nothing else is here (`tests/render/test_layouts.py`).

## Encrypted secrets

Bootstrap secrets (ADR-0003) are committed in the environment's repository,
under `clusters/<env>/secrets/<component>/`, as `*.sops.yaml` files
encrypted to that environment's age key. See the
[secrets page](https://docs.hardstaq.com/mainbus/secrets.html) for creating and editing them.

Flux decrypts only in a Kustomization that asks for it. A component's
secrets are in their own directory with their own Flux Kustomization here,
with `decryption`; a `*.sops.yaml` is never listed in
`clusters/<env>/kustomization.yaml` itself, because the FluxInstance's sync
does not decrypt (`mainbus test` fails if it is). Forgejo is the worked
example: [base/forgejo-secrets.yaml](base/forgejo-secrets.yaml) applies
`./clusters/${mainbus_environment}/secrets/forgejo` with

```yaml
  decryption:
    provider: sops
    secretRef:
      name: sops-age          # created by the flux role from the environment's age key
```

Most of these files are generated, not written: see
[Generated secrets](https://docs.hardstaq.com/mainbus/secrets.html#generated-secrets). A secrets directory has no
`kustomization.yaml`, so Flux applies whatever `*.yaml` is in it, and a
README keeps the directory (and the Flux path) in the repository before the
first file is generated.

The Secrets name their own `metadata.namespace`, which must exist before they
are applied, and the component that reads them `dependsOn` its secrets
Kustomization. Neither side owns the namespace, or one would wait for the
other: it lives in [platform/namespaces](../platform/namespaces), applied by
the Flux Kustomization `namespaces`, which both depend on.

If a component must not start before its Secrets exist (they arrive only once
the operator pushes them), its secrets Kustomization lists them under
`healthChecks` and leaves `wait` unset: Flux ignores `healthChecks` when
`wait` is true, and `wait` alone passes on an empty directory.

`mainbus test` checks, on the samples through the layouts
(`tests/render/validate.py`), that every Flux Kustomization whose path
contains `*.sops.yaml` files, or lies under `clusters/<env>/secrets/`, has
exactly this `decryption` block, and that no file under `clusters/` or
`platform/` holds a Secret in clear; and it hashes each layout's build
(`tests/render/snapshot.py`).

## A new component

A file in `base/` (or in a provider's directory, or a Component) listed in
its `kustomization.yaml`; its secrets, if any, a directory under each
environment's `clusters/<env>/secrets/`, in the environment repositories.
