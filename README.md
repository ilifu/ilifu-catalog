# ilifu Software Catalog

A web catalogue of the software available on the [ilifu](https://www.ilifu.ac.za/) HPC
cluster.

Software reaches ilifu users two ways — **Lua modules** (lmod) and **Singularity/Apptainer
containers** — and this application makes both searchable: which packages exist, which
versions are installed, which binaries each version puts on `PATH`, and their man pages.

Signed-in users get search, version detail, man pages and a software-request form. Anonymous
visitors get a names-only public list. Administrators configure which filesystem roots are
scanned.

## Status

| Milestone | Scope | State |
|---|---|---|
| **M0** | uv workspace, Docker Compose stack, pre-commit, CI/CD, Django skeleton | ✅ complete |
| **M1** | Domain models, snapshot contract, ingest API, diff engine, collector | ✅ complete |
| **M2** | Public list (anonymous, nightly regenerated) | ✅ complete |
| **M3** | Catalog browse + search | ✅ complete |
| **M4** | Version detail — man pages, binaries, environment, provenance | ✅ complete |
| **M5** | Software request form | ✅ complete |
| **M6** | Admin — scan roots, watcher status, request queue | ✅ complete |

All four screens of the handoff design are built. The one deliberate gap is a
**theme control**: three themes ship and every authenticated screen honours
`accounts.UserProfile.theme`, but nothing in the UI lets a user set it yet —
the handoff calls the theme "a user preference" and never designs the control.

## Architecture

The central constraint: **the application runs in Docker, but the data lives on cluster
storage.** A container cannot meaningfully run `module show` or `apptainer exec` against
ilifu. So the system is split in two.

```
  ilifu cluster node                       Docker host
  ┌────────────────────┐                   ┌─────────────────────────────────┐
  │  ilifu-collector   │                   │  Caddy — TLS, routing           │
  │   · parse *.lua    │                   │    ↓                            │
  │   · walk PATH,     │   HTTPS           │  Django + django-ninja          │
  │     MANPATH        │   chunked   ────► │    ↓ enqueue                    │
  │   · apptainer exec │   snapshot        │  Celery worker + beat           │
  │   · read raw roff  │   bearer token    │    ↓                            │
  │   · watchdog       │                   │  Postgres — FTS + pg_trgm       │
  └────────────────────┘                   │  Redis — broker, cache, session │
                                           └─────────────────────────────────┘
```

The collector **never** touches the database. Django **never** touches cluster storage. The
only coupling between them is the payload schema in `contracts/`, which both import — and a
test asserts the collector's dependency closure contains nothing Django-shaped.

Some consequences worth knowing before reading the code:

- **Ingest is a full snapshot per scan root**, uploaded in chunks. The server diffs it
  against current state and writes `ChangeEvent` rows. This is idempotent, self-healing, and
  detects removals for free — none of which is true of delta-based ingest.
- **The collector ships raw roff; the server renders it.** So a sanitiser fix can re-render
  everything without a rescan, `?raw=1` costs nothing, and rendering stays testable in CI.
- **Domains are not inferred.** Package categories come from an editable keyword rule table
  plus an `Uncategorised` bucket for triage. Guessing them was considered and rejected.

## Quick start

Requires Docker and [uv](https://docs.astral.sh/uv/). Nothing else — the stack is
self-contained.

```bash
cp .env.example .env          # safe development defaults, no real secrets
docker compose up -d
curl localhost/healthz        # {"status": "ok"}
```

Six services come up: `caddy`, `web`, `worker`, `beat`, `db`, `redis`. Caddy serves plain
HTTP on `:80` in development; setting `SITE_ADDRESS` to a real hostname makes it provision
TLS automatically, with no other change.

## Development

```bash
uv sync --all-packages              # install every workspace member plus dev tools
uv run pre-commit install           # ruff, mypy, djlint, hygiene, uv lock check
uv run pytest                       # run the suite
uv run pytest -k <pattern>          # a single test or subset
uv run coverage run -m pytest && uv run coverage report
```

`uv`, never pip. Note the `--all-packages`: the workspace root is a virtual project with no
dependencies of its own, so a bare `uv sync` installs nothing at all.

**Tests come first.** Write the failing test, then the implementation. Test names read
`test_should_<behavior>_when_<condition>`.

**Coverage is gated twice in CI.** The project as a whole must stay above 95%. A second,
narrower gate requires **100%** on the modules where a bug is silent rather than loud — the
ingest diff engine, the man renderer, the category mapper, the OIDC claim mapping, and the
collector's parsers. Reaching that number with assertion-free tests defeats the point; the
gate exists to make those modules trustworthy, not to produce a badge.

## Repository layout

A [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/) with three
members. The split is load-bearing, not cosmetic — it is what keeps Django off the cluster
login node.

```
contracts/    shared Pydantic snapshot schema — the only code both sides import
collector/    cluster-side scanner. httpx, typer, watchdog. Never Django.
catalog/      the Django application
docker/       image definition and entrypoint
design_handoff_ilifu_software_catalog/
              read-only design reference — see below
```

Install the collector on a cluster node with `uv tool install ./collector`; it pulls in
almost nothing.

## Configuration

One set of variable names, read identically by Compose, Django settings and CI. See
`.env.example` for the annotated list.

| Variable | Purpose |
|---|---|
| `DJANGO_SETTINGS_MODULE` | `…settings.dev` / `.prod` / `.test` |
| `DJANGO_SECRET_KEY` | Django secret; generate a fresh one per deployment |
| `DJANGO_DEBUG` | `1` or `0` |
| `DJANGO_ALLOWED_HOSTS` | comma-separated hostnames |
| `DATABASE_URL` | Postgres connection string |
| `REDIS_URL` | Django cache and sessions |
| `CELERY_BROKER_URL` | Celery broker — a separate logical Redis database |
| `SITE_ADDRESS` | Caddy site address; `:80` in dev, real hostname in prod |
| `SUPPORT_EMAIL` | shown to users; receives software requests |

`compose.prod.yaml` pins `settings.prod` per service, so a stale `.env` cannot boot the
production stack in debug mode.

## Deployment

GitHub Actions runs lint, tests and both coverage gates on every pull request. On merge to
`main` it additionally builds the image, pushes it to GHCR tagged with the commit SHA, and
deploys by SSH — so the artifact that was tested is the artifact that ships.

The deploy job skips cleanly while the `DEPLOY_HOST` secret is unset. Configure
`DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY` and `DEPLOY_PATH` to enable it.

Every action is pinned to a full `vX.Y.Z` tag rather than a moving major — see the note at
the top of `.github/workflows/ci.yml` for why.

## Open

Known gaps, ranked by what to fix first. Each was found by review and deliberately left
rather than overlooked.

1. **No theme control.** Three themes ship and every authenticated screen honours
   `UserProfile.theme`, but nothing in the UI writes it — the only shipped feature a user
   cannot reach. The handoff calls the theme "a user preference" and never designs the
   control, so the read path was wired and the control was not invented. Smallest honest
   step: a three-item control in the header posting to `POST /software/preferences`.
2. **`/api/docs` and `/api/openapi.json` are anonymous in production.** They expose the
   ingest contract's endpoint paths and payload schemas. No catalogue data leaks and the
   endpoints themselves are bearer-token gated, so this is disclosure rather than access.
   Fix is `docs_url=None` when `DEBUG` is off — left as a deliberate call because it changes
   the production API surface.
3. **The public list renders duplicate chips for same-named packages.** `Package.name` is
   not unique (only `slug` is), so `blast` as a container and `blast` as a module are two
   indistinguishable chips. The catalog screen disambiguates with its `mod`/`sif` tag; the
   public page deliberately has none. Needs a product decision first — on a names-only page,
   is that one thing the cluster has, or two?
4. **`rescan all` records an intention, not an action.** The collector runs on a cluster
   node and pushes; there is no server-to-collector channel. The screen says so plainly.
   Closing it needs a poll endpoint or a queue the collector subscribes to.
5. **`docs` and `request an account` are dead anchors** on all four screens, pending a real
   documentation URL and an account-request flow.
6. **Four admin numbers are unmeasurable** under the current snapshot contract: rescan
   duration, failed jobs, job count, and live watcher liveness. Each is shown as
   `not measured` or replaced with something real rather than estimated. Closing them means
   the collector reporting durations and outcomes, so both sides of `contracts/` move.
7. **Four collector/ingest robustness defects** are recorded as `# TODO:` at their sites —
   an unreadable directory aborts a whole scan, `apptainer exec` has no timeout, concurrent
   applies for one root are unserialised, and the container digest-skip never engages.
   The concurrency one is now slightly more reachable than it was: `/complete` enqueues an
   apply on every call rather than only the first (see the NOTE on `api.complete_snapshot_view`),
   so a collector retrying a dropped response can put two applies for one root in the queue
   seconds apart. Both are correct in isolation and the second is a no-op, but they are still
   unserialised against each other.
8. **A staged snapshot can still be lost if the worker is down for over an hour.** Staging
   lives in Redis with a TTL (`COMPLETED_SNAPSHOT_RETENTION_SECONDS`), so a snapshot whose
   apply never gets picked up inside that window is gone, and the collector has already been
   told 202. `tasks.py` logs it at ERROR so it is visible rather than silent, and the next
   scan re-uploads — but closing it properly means staging somewhere durable.
9. **`docker compose up` needs a `.env` despite the settings defaults.**
   `settings/base.py` defaults every variable so the stack runs on a fresh clone, but
   `docker/entrypoint.sh` reads `os.environ['DATABASE_URL']` directly, with no default, so
   without a `.env` the web container loops on `postgres not ready yet ('DATABASE_URL')`
   until it gives up. `cp .env.example .env` is the documented first step anyway; the two
   sources of defaults should still agree.

## Design reference

`design_handoff_ilifu_software_catalog/` holds the design specification and two HTML
prototypes. It is **read-only** — never edit or reformat it.

- `ilifu Software Catalog.dc.html` — the hi-fi design. **Build from this.**
- `ilifu Software Catalog Wireframes.dc.html` — earlier exploration. Useful for rationale
  and rejected alternatives; do not build from it.
- `README.md` — the full specification: every screen, its exact spacing and type, the
  interaction rules, and the design tokens.

Open either file directly in a browser. `CLAUDE.md` summarises the decisions that are easy
to get wrong when working from them.
