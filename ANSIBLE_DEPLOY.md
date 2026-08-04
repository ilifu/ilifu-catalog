# Deploying the ilifu Software Catalog

**What you are deploying:** a small Django website where ilifu users browse and search the
software installed on the cluster — modules and containers, their versions, the commands
they provide, and their man pages. It runs as six Docker containers on a single host (the
web app, a background worker and scheduler, Postgres, Redis, and Caddy in front doing TLS),
and users sign in with their existing ilifu credentials via Keycloak. The catalogue's data
does not come from the web host at all: a separate scanner runs on a cluster node with the
software trees mounted, and pushes what it finds to the site over HTTPS.

The live instance is at **https://catalogue.ilifu.ac.za** (note the spelling — the host is
`catalogue`, with the "ue").

This repository builds and publishes an image. It does **not** deploy — that is owned by a
separate repository running Ansible. This file is the contract between the two, written for
someone holding the Ansible repo who has never read this codebase.

The short version: pull a tagged image from GHCR, drop four files and a `.env` on the host,
and run `docker compose up -d`. The container's entrypoint does the rest, including
migrations. Most of what follows is the detail that makes that safe.

## 1. What CI hands over

On merge to `main`, `.github/workflows/ci.yml` builds `docker/django.Dockerfile` and pushes
two tags to GitHub Container Registry:

```
ghcr.io/<repository-owner>/ilifu-catalog:<git-sha>
ghcr.io/<repository-owner>/ilifu-catalog:latest
```

The owner segment is lowercased, because GHCR requires a lowercase path and GitHub does not
guarantee one. Nothing is pushed from a pull request, and nothing is pushed if `lint` or
`test` fails — so **whatever tag exists has passed the full suite and both coverage gates.**

**Deploy the SHA tag, not `latest`.** `latest` moves under you; a SHA tag is what makes a
rollback a one-line change and a running host's version answerable.

Pulling needs a GHCR credential (`docker login ghcr.io` with a PAT carrying `read:packages`,
or a repo-scoped token) unless the package is made public.

## 2. What must exist on the host

- Docker Engine with Compose v2 (`docker compose`, not `docker-compose`).
- Four files from this repository, at a path of your choosing:
  `compose.yaml`, `compose.prod.yaml`, `Caddyfile`, and a `.env` you generate.
- Outbound network to GHCR, to your Keycloak, and — if Caddy is terminating TLS itself —
  inbound 80 and 443 so it can complete an ACME challenge.

The four named volumes are created by Compose on first `up`; they do not need pre-seeding,
but they **do** need backing up:

| volume | holds | losing it means |
|---|---|---|
| `pgdata` | the entire catalogue | total data loss |
| `beat_schedule` | Celery beat's shelve of last-run times | one duplicated nightly job |
| `caddy_data` | TLS certificates and ACME account | re-issuance, and rate limits if churned |
| `caddy_config` | Caddy's autosaved config | nothing important |

## 3. The six services

All six come from `compose.yaml`, with `compose.prod.yaml` layered on top. Three of them run
this project's image; three are stock.

| service | image | role |
|---|---|---|
| `web` | `ilifu-catalog` | gunicorn, 4 workers × 4 threads (gthread), on `:8000`. Serves every screen and `/api/ingest/*`. |
| `worker` | `ilifu-catalog` | Celery worker. Applies uploaded snapshots off the request cycle. |
| `beat` | `ilifu-catalog` | Celery beat. **One** scheduled job: regenerate the public list at 02:00. |
| `db` | `postgres:17-alpine` | Postgres 17. Full-text search plus `pg_trgm`; both are load-bearing. |
| `redis` | `redis:7-alpine` | Cache, sessions, Celery broker, and staged ingest snapshots. |
| `caddy` | `caddy:2-alpine` | TLS and reverse proxy on `:80`/`:443` → `web:8000`. |

Two deliberate choices that look like omissions:

- **Redis has no persistence and no password.** It holds only regenerable state, and it is
  not published outside the Compose network. If you expose it, that changes.
- **Static files are served by WhiteNoise inside Django**, not by Caddy. Caddy never reads
  files from disk, which is why it needs no volume mount for them.

`web`, `worker` and `beat` all wait for `db` and `redis` to report healthy before starting,
and all three are `restart: unless-stopped` (the stock three become `restart: always` in
production).

