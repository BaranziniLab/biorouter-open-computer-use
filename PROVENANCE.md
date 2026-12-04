# Provenance

Open Computer Use for Biorouter is licensed under Apache-2.0.
Made by the Baranzini Lab (Wanjun Gu, UCSF).

The helper is adapted from Open Computer Use 1.1.5 by Leo, licensed under MIT,
at commit `8ec5cdbce8e76d20dd59bc867343079098ef6613`. The pristine source
and its file manifest are in `vendor/open-computer-use/source/` and
`vendor/open-computer-use/source-manifest.json`. Thirteen local patches,
revision `ocua-3`, are applied at build time. The helper includes code derived
from Cua Driver and yabai. The Linux and Windows helpers also contain the Go
runtime and standard library. See `README.md` for the full credits and `NOTICE`
and `vendor/open-computer-use/NOTICE` for copyright and licence details.

Release builds produce a `provenance.json` identifying the source commit,
upstream pin and patch revision alongside the release checksums. Historical
release artifacts retain the metadata and names with which they were published.
