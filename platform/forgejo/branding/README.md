# Forgejo's logo and icons

The images Forgejo shows for MainBus: the logo in the navigation bar, the
icon of the sign-in button, the icon of the browser tab, the touch icon and the
card image. They are the ConfigMap `forgejo-branding` (`kustomization.yaml`
here), mounted as a directory at `/data/gitea/public/assets/img` by the
HelmRelease; the platform README, "Branding", says how and why.

Copied byte for byte from the hardstaq brand kit (`branding_prime/kit`), never edited, cropped or recoloured.
Every file carries the original mark, only resized, at every size:

| File here | From the kit | Shown as |
|---|---|---|
| `logo.svg` | `05-web/tool-icons/hardstaq-icon-square.svg` | the navigation bar logo (30 px) and the icon on the "Sign in with MainBus" button (28 px), one file for the light and the dark theme |
| `favicon.svg` | `05-web/favicons-mainbus/favicon.svg` | the icon of the browser tab |
| `favicon.png` | `05-web/favicons-mainbus/favicon-32.png` | the tab icon where SVG is not taken, and `/favicon.ico` (Forgejo redirects it here; it has no slot for an ICO file) |
| `logo.png` | `05-web/tool-icons/hardstaq-icon-square_512.png` | the image of the sharing card and of the web app manifest |
| `apple-touch-icon.png` | `05-web/tool-icons/hardstaq-touch-icon-opaque_180.png` | the home-screen icon (opaque on purpose: the transparent corners of `favicons-mainbus/apple-touch-icon.png` are painted black on some phones, which the kit's README names the opaque file for) |

Forgejo's other images (the default avatar and repository picture) stay
Forgejo's, and so does everything not named here: a file that is not in the
directory falls through to Forgejo's own.

Changing a file: copy the new one over it, byte for byte, then set the pod
annotation `mainbus.hardstaq.com/branding` in `../helmrelease.yaml` to

```sh
cd platform/forgejo/branding && LC_ALL=C sha256sum apple-touch-icon.png favicon.png favicon.svg logo.png logo.svg | sha256sum
```

`mainbus test` compares the two. No file may carry an XML comment, a script, a
`${` (Flux does not substitute the ConfigMap, but a copy with one is not the
kit's file) or an en dash, em dash or middle dot.