## 4. Environment

`.env` sits beside the compose files and is loaded by the three application services.
`README.md` §Configuration has the full annotated table and `.env.example` has the
commented template — this section covers only what a deployment must get right.

Settings are a typed `pydantic-settings` model (`settings/base.py::Settings`), so a
malformed value fails at container start rather than at first use.

### Required in production — no default exists

`settings/prod.py::ProductionSettings` re-declares these **without** defaults. Omit one and
the container refuses to boot. That is intentional: the alternative is a production stack
quietly running on a shared placeholder.

| variable | notes |
|---|---|
| `DJANGO_SECRET_KEY` | generate fresh, per deployment; rotating it invalidates all sessions |
| `DJANGO_ALLOWED_HOSTS` | comma-separated, no spaces, no brackets — it is parsed as a plain string |
| `OIDC_RP_CLIENT_ID` | Keycloak client |
| `OIDC_RP_CLIENT_SECRET` | Keycloak client secret |
| `OIDC_OP_AUTHORIZATION_ENDPOINT` | **front-channel** — the browser is redirected here, so it must be externally reachable |
| `OIDC_OP_TOKEN_ENDPOINT` | back-channel — fetched by the app server |
| `OIDC_OP_USER_ENDPOINT` | back-channel |
| `OIDC_OP_JWKS_ENDPOINT` | back-channel |
| `ILIFU_ADMIN_EMAILS` | comma-separated email addresses; parsed as a plain string like the hosts list. **Nobody can reach the admin screen without this**, which is why it has no default in production |
| `EMAIL_HOST` | SMTP relay for the software-request notification (e.g. `smtp-relay.gmail.com`); port/TLS/credentials have working defaults for that relay's IP-allowlist mode |
| `DEFAULT_FROM_EMAIL` | the notification's From address — relays reject Django's `webmaster@localhost` fallback, so a deployment must state a real one |
| `EMAIL_USE_SSL` | only for an implicit-SSL relay (usually port 465) — and then set **both** `EMAIL_USE_SSL=1` *and* `EMAIL_USE_TLS=0`. TLS defaults on for the 587+STARTTLS mode, and the pair together is refused **at boot**: setting only `EMAIL_USE_SSL=1` takes the whole site down, not just email |

Against real Keycloak all four endpoints are externally reachable and the front/back-channel
distinction disappears; it only matters against the in-process development issuer.

### Admin access, and how to revoke it

Admin is **not** a Keycloak group. The ilifu realm sends no `groups` claim and no
`realm_access` claim, so there is nothing on the SSO side to configure and nothing for SSO
ops to maintain. Instead, `ILIFU_ADMIN_EMAILS` lists the addresses that get admin, the app
compares the `email` claim against it at each login, and writes the *result* into the
`ilifu-software-admin` Django group.

Three consequences the playbook and its operators need to know:

1. **The app stores no email address at all** — not on the user, not hashed, not in a log
   line. Only the group membership persists. So the catalogue cannot tell you who its admins
   *ought* to be without a login to read claims from, and there is no reconciliation job.
2. **An address only grants admin if the claim carries `email_verified: true`.** If the realm
   permits self-service email changes, an unverified match would be a self-promotion route,
   so it is refused and logged (by subject, never by address). If admins are unexpectedly
   locked out, check that the realm populates that claim.
3. **The realm must grant this client the `profile` client scope.** The app asks for it
   (`OIDC_RP_SCOPES` defaults to `openid email profile`) and reads `preferred_username`,
   `name`, `given_name` and `family_name` from it. A client the realm *cannot* grant
   `profile` answers `invalid_scope` to every authorize request — all logins fail — in
   which case `OIDC_RP_SCOPES=openid email` in the `.env` degrades gracefully (users keep
   working, names fall back) while Keycloak is fixed.

**Revoking an admin takes three steps, and the third is not optional:**

```
1. remove the address from ILIFU_ADMIN_EMAILS
2. redeploy, so all three app containers read the new value
3. docker compose exec -T web python manage.py revoke_software_admins
```

Step 3 exists because membership is only re-derived at *login*: without it, the removed
admin's existing session keeps working for up to `SESSION_COOKIE_AGE` — Django's default is
two weeks. The command empties the group (everyone still listed earns it back at their next
sign-in), deletes every session row **and** clears the default cache. That last part is the
trap: `SESSION_ENGINE` is `cached_db`, which reads the cache before the database and trusts
it, so deleting session rows by hand signs nobody out. Use the command rather than SQL.

