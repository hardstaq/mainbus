# Vaultwarden's user stylesheet

`user.vaultwarden.scss.hbs` is the ConfigMap `vaultwarden-branding` (the
kustomization one directory up generates it), mounted as a directory at
`/etc/mainbus-branding/scss`, where `TEMPLATES_FOLDER=/etc/mainbus-branding`
makes Vaultwarden read it at start. It is MainBus's own CSS, through
Vaultwarden's documented hook for it; the platform README, "Branding", says
what it does and what it must never contain.

The two SVG files next to it are the lockups the stylesheet embeds as base64
data URIs, copied byte for byte from the hardstaq brand kit
(`branding_prime/kit`), never edited, cropped or
recoloured: the original mark with the word MainBus (reading A), only resized.

| File here | From the kit | Shown on |
|---|---|---|
| `hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg` | `02-logo/mainbus/hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg` | the light theme (carbon text) |
| `hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg` | `02-logo/mainbus/hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg` | the dark theme (white text) |

Changing a lockup: copy the new file over it, then put its `base64 -w0` into
the matching `$logo-light` or `$logo-dark` at the top of the stylesheet.
`mainbus test` decodes both and compares them with these files.

Before a push that changes the stylesheet, start the pinned image with the
exact file (a syntax error in it stops Vaultwarden at start, which the checks
only half see):

```sh
mkdir -p /tmp/vw/scss /tmp/vw/data && cp user.vaultwarden.scss.hbs /tmp/vw/scss/ && chmod -R a+rwX /tmp/vw
docker run --rm -p 127.0.0.1:8080:8080 -e I_REALLY_WANT_VOLATILE_STORAGE=true -e ROCKET_PORT=8080 \
  -e SSO_ENABLED=true -e SSO_ONLY=true -e SSO_AUTHORITY=https://auth.invalid/ -e SSO_CLIENT_ID=x -e SSO_CLIENT_SECRET=x \
  -e TEMPLATES_FOLDER=/etc/mainbus-branding -v /tmp/vw/scss:/etc/mainbus-branding/scss:ro -v /tmp/vw/data:/data \
  ghcr.io/dani-garcia/vaultwarden:1.37.5@sha256:4fe17f415f90087377d37c755e0ea3cf189dcc6794e49cdd2a9adbb4937d9e1f
curl -s http://127.0.0.1:8080/css/vaultwarden.css | grep -c 'Sign in with MainBus'
```

It must start, and the last line must print 1 or more. Open
`http://127.0.0.1:8080/#/login` in the light and the dark theme.
