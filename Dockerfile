FROM python:3.14-slim-trixie AS dependencies
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-python-downloads --no-build --no-cache

FROM python:3.14-slim-trixie
ARG LESORUB_VARIANT=full
LABEL org.opencontainers.image.title="Lesorub" \
      org.opencontainers.image.source="https://github.com/kotofor/Lesorub" \
      io.github.kotofor.lesorub.variant="${LESORUB_VARIANT}"
RUN case "$LESORUB_VARIANT" in \
        full) set -- openssh-client ;; \
        lite) set -- ;; \
        *) echo "LESORUB_VARIANT must be full or lite" >&2; exit 1 ;; \
    esac \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata "$@" \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 calllog \
    && useradd --uid 10001 --gid 10001 --no-log-init --home-dir /var/lib/calllog --shell /usr/sbin/nologin calllog \
    && install -d -o calllog -g calllog -m 0700 /var/lib/calllog /var/lib/calllog/.ssh /data /data/inbox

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
ENTRYPOINT ["/app/.venv/bin/python", "-m", "calllog"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]