### One realm-configuration dependency worth recording

Users are matched on the OIDC `sub`, stored in `accounts.OIDCIdentity`. OIDC only guarantees
`sub` is stable for a given issuer **and client**, so switching the realm to pairwise subject
identifiers, or pointing the deployment at a different `OIDC_RP_CLIENT_ID`, invalidates every
row at once. The symptom is not an error: every user silently gets a brand-new account with
an empty request history.

### Required in practice, but with a working default

`DATABASE_URL`, `REDIS_URL`, `CELERY_BROKER_URL`, `INGEST_REDIS_URL`, `SITE_ADDRESS`.
The defaults point at the Compose service names and are correct for the standard topology;
set them explicitly anyway, so the file states the deployment rather than relying on it.

`SITE_ADDRESS` is the one to get right: Caddy reads it as its site address. `:80` serves
plain HTTP; a bare hostname (`catalogue.ilifu.ac.za`) switches Caddy into obtaining and
renewing a certificate for that name automatically.

`DB_CONN_MAX_AGE` (default `60`) is how long, in seconds, each thread holds its Postgres
connection open between requests; `DB_CONN_HEALTH_CHECKS` (default on) pings a held
connection at request start and replaces it if broken. **`DB_CONN_MAX_AGE=0` is the
operational escape hatch**: it reverts to a fresh connection per request with a `.env` edit
and `docker compose up -d web worker beat` — no image change, no deploy. The budget while
held: one connection per gunicorn thread (4 workers × 4 threads = 16) plus one per Celery
worker process and one for beat, against Postgres's default `max_connections` of 100 —
comfortable, but it scales with `--workers`, `--threads` and the host's CPU count (Celery's
prefork pool defaults to one process per core).

### Not `Settings` fields — easy to miss

These are read by Compose or by Docker, never by Django, so they do not appear in the
settings model and a typo produces no validation error.

