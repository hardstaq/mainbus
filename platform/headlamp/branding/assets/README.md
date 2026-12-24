The brand files that `../main.js` inlines (as base64 `data:` URIs, so the plugin needs no
request), copied byte for byte from the hardstaq brand kit (`branding_prime/kit`). They carry
the original mark, only resized, at every size.
Never edit, crop or recolour them: replace them with a newer copy from the kit,
then put the new base64 into `../main.js` and the new sha256 into the HelmRelease's
`checksum/branding` (`mainbus test` decodes the plugin's three URIs and compares them with these
files, and prints the sha256 it expects).

- `hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg`:
  `branding_prime/kit/02-logo/mainbus/hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg`
  (the hardstaq mark with MainBus, carbon text; the logo in the light theme).
- `hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg`:
  `branding_prime/kit/02-logo/mainbus/hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg`
  (white text; the logo in the dark theme).
- `hardstaq-icon-square.svg`: `branding_prime/kit/05-web/tool-icons/hardstaq-icon-square.svg`
  (the square icon, one file for both themes; the logo when the sidebar is collapsed).

The two lockups are also the MainBus UI's `rust/static/logo-light.svg` and `logo-dark.svg`.
