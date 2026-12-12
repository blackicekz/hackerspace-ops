# ADR 0010: Optional event renderer image

Status: proposed

Use a dedicated `events-runtime` target for the event publication bot. It shares the standard
Python system base and adds Node, Debian Chromium, and the extracted neutral Black Ice template.
Install Chromium and the locked Node dependencies before copying Python application sources so
application edits reuse those layers. The Python
adapter passes approved public facts as JSON and receives PNG bytes from the local CLI.

The layout compiler, its dependency lock and the neutral template are versioned in the repository
so a clean deploy checkout contains the inputs. A per-call temporary HTML file uses the packaged template directory as its base URL. The
neutral layout uses original CSS and system DejaVu fonts. Chromium can render with that directory mounted read-only.
The bot requires one process and uses the existing application database for state.

Use `compose.events.yaml` when preparing the event bot. It selects the dedicated image and mounts
the operator-owned Calendar credential read-only. The standard budget deployment uses the base
runtime. Both configurations use the existing Compose deployment boundary.

Verify the dedicated image on the deploy host and exercise both staging channels before enabling
event publication in production. Record the staged Calendar, channel roles and exact revision in
the event execution plan.
