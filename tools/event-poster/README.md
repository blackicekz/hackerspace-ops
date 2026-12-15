# Event poster renderer

This directory packages the extracted neutral Black Ice template and its local CLI. The template
and generator came from the local extraction of blackicekz/poster-generator at
`a4662e450ae650bb129da41f51013cc1e4a66e64`. The layout compiler and original dependency lock came from
the local extraction of blackicekz/poster-layout at `8926db22a17dfbef8c6d78e1f0dc42d54613647e`.
Both source package manifests declare ISC. The local extractions include changes beyond those
base commits. This snapshot uses the extracted default template structure with original CSS backgrounds, a text wordmark and system DejaVu fonts. The current lock selects Puppeteer Core and uses system Chromium. It runs without either
Telegram generator bot, their example inputs, or their environment files.

The `events-runtime` image builds the locked Node dependencies and installs Chromium.
The renderer writes per-call HTML in a temporary directory, resolves relative template resources locally, and removes the temporary files after rendering.

For a local image smoke test, build with
`docker build --target events-runtime -t blackice-event-runtime:local .` and run
`./scripts/event-poster-smoke`. The test renders four synthetic previews with network access
disabled and prints the output directory for visual review. The date-only pair uses the same color. A third preview covers a multi-day event and a fourth uses a synthetic author photo.

The D&D channel uses `event-dd`, a square layout with the existing Black Ice
D&D background from `communications/dnd/tools/poster-generator/templates/event-dd/assets/backgrounds/plot.png`
(the poster-generator snapshot documented in `POSTER-GENERATOR-RULES.md`).
The bundled WebP is a resized encoding of that artwork. A supplied author
image replaces the default artwork under the same text overlay.

The main channel's default and speaker layouts use the established Black Ice
monochrome backgrounds from the corresponding legacy `event-default` and
`event-meetup` templates. The bundled WebP files preserve those source images.

Each layout sets a default headline face. The general poster uses DejaVu Sans
Condensed, the portrait poster uses DejaVu Sans, and the D&D poster uses DejaVu
Serif. The author or agent can pick a sans-serif, serif, or monospace headline.
Choosing the default restores the layout's original face. Details use DejaVu Sans.

The shared `poster-generator/templates/brand/` assets come from the existing Black Ice poster-generator templates. Pobeda is the default headline face. On-site covers show the Black Ice street address, and off-site covers show the organizer’s supplied venue.
