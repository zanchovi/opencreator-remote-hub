# syntax=docker/dockerfile:1
#
# OpenCreator Remote hub: Django + gunicorn, static served by whitenoise.
# Build:  docker build -t ocr-hub:dev .
#
# No secrets are needed or accepted at build time. collectstatic runs with throwaway
# values inline on its RUN line only, so nothing persists as ENV.

# Tag AND multi-arch index digest are pinned; bump both together.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# ---------------------------------------------------------------- builder --
FROM ${PYTHON_IMAGE} AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

# --only-binary keeps sdist build scripts from executing and means no compiler is needed.
# Uses requirements.lock (full freeze) when `make lock` has produced one, else requirements.txt.
COPY requirements.tx[t] requirements.loc[k] /tmp/
RUN f=/tmp/requirements.txt; [ -f /tmp/requirements.lock ] && f=/tmp/requirements.lock; \
    pip install --only-binary=:all: -r "$f" && pip check

WORKDIR /app
COPY . /app

# DJANGO_DEBUG is deliberately unset so settings select the production staticfiles backend
# (whitenoise manifest storage). Nothing here connects anywhere.
RUN DJANGO_SECRET_KEY=build-only DATA_DIR=/tmp/build \
    python manage.py collectstatic --noinput

# pip is not needed at runtime. Bytecode is compiled now (the app dir is not writable at runtime).
RUN pip uninstall --yes pip \
 && python -m compileall -q -j 0 /app /opt/venv

# ---------------------------------------------------------------- runtime --
FROM ${PYTHON_IMAGE} AS runtime

ARG GIT_SHA=unknown
ENV APP_VERSION=$GIT_SHA \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    DATA_DIR=/data

# age + pg_dump for `manage.py backup` (pg_dump 17 also dumps the compose Postgres 16).
RUN apt-get update \
 && apt-get install --yes --no-install-recommends age postgresql-client-17 \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin app \
 && mkdir /data /backups && chown 10001:10001 /data /backups && chmod 0700 /data /backups

# Root-owned, not writable by the app user: code must not be modifiable at runtime.
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /app /app

WORKDIR /app
USER 10001:10001
# Signing keys, the blob HMAC key and (if unset) the secret key live here; share it between
# the web, admin and worker containers.
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]

CMD ["gunicorn", "config.wsgi:application", "--config", "gunicorn.conf.py"]