| variable | read by | trap |
|---|---|---|
| `DJANGO_SETTINGS_MODULE` | Django | The **image bakes in `settings.dev`**. `compose.prod.yaml` pins `settings.prod` per service via `environment:`, which wins over `env_file:` — so a stale `.env` cannot boot production in debug. Do not try to set this from `.env`; it will be ignored, which is the point. |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | the `db` container | Applied **only on first boot of an empty `pgdata` volume**. Changing them later silently does nothing. **Nothing checks they agree with `DATABASE_URL`** — if they disagree, the app cannot connect and the error is a bare authentication failure. |
| `REDIS_MAXMEMORY` | the `redis` container | Default `1gb`, `volatile-lru` (TTL'd keys evict under pressure; the Celery broker's un-TTL'd queue keys never do). Must hold a full staged snapshot *alongside* the cache; see §7. |
| `DATA_UPLOAD_MAX_MEMORY_SIZE` | Django | Not in the list above only because it *has* a default (64 MB). Django's own default is 2.5 MB, which one ingest batch exceeds several times over. Lower it and scans start failing on the largest packages, with a 4xx the collector will not retry. |
| `IMAGE_REGISTRY`, `IMAGE_TAG` | `compose.prod.yaml` | What gets pulled. Defaults are `ghcr.io/ilifu` and `latest` — override `IMAGE_TAG` with the SHA. |

## 5. The deploy sequence

```bash
export IMAGE_REGISTRY=ghcr.io/<owner>
export IMAGE_TAG=<git-sha>

docker compose -f compose.yaml -f compose.prod.yaml pull
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

That is the whole thing. Specifically, **the playbook must not run migrations.**

`docker/entrypoint.sh` runs in all three application containers and already:

1. waits for Postgres to accept connections (60 attempts, 1s apart);
2. runs `manage.py migrate --noinput` while holding the Postgres **session advisory lock
   `837161`**, so `web`, `worker` and `beat` starting simultaneously cannot race to apply
   the same migration — the losers block, then find nothing to do;
3. runs `collectstatic --noinput` unless `DJANGO_DEBUG=1`;
4. execs the service's actual command.

An extra `manage.py migrate` from the playbook is at best redundant and at worst races with
a container that is still starting. If you want a gate, wait on the containers becoming
healthy instead.

**Before the first production deploy, the migrations were collapsed** to one generated
initial per app. `0001_initial` and `0004_search_vectors` were rewritten *under their
existing names* rather than superseded via `replaces` — safe at the time only because
nothing had yet been deployed, and the production database at catalogue.ilifu.ac.za was
built fresh from the collapsed set, so it is unaffected. The trap remains only for a dev or
staging box that already ran the pre-collapse set: there, `migrate` reports "No migrations
to apply" and exits 0 while `software_library` is never created, and the catalog screen then
500s on every keystroke because `search.py` queries it unconditionally. There is no repair
short of `docker compose down -v` and a fresh `pgdata`. This applied once, to environments
predating the first release; the migrations are append-only again, and CI runs
`makemigrations --check --dry-run` so a model change without one fails the build.

`OIDCIdentity` deliberately did **not** repeat that pattern: it arrived as an ordinary
`accounts/0002_oidcidentity`, so a database that ran the old `accounts/0001_initial` migrates
cleanly — no recreate needed. (It was briefly a rewrite of `0001` on the branch; the failure
mode — `migrate` exits 0, `accounts_oidcidentity` never exists, every login 500s while the
public screens keep working — exits 0 and announces nothing, which is why it was demoted to
an additive migration. The reasoning is recorded in the migration file itself.)

**Rollback** is `IMAGE_TAG=<previous-sha>` and the same two commands — with the standing
caveat that this does not un-apply migrations. A release containing a destructive migration
is not rollback-safe by image tag alone; check `catalog/src/ilifu_catalog/software/
migrations/` before promising otherwise.

## 6. First run

A freshly deployed stack is empty and has no way to ingest anything until three things are
done by hand. (The live instance has already been through this — the section matters again
only for a rebuild from an empty `pgdata`.) **None of these has a management command** — that is a known gap, recorded
under "Open" in the README, not an omission here. `README.md` §"First run" has the full
walkthrough; the shape is:

1. **Sign in** at `/` via OIDC. The first sign-in creates the Django user — any user the
   realm authenticates gets an account, with no group membership required. Admin screens
   additionally require that the person's verified email address appears in
   `ILIFU_ADMIN_EMAILS`, so make sure at least one real address is listed *before* this step
   or nobody can complete step 2.
2. **Register the scan roots** — one `ScanRoot` row per `(path, kind)` the collector will
   upload, via `/admin/scan`. Ingest rejects any snapshot whose
   `(root, kind)` has no row, so this must come first.
3. **Issue a collector token**, scoped to those roots. The plaintext is returned exactly once
   and never stored (only its SHA-256 is):

   ```bash
   docker compose -f compose.yaml -f compose.prod.yaml exec -T web \
     python manage.py shell -c \
     "from ilifu_catalog.software.models import CollectorToken, ScanRoot; \
      token, raw = CollectorToken.issue(name='login1'); \
      token.allowed_roots.set(ScanRoot.objects.filter(path='<path>')); print(raw)"
   ```

   A token is scoped: ingest rejects a snapshot whose `(root, kind)` is not among its
   `allowed_roots`, on all three endpoints.

## 7. Deploying the collector — a separate job, on the cluster

The scanner runs **inside the cluster**, not on the Docker host: on any node that mounts
the module and container trees being scanned — a login node is the usual choice, but
nothing requires one. A container on the web host cannot see cluster storage, which is the
whole reason the system is split in two — and why "rescan all" in the admin screen records
an intention rather than triggering anything: it flags roots QUEUED, and the collector's
next run is what answers the flag.

Prerequisites on the chosen node:

- a Python 3.13 environment with `uv`, and this repo's collector package installed;
- read access to the module and container trees being scanned;
- **lmod, for module roots.** The scanner reads modulefiles through `module show` rather
  than parsing Lua itself, so it needs `LMOD_CMD` and `LMOD_DIR` in its environment (a
  login shell that sourced lmod's init exports both) or `lmod` on `PATH`. Without it,
  both `scan --kind module` and `watch --kind module` refuse to start and say so — `watch`
  checks up front rather than at the first filesystem event, because its loop deliberately
  swallows rescan errors and would otherwise run forever without ever scanning anything;
- **`apptainer` on `PATH`, for container roots** — held to the same standard as lmod:
  `scan --kind container` fails with a sentence if the binary cannot run, and
  `watch --kind container` checks up front, because a node that cannot exec any image
  would otherwise report a successful scan of nothing;
- `$ILIFU_COLLECTOR_TOKEN` set to the plaintext from §6.3, and network reach to the site.

### Installing it

There is no published wheel; install from a checkout of this repository, pinned to the
same SHA the web stack was deployed from:

```bash
git clone https://github.com/ilifu/ilifu-catalog /opt/ilifu-catalog
cd /opt/ilifu-catalog && git checkout <git-sha>
uv sync --frozen --package ilifu-catalog-collector
```

**On a release that changes the ingest contract, deploy the web stack first.** The
contract is `extra='forbid'`: a collector checked out ahead of the server sends fields the
server doesn't recognise yet, and every upload 422s until the web stack catches up. Deploy
and migrate the web stack, restart `worker` and `beat`, *then* check out the new SHA here
— pinning both sides to the same SHA (above) only works if the web side got there first.
The failure is loud and recoverable (the systemd unit fails, nothing is applied), never
silent data loss, but there is no reason to hit it.

`--package ilifu-catalog-collector` installs the collector and its dependencies only — no
Django, no Postgres driver — from the workspace lockfile. Keep the flag on `uv run` too: a
bare `uv run` re-syncs the environment against the workspace root instead, quietly
installing the rest of the workspace at what would otherwise be service start time.

```bash
uv run --package ilifu-catalog-collector ilifu-collector scan \
    --root /software/modules/common --kind module \
    --api-base-url https://catalogue.ilifu.ac.za
uv run --package ilifu-catalog-collector ilifu-collector watch \
    --root /software/modules/common --kind module \
    --api-base-url https://catalogue.ilifu.ac.za
```

### Running it under systemd

Two modes, which compose:

- **`scan` under a timer** — a periodic full scan. This is the recommended baseline: it is
  stateless, a failure is a visibly failed unit, and it is what eventually answers the
  admin screen's "rescan all" flag.

  On a container root, one image can fail the unit. A snapshot replaces the root
  wholesale, so an image the scan cannot list would be uploaded as a deletion of its
  binaries, libraries and man pages; the collector falls back to the last scan of that
  image that succeeded — and keeps that fallback cached, so a repeat failure falls back
  again — and refuses to upload only when there is no such scan at all. The unit then
  fails having changed nothing, and the message names the image: delete it if it is gone,
  rebuild it if it is broken. An image that has genuinely gone from disk, including one a
  deploy removes or replaces between the walk and the hash, is left out instead and
  retires normally — that does not fail the unit. A root that stops updating for days is
  the symptom of ignoring this.
- **`watch` as a long-running service** — a debounced rescan on filesystem change, for
  freshness between timer runs. Its loop deliberately swallows rescan errors (a transient
  upload failure must not kill the watcher), so treat it as an *addition* to the timer,
  not a replacement — the nightly scan is the backstop that guarantees convergence.

The live deployment runs **the timers only** — no `watch` service is installed on any
collector node, so the catalogue's freshness cadence is the timer interval and nothing
faster. The watcher units below remain the documented option for the day that matters.

Run **one service (and timer) per `(root, kind)`**; the Ansible role should template these
from its list of roots. Both modes read the same environment file, which is where the two
things a systemd unit does not inherit from a login shell must live: the token, and lmod's
location.

```ini
# /etc/ilifu-collector/env — mode 0600, owned by the service user.
# The token is the plaintext from §6.3; it is a bearer credential, hence 0600.
ILIFU_COLLECTOR_TOKEN=<token>
# systemd units do not source lmod's profile init; point these at the same
# paths a login shell exports (echo $LMOD_CMD / $LMOD_DIR to find them).
LMOD_CMD=/usr/share/lmod/lmod/libexec/lmod
LMOD_DIR=/usr/share/lmod/lmod/libexec
# Container roots only. The digest-skip cache defaults to the service
# user's XDG cache dir; a system account with no usable $HOME needs it
# pointed somewhere writable, or every rescan re-execs every image.
# The first container scan after a collector upgrade may ignore the
# cache (its format marker changed) and re-enter every image — expect
# one long run per container root after a deploy, then normal speed.
#ILIFU_COLLECTOR_CACHE_DIR=/var/cache/ilifu-collector
# Seconds before one hung `apptainer exec` is abandoned (default 60).
#ILIFU_COLLECTOR_EXEC_TIMEOUT=60
```

```ini
# /etc/systemd/system/ilifu-collector-scan-modules.service
[Unit]
Description=Scan /software/modules/common and upload to the software catalogue
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
# Any account with read access to the tree; it needs nothing else.
User=catalog-collector
WorkingDirectory=/opt/ilifu-catalog
EnvironmentFile=/etc/ilifu-collector/env
ExecStart=/usr/local/bin/uv run --package ilifu-catalog-collector ilifu-collector scan \
    --root /software/modules/common --kind module \
    --api-base-url https://catalogue.ilifu.ac.za
```

```ini
# /etc/systemd/system/ilifu-collector-scan-modules.timer
[Unit]
Description=Nightly catalogue scan of /software/modules/common

[Timer]
# Before 02:00: Celery beat regenerates the anonymous public list at 02:00,
# so a scan that lands first is reflected in that night's regeneration.
OnCalendar=*-*-* 01:00
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
```

The optional watcher is the same unit minus the timer, with supervision:

```ini
# /etc/systemd/system/ilifu-collector-watch-modules.service
[Unit]
Description=Watch /software/modules/common and rescan the catalogue on change
Wants=network-online.target
After=network-online.target

[Service]
User=catalog-collector
WorkingDirectory=/opt/ilifu-catalog
EnvironmentFile=/etc/ilifu-collector/env
ExecStart=/usr/local/bin/uv run --package ilifu-catalog-collector ilifu-collector watch \
    --root /software/modules/common --kind module \
    --api-base-url https://catalogue.ilifu.ac.za
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

**`--api-base-url` must be `https://`** (or `http://localhost` for the development stack).
The collector refuses anything else before it scans, because the request carries the bearer
token and an entire cluster's catalogue. It also refuses a redirect rather than following
one: `follow_redirects` is off so the `Authorization` header cannot be replayed to a
redirect target, and a server answering 3xx used to read as success — which meant an
`http://` URL against a site that redirects to `https://` uploaded nothing at all and only
surfaced later as a package-count mismatch at `/complete`. Point it at the final URL.

**Registering a scan root does not cause a scan.** The two are separate halves and there is
no channel from the server to the collector: `--root` on the command line decides what is
read, and the `ScanRoot` row plus the token's `allowed_roots` decide what the server will
accept. The two paths must name the same directory: both sides normalise the same way (the
collector sends `str(Path(--root))` and the admin screen stores the same folding), so a
trailing slash cannot cause a mismatch — but a *symlinked* root is still a live trap (lmod
reports the resolved target, every module is filtered out, and the collector uploads an
empty snapshot that `ingest._refuse_a_total_wipe` then declines to apply). A root must also
be **enabled**: disabling one on the admin screen makes all three ingest endpoints answer
403 and drops any accepted-but-not-yet-applied snapshot, which is the supported way to
pause a root without deleting the software it already carries.

**Sizing note.** An upload is a full snapshot per root, chunked, staged in Redis with a TTL
until the apply runs. Man page sources dominate it — a real module root carries tens of MB
of roff before compression. `REDIS_MAXMEMORY` must therefore hold a whole staged snapshot
*plus* the cache, and `INGEST_REDIS_URL` deliberately uses its own logical database so a
cache flush cannot discard an upload in flight. Under the `volatile-lru` policy the
pressure-relief order is: TTL'd keys (staged snapshot batches, cache entries) evict first;
if un-TTL'd keys alone ever exceed the ceiling, Redis *refuses writes* with
`OOM command not allowed` rather than evicting queued work. Either symptom — failing
ingests or OOM errors in the logs — means the same thing: raise `REDIS_MAXMEMORY` before
suspecting the collector.

## 8. Health and observability

- `GET /healthz` — unauthenticated liveness endpoint; use it for the load-balancer check.
- `db` and `redis` carry Compose healthchecks (`pg_isready`, `redis-cli ping`); the
  application services depend on both being healthy.
- Logs go to stdout/stderr for every service, so the container runtime collects them. Django
  logs structured JSON; gunicorn's access and error logs are on the same streams.
- After an ingest, `ChangeEvent` rows record what was added, updated and removed. A run that
  applies nothing is visible there before it is visible anywhere else.
