# namespaces

One directory per customer namespace, named after it, with five files:

```
namespaces/c-<name>/namespace.yaml   Namespace c-<name>
namespaces/c-<name>/quota.yaml       ResourceQuota customer-quota
namespaces/c-<name>/limits.yaml      LimitRange customer-limits
namespaces/c-<name>/access.yaml      RoleBindings of admin to authentik groups customer-*
namespaces/c-<name>/team-access.yaml RoleBindings of edit (or view) to customer-developers
                                     and of view to customer-viewers
```

`team-access.yaml` is written once, with the namespace, and never rewritten
by MainBus; a namespace made before it gets the file from the repository
Job, only where it is missing. To keep developers out of a namespace, change
this one file in Git (the operator does): commit one with the viewers' binding
alone and the annotation `mainbus.hardstaq.com/developers: excluded`. **Never
delete it**: the next run of the Job finds a directory without it and commits
the standard one, developers on `edit` included.

No `kustomization.yaml` anywhere: Flux applies every YAML file under this
directory. Files that are not YAML, like this one, are ignored.

What each file must hold, and what Kubernetes refuses, is the MainBus
platform's contract for customer namespaces (MainBus repository,
`platform/customer-namespaces/README.md`, "What the UI writes").
