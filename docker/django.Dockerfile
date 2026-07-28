# syntax=docker/dockerfile:1.7
#
# Multi-stage image shared by the web, worker and beat services of the ilifu
# Software Catalog. The builder stage resolves the uv workspace into a
# virtual environment; the runtime stage is the slim image that actually
# ships, running as a non-root user.
#
# Build with:  docker build -f docker/django.Dockerfile .
# (build context must be the repository root)

########################################################################
# Stage: builder
########################################################################
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder

# Keep uv from re-downloading a Python interpreter (the base image already
# has the right one) and make the resulting venv self-contained (copies
# rather than hardlinks) so it survives being copied into another stage.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Copy the workspace and member manifests first so dependency resolution is
# cached independently of day-to-day source edits.
COPY pyproject.toml uv.lock ./
COPY contracts/pyproject.toml contracts/pyproject.toml
COPY collector/pyproject.toml collector/pyproject.toml
COPY catalog/pyproject.toml catalog/pyproject.toml

# Now bring in the source of the two members this image actually installs.
# ilifu-catalog-collector is deliberately absent: it runs on a cluster login
# node, never here, and keeping it out means httpx/watchdog/typer never enter
# the runtime image. Only its manifest is copied above, because uv needs every
# member manifest present to resolve the workspace against uv.lock.
COPY contracts/src contracts/src
COPY catalog/src catalog/src
COPY catalog/manage.py catalog/manage.py

# --frozen: fail rather than silently updating uv.lock.
# --no-dev: skip the pytest/mypy/ruff/etc dependency group; it has no place
# in a runtime image.
# --package ilifu-catalog: the workspace root is a virtual project
# (`[tool.uv] package = false`) with no dependencies of its own, so a bare
# `uv sync` installs *nothing at all* — not even Django. Naming the package
# installs ilifu-catalog plus its dependency tree, with ilifu-catalog-contracts
# resolved from the workspace as an editable install.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package ilifu-catalog

########################################################################
# Stage: runtime
########################################################################
FROM python:3.13-slim-bookworm AS runtime

# mandoc is a runtime dependency of ilifu_catalog: a later milestone renders
# roff man pages to HTML at software-ingest time by shelling out to it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends mandoc \
    && rm -rf /var/lib/apt/lists/*

# Non-root application user. Fixed uid/gid so bind-mounted volumes created
# in development (which run as this same image) have predictable ownership.
RUN groupadd --system --gid 1000 ilifu \
    && useradd --system --uid 1000 --gid ilifu --create-home --home-dir /home/ilifu ilifu

# Celery beat persists its schedule (last-run times per periodic task) to a
# shelve file. It defaults to writing `celerybeat-schedule` into the working
# directory, which is root-owned, so beat crash-loops on PermissionError as
# the unprivileged user. Give it a writable directory of its own; compose
# mounts a named volume here so the schedule survives container replacement.
RUN install -d -o ilifu -g ilifu /var/lib/celery

WORKDIR /app

# The virtual environment and the (editable-installed) workspace source it
# points at. Editable installs mean the venv's site-packages hold a path
# reference back to these exact source directories, which is also what lets
# compose.yaml bind-mount over catalog/src and contracts/src for live reload
# in development without rebuilding the image.
COPY --from=builder --chown=ilifu:ilifu /app/.venv /app/.venv
COPY --from=builder --chown=ilifu:ilifu /app/contracts /app/contracts
COPY --from=builder --chown=ilifu:ilifu /app/catalog /app/catalog

COPY --chown=ilifu:ilifu docker/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# manage.py is expected at /app/manage.py by the entrypoint and by
# `docker compose exec web python manage.py ...` during development.
RUN ln -s /app/catalog/manage.py /app/manage.py

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DJANGO_SETTINGS_MODULE=ilifu_catalog.settings.dev

USER ilifu

EXPOSE 8000

ENTRYPOINT ["/app/entrypoint.sh"]
# Overridden per-service in compose.yaml / compose.prod.yaml (worker, beat);
# this default is only what you get running the image with no command.
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]
