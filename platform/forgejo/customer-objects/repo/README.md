# Customer objects

The customer namespaces of this MainBus installation. The MainBus UI writes
them here when a customer admin creates a namespace or changes its quota or
access; Flux applies `namespaces/` to the cluster within a few minutes.

- Only the operator sees this repository. Flux reads it with the read-only
  account `mainbus-flux`.
- Flux applies it with an identity that may only create customer
  namespaces, their quota and limits, and RoleBindings of Kubernetes'
  `admin` role to authentik groups `customer-*`. Kubernetes refuses anything
  else, whatever is committed here.
- Removing a namespace from this repository does not delete it: deleting a
  namespace destroys its data, and the operator does it by hand.
- This file and `namespaces/README.md` are managed by MainBus and are
  overwritten on its next update.

The layout and the fields of each file are in `namespaces/README.md`.
