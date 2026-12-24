"""One-time revocation of every token authentik's provider `kubernetes` issued
(CHANGELOG.md, Security, "A device code link no longer
signs a person in to Kubernetes without a click").

Needed only on an installation whose provider `kubernetes` has had the device
code grant, which is now `kubernetes-device`'s alone; no release has it. With
it anyone can send a /device?code= link for client_id=kubernetes with offline_access and receive,
with no click, the signed-in person's refresh token. `kubernetes` keeps the
refresh_token grant for kubelogin and rotates the token on every refresh, so
such a token stays usable without the grant for as long as it is used at least once
every 30 days. Deleting the provider's refresh and access tokens ends it; every
kubelogin user then signs in once more.

This file is not run by Python on the workstation: it is the code `ak shell`
reads on its standard input inside authentik's own pod, after the blueprint
"MainBus - Kubernetes" is applied:

    kubectl -n mainbus-authentik exec -i deploy/authentik-worker -- ak shell \\
      < scripts/authentik_revoke_kubernetes_tokens.py 2>&1 | grep '^REVOKED '

It prints one line, "REVOKED {...}" with the number of rows deleted of each
kind; it touches no other provider and no user. Running it again deletes what
kubelogin issued since, nothing else.
"""

import json

from authentik.providers.oauth2.models import AccessToken, AuthorizationCode, RefreshToken

RESULT = {}
for model, key in ((RefreshToken, "refresh_tokens"), (AccessToken, "access_tokens"),
                   (AuthorizationCode, "authorization_codes")):
    _, per_model = model.objects.filter(provider__name="kubernetes").delete()
    RESULT[key] = per_model.get(model._meta.label, 0)
print("REVOKED " + json.dumps(RESULT))
