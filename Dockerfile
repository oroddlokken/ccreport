FROM ghcr.io/astral-sh/uv:0.13.5-python3.13-alpine@sha256:1fd17509ae6051e6cad9dc1b83705483c0b24a15740b3c4d230b6b6f2e2a0241 AS builder

RUN --mount=type=cache,id=ccreport-apk,sharing=locked,target=/var/cache/apk apk update && apk add git

WORKDIR /app

# --no-install-project keeps this layer cacheable: only pyproject.toml and
# uv.lock invalidate it, not a source change.
COPY pyproject.toml uv.lock ./
# Give every cache mount an id with this project's name. Without one, all apps that the
# same builder builds share the cache, and code run in one build can change the others.
RUN --mount=type=cache,id=ccreport-uv,target=/root/.cache uv sync --frozen --no-dev --no-install-project --compile-bytecode

FROM ghcr.io/astral-sh/uv:0.13.5-python3.13-alpine@sha256:1fd17509ae6051e6cad9dc1b83705483c0b24a15740b3c4d230b6b6f2e2a0241

# compileall is here because the base image has no .pyc for the standard library and
# `app` cannot write one; in this layer it is cached with the base.
RUN apk add --no-cache sqlite bash \
    && python3 -m compileall -q -j0 /usr/local/lib/python3.13

# root owns the venv and the source, so the server cannot rewrite its own code.
# Each COPY sets the owner: a `chown -R` after them would write the whole venv,
# about 110 MB, into a new layer on every source edit. No `COPY . .`: it copies
# whatever .dockerignore does not name.
RUN adduser -D -u 1000 app

ENV PYTHONPATH="/app/src"
ENV PATH="/app/.venv/bin:$PATH"
# The source belongs to root, and docker-compose.yml mounts ./src read-only, so a
# .pyc write would fail on every import.
ENV PYTHONDONTWRITEBYTECODE=1

COPY --from=builder --chown=root:root /app/.venv /app/.venv
# --chmod because a file that only its owner can read in the checkout would be
# unreadable to the server here.
COPY --chown=root:root --chmod=u=rwX,go=rX ./src /app/src
# Without this every start compiles the source again, since `app` cannot write a
# __pycache__ here. `uv sync --compile-bytecode` does the same for the venv.
RUN python3 -m compileall -q /app/src

WORKDIR /app

# docker seeds an empty named volume from the image path, ownership included,
# so a root-owned /data leaves the server unable to write its database.
RUN mkdir -p /data && chown app:app /data
USER app

EXPOSE 8787

# The repo's own entry point rather than granian directly: it reads the
# CCREPORT_SERVER_* environment. --workers is spelled out because argparse
# defaults it to 2 and one SQLite file wants one writer; docker-compose.yml
# overrides this command with --reload for development.
CMD ["python", "-m", "ccreport.server.fastapi_server", "--host", "0.0.0.0", "--workers", "1"]
