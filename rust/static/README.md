The MainBus UI's static files (`style.css`, and the brand files below), embedded in the
binary and served under `/static/` (`src/ui/mod.rs`, `static_file`).

The brand files are copied byte for byte from the hardstaq brand kit (`branding_prime/kit`);
never edit, crop or recolour them, replace them with a newer copy from the kit instead. They
carry the original mark, only resized, at every size.

- `logo-light.svg`: `branding_prime/kit/02-logo/mainbus/hardstaq-mainbus-lockup-mark-horizontal_for-light-backgrounds.svg`
  (the hardstaq mark with MainBus, carbon text, for a light page).
- `logo-dark.svg`: `branding_prime/kit/02-logo/mainbus/hardstaq-mainbus-lockup-mark-horizontal_for-dark-backgrounds.svg`
  (white text, for a dark page).
- `favicon.svg`: `branding_prime/kit/05-web/favicons-mainbus/favicon.svg` (the tab icon; the mark fills it).

They stay SVG text in UTF-8: `tests/render/validate.py` reads every file here as text.
