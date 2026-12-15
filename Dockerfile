# syntax=docker/dockerfile:1
FROM python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a AS system-runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /workspace
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
CMD ["python", "-m", "hackerspace_agent"]

FROM system-runtime AS runtime
COPY projects/ ./projects/
RUN pip install --no-cache-dir ./projects/backend ./projects/agent

FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS event-poster-deps
ENV PUPPETEER_SKIP_DOWNLOAD=true
WORKDIR /opt/blackice-poster/poster-layout
COPY tools/event-poster/poster-layout/package*.json ./
RUN npm ci --omit=dev

FROM system-runtime AS events-runtime
ENV PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium
RUN sed -i "s|http://deb.debian.org|https://deb.debian.org|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends chromium \
    && rm -rf /var/lib/apt/lists/*
COPY --from=event-poster-deps /usr/local/bin/node /usr/local/bin/node
COPY --from=event-poster-deps /opt/blackice-poster/poster-layout/node_modules /opt/blackice-poster/poster-layout/node_modules
COPY projects/ ./projects/
RUN pip install --no-cache-dir ./projects/backend ./projects/agent
COPY tools/event-poster/ /opt/blackice-poster/

FROM system-runtime AS development
RUN pip install --no-cache-dir mypy==1.17.1 ruff==0.12.8
COPY projects/ ./projects/
RUN pip install --no-cache-dir ./projects/backend ./projects/agent
COPY pyproject.toml ./
COPY scripts/ ./scripts/
COPY tests/ ./tests/
COPY specs/ ./specs/
COPY AGENTS.md README.md ./
ENTRYPOINT ["/bin/sh", "./scripts/dev"]
CMD ["check"]
