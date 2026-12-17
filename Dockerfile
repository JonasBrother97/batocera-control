# syntax=docker/dockerfile:1
# Base images pinned by digest; apk packages pinned to Alpine v3.25 versions.
# No `apk upgrade` / package drift at build time: update these pins intentionally.
ARG PYTHON_BUILDER=python:3.14-alpine@sha256:fc403c2c50f4565c87acd31ec1c134cd3bbd7819a35f3018307515d7ed1f6c86
ARG RUNTIME_BASE=alpine:3.25.1@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e

FROM ${PYTHON_BUILDER} AS builder
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: --target /opt/site-packages -r requirements.txt

FROM ${RUNTIME_BASE}
ARG APP_VERSION=0.1.0
LABEL org.opencontainers.image.title="batocera-control" \
      org.opencontainers.image.description="Control a Batocera box from the browser" \
      org.opencontainers.image.source="https://github.com/JonasBrother97/batocera-control"
# Runtime only: Python 3.14 (matching the builder ABI) and OpenSSH client tools.
# Exact versions from Alpine v3.25 main; ca-certificates comes from the base.
RUN apk add --no-cache \
    busybox=1.38.0-r10 \
    busybox-binsh=1.38.0-r10 \
    libbz2=1.0.8-r6 \
    libedit=20260512.3.1-r0 \
    libexpat=2.11.0-r0 \
    libffi=3.8.3-r0 \
    libncursesw=6.6_p20261114-r0 \
    libpanelw=6.6_p20261114-r0 \
    mpdecimal=4.0.1-r0 \
    ncurses-terminfo-base=6.6_p20261114-r0 \
    openssh-client-common=10.6_p2-r0 \
    openssh-client-default=10.6_p2-r0 \
    openssh-keygen=10.6_p2-r0 \
    python3=3.14.11-r0 \
    readline=8.3.3-r1 \
    sqlite-libs=3.54.1-r1 \
    ssl_client=1.38.0-r10 \
    xz-libs=5.8.5-r0
WORKDIR /app
COPY --from=builder /opt/site-packages /opt/site-packages
COPY app/ ./app/
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/opt/site-packages \
    HOME=/data \
    BATOCERA_CONTROL_DATA=/data \
    APP_VERSION=${APP_VERSION}
RUN addgroup -S -g 10001 app \
    && adduser -S -D -H -u 10001 -h /data -s /sbin/nologin -G app app \
    && mkdir -p /data/staging /data/ssh /data/tmp \
    && chown -R 10001:10001 /data /app
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/api/health || exit 1
CMD ["python3", "-m", "uvicorn", "main:app", "--app-dir", "/app/app", "--host", "0.0.0.0", "--port", "8080"]
