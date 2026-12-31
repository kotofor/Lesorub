FROM python:3.15-alpine3.25@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b AS base
# Apply stable-branch fixes even when the Python image has not been republished yet.
RUN apk --no-cache upgrade

FROM base AS dependencies
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-python-downloads --no-build --no-cache

FROM base
ARG LESORUB_VARIANT=full
LABEL org.opencontainers.image.title="Lesorub" \
      org.opencontainers.image.source="https://github.com/kotofor/Lesorub" \
      io.github.kotofor.lesorub.variant="${LESORUB_VARIANT}"
# The final image uses the locked venv and needs no package installer for Python.
RUN case "$LESORUB_VARIANT" in \
        full) set -- openssh-client-default ;; \
        lite) set -- ;; \
        *) echo "LESORUB_VARIANT must be full or lite" >&2; exit 1 ;; \
    esac \
    && apk add --no-cache tzdata "$@" \
    && python -m pip --disable-pip-version-check --no-cache-dir uninstall --yes pip \
    && rm -rf /usr/local/lib/python*/ensurepip \
    && addgroup -S -g 10001 calllog \
    && adduser -S -D -H -u 10001 -G calllog -h /var/lib/calllog -s /sbin/nologin calllog \
    && mkdir -p /var/lib/calllog/.ssh /data/inbox \
    && chown -R calllog:calllog /var/lib/calllog /data \
    && chmod 0700 /var/lib/calllog /var/lib/calllog/.ssh /data /data/inbox

ENV HOME=/var/lib/calllog \
    CDR_DB=/data/calls.sqlite3 \
    CDR_INBOX=/data/inbox \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=dependencies /app/.venv /app/.venv
COPY calllog/ ./calllog/
COPY examples/cdr_Demo_01_202611240900_1 examples/cmr_Demo_01_202611240900_1 ./examples/
COPY LICENSE pyproject.toml ./
# COPY preserves host modes, including a private checkout made with umask 077.
RUN chmod -R u=rwX,go=rX /app/calllog /app/examples /app/LICENSE /app/pyproject.toml

USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=4 \
    CMD ["/app/.venv/bin/python", "-c", "from http.client import HTTPConnection; c = HTTPConnection('127.0.0.1', 8080, timeout=3); c.request('GET', '/healthz'); raise SystemExit(c.getresponse().status != 200)"]
ENTRYPOINT ["/app/.venv/bin/python", "-m", "calllog"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]
