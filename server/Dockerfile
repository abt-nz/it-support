# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# it-support relay image. Build from the repository root (the MSI source in installer/ lives outside server/):
#   docker build -f server/Dockerfile -t it-support:<tag> .
FROM python:3.12-slim AS relay

WORKDIR /app

# ffmpeg: forced session recording (image2pipe MJPEG -> Matroska). wixl: builds the MSI installer. msitools: msiinfo
# (inspection of a built MSI). tesseract-ocr (+ eng, rus packs; the `ocr_lang` setting): support_find_text.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg wixl msitools tesseract-ocr tesseract-ocr-eng tesseract-ocr-rus \
    && rm -rf /var/lib/apt/lists/*

# Dependencies: exactly the versions and hashes of server/uv.lock (requirements.lock.txt is its committed export;
# tools/ci/check-lock.sh fails CI when the two drift). Own layer: it changes only with the lock. Runtime only: the test
# extra has its own export (requirements-test.lock.txt) that the image never installs.
COPY server/requirements.lock.txt /app/server/requirements.lock.txt
RUN pip install --no-cache-dir --require-hashes -r /app/server/requirements.lock.txt
# The package itself (the web viewer, served at /view, is package data); its dependencies are installed above.
COPY server/pyproject.toml /app/server/pyproject.toml
COPY server/src /app/server/src
RUN pip install --no-cache-dir --no-deps /app/server
# wixl source of the MSI: support.wxs (the default `wxs_path` setting points here).
COPY installer /app/installer

# Unprivileged user. The three volumes are owned by it; a bind mount must be writable by uid 10001.
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /app --shell /usr/sbin/nologin itsupport \
    && mkdir -p /var/lib/it-support/data /var/lib/it-support/storage /var/lib/it-support/dist \
    && chown -R itsupport:itsupport /var/lib/it-support

# data: sqlite databases and built MSIs. storage: journal and recordings. dist: the signed daemon release.
VOLUME ["/var/lib/it-support/data", "/var/lib/it-support/storage", "/var/lib/it-support/dist"]

EXPOSE 8130

# The MCP Registry accepts this image for the server named here (the `name` in server.json); ghcr.io links the package
# to the repository named in the source label.
LABEL io.modelcontextprotocol.server.name="io.github.abt-nz/it-support"
LABEL org.opencontainers.image.source="https://github.com/abt-nz/it-support"

# Build provenance stamp. TAIL placement is a cache invariant, not style: an ARG invalidates every layer below it.
# The `unknown` default is deliberate.
ARG GIT_SHA=unknown
LABEL org.opencontainers.image.revision="$GIT_SHA"
RUN printf '%s\n' "$GIT_SHA" > /app/GIT_SHA

USER itsupport

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8130/healthz', timeout=4).status == 200 else 1)"]

# `it-support serve` starts uvicorn with the right flags: the relay's own websocket limits (small until login, then a
# 16 MiB message cap: an exec result frame carries up to 1 MiB of stdout and stderr each, JSON-escaped), per-message
# deflate off (screen tiles are JPEG already) and proxy headers off (the relay itself decides whose X-Forwarded-For to believe: IT_SUPPORT_TRUSTED_PROXIES).
CMD ["it-support", "serve"]
