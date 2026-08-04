# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
uv sync --all-packages                  # --all-packages is required: the workspace root is
                                        # a virtual project, so a bare `uv sync` installs nothing
uv run pytest                           # full suite
uv run pytest -k <pattern>              # one test or subset
uv run coverage run -m pytest && uv run coverage report
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pre-commit run --all-files       # what CI's lint job runs — the authority

# Collector (runs on a cluster node with the software trees mounted — usually
# a login node, never in the container — and needs lmod for module roots and
# apptainer for container roots)
uv run ilifu-collector scan  --root <path> --kind module --api-base-url <url> --token <tok>
uv run ilifu-collector watch --root <path> --kind module --api-base-url <url> --token <tok>
                                        # `watch` = debounced rescan on filesystem change;
                                        # both read $ILIFU_COLLECTOR_TOKEN if --token is omitted

docker compose up -d                    # full stack on :80
docker compose exec -T web python manage.py migrate
docker compose exec -T web python manage.py recategorise
docker compose exec -T web python manage.py revoke_software_admins
                                        # step 3 of revoking an admin, after editing
                                        # ILIFU_ADMIN_EMAILS and redeploying. Empties the
                                        # admin group, deletes every session AND clears the
                                        # cache — `cached_db` reads the cache first, so
                                        # deleting session rows alone signs nobody out

# Issue a collector token — there is no management command; the plaintext is
# returned once by `issue()` and never persisted (only its SHA-256 is stored)
docker compose exec -T web python manage.py shell -c \
  "from ilifu_catalog.software.models import CollectorToken, ScanRoot; \
   token, raw = CollectorToken.issue(name='login1'); \
   token.allowed_roots.set(ScanRoot.objects.filter(path='<path>')); print(raw)"
```

A token is scoped: ingest rejects any snapshot whose `(root, kind)` is not in its
`allowed_roots`, on all three endpoints, so the `ScanRoot` rows have to exist first (admin
screen, or the shell). See the README's "First run" for the whole loop.

**Restart `worker` and `beat` after editing anything they run.** All three app containers
bind-mount the working tree, so none of them needs a rebuild — but Celery has no
autoreloader (removed in 4.x; the replacement, `watchmedo`, needs `watchdog`, which
`docker/django.Dockerfile` deliberately keeps out of the runtime image). The dev server
picks your edit up on its own; the two Celery containers do not.

```bash
docker compose restart worker beat      # after tasks.py, ingest.py, models, settings...
```

Skipping it fails silently rather than loudly: the screens show your change while the
background work goes on running the code the container started with. If an ingest applies
nothing for no visible reason, check which code the container is running before debugging
the code you are reading.

**Running DB-backed tests is not straightforward on a machine that already runs Postgres.**
`settings/test.py` deliberately hardcodes `localhost:5432` (so an exported `DATABASE_URL`
cannot change what mypy and the suite see), and most of the suite needs a real Postgres —
SQLite cannot run the FTS or trigram code at all. If the host's own Postgres owns that port
with different credentials, run the suite in containers sharing one network namespace:

```bash
docker run -d --rm --name tpg -e POSTGRES_USER=ilifu -e POSTGRES_PASSWORD=ilifu \
  -e POSTGRES_DB=ilifu_catalog postgres:17-alpine
docker run -d --rm --name tredis --network container:tpg redis:7-alpine
docker run --rm --network container:tpg -v "$PWD:/repo" -w /repo \
  -e UV_PROJECT_ENVIRONMENT=/opt/venv -e UV_CACHE_DIR=/tmp/uvcache \
  ghcr.io/astral-sh/uv:python3.13-bookworm bash -c \
  'apt-get update -qq && apt-get install -y -qq mandoc && uv sync --all-packages --frozen \
   && uv run coverage run -m pytest -q -p no:cacheprovider && uv run coverage report'
```

`mandoc` matters: the man renderer's one real-subprocess test skips without it, so a run
that lacks it silently tests the renderer only against a fake.

**Two coverage gates, both enforced in CI.** 95% project-wide, plus a second pass requiring
**100%** on `ingest.py`, `manpages.py`, `search.py`, `categories.py`, `claims.py`,
`backends.py`, `permissions.py`, `modules.py`, `containers.py`, `middleware.py`, `lmod.py`,
`libraries.py`, `walking.py`, `client.py`, `cli.py` (the last two are the collector's
transport — the code that carries the bearer token), `snapshot_cache.py` (what decides
whether a container rescan happens at all) and `tasks.py` (matched by basename, so
both of them: the ingest apply and the support notification). Reaching that with assertion-free tests
defeats the purpose; the gate exists to make those modules trustworthy — they are the ones
whose bugs are silent, losing most of a scan without erroring, or quietly granting or
refusing access. The authoritative list is `domain_module_names` in
`.github/workflows/ci.yml`; keep this paragraph in sync with it.

Watch for coverage that depends on the *user* running the suite. The recipe below runs as
root in a container, where a `chmod(0o000)` fixture proves nothing and its test skips — so
an error path covered that way measures 100% in CI and less locally, with the gap sitting on
exactly the branches that decide whether one unreadable directory costs a library or a whole
root's scan. `libraries.py` forces those errors by stubbing the call instead.

**`djlint --check` is not sufficient for templates.** It checks formatting only. The
pre-commit hook additionally runs `--lint --configuration=.djlintrc`, which catches things
`--check` passes — a template that passed `--check` and failed the hook turned CI red once.
Run `pre-commit`, not `djlint`, before claiming a template is clean.

## Current state

Everything is built: the uv workspace and Compose stack, the domain model with chunked
snapshot ingest and the cluster collector, and all four screens (public list, catalog,
request form, admin).

This is a **working implementation, not a finished product.** The known gaps, ranked, are
listed under "Open" in the README — read that list before concluding something is missing by
accident. (`/api/docs` and `/api/openapi.json`, which used to top that list as anonymous
schema disclosure, are now disabled outright in every environment — the collector reads
`contracts/`, not a schema browser, so nothing needed them.)

The end-to-end loop (sign in, register a scan root, issue a collector token, ingest a
snapshot) is written out under "First run" in the README. It is not discoverable from the
code, because none of the steps have a management command.

## The product

A web catalogue of software on the ilifu HPC cluster. Software reaches users two ways —
**Lua modules** (lmod) and **Singularity/Apptainer containers** — and the app makes both
searchable: packages, installed versions, the binaries each version puts on PATH, and man
pages.

Four screens: `catalog` (authed), `request` (authed), `public` (anonymous), `admin`.
Routes: `/` (public list if anonymous, catalog if authed) · `/request` · `/admin/scan`.
The screens sit at the **root** — there is no `/software` prefix, because the application
is the whole of what its hostname serves. Plus `/api/ingest/*` (collector, bearer token),
`/oidc/*` (login), `/healthz`, and `/dev-oidc/*` when — and only when — `DEBUG` is on.

## The handoff bundle

`design_handoff_ilifu_software_catalog/README.md` is the specification — ~23KB covering
every screen's layout, exact spacing/type values, interactions, state, a suggested
django-ninja API surface, and the scan pipeline. **Read it before implementing any screen.**
This file does not duplicate it.

| file | role |
|---|---|
| `ilifu Software Catalog.dc.html` | **hi-fi design — build from this.** Final colours, type, spacing, states. |
| `ilifu Software Catalog Wireframes.dc.html` | lo-fi exploration (options 1a–1d, 2a–2c). Rationale and rejected alternatives only — **do not build from it.** |
| `support.js` | generated `dc-runtime` shim that renders the `.dc.html` files. Not project code; never edit or copy it. |
| `README.md` | the handoff spec. |

The hi-fi design implements wireframe option **2a** plus the request form from **2c**.

### Reading the design files

Both are self-contained HTML — open directly in a browser. Structure:

- Markup lives between `<x-dc>` tags; screens are marked `data-screen-label="catalog|request|public|admin"`.
- Behaviour is in the `class Component extends DCLogic` block in `<script type="text/x-dc">`,
  with `renderVals()` producing per-screen output.
- Sample data is `PKGS`; the theme table is `THEMES`.
- The top strip labelled `WIREFRAME · PROTOTYPE` (screen tabs + theme buttons) exists only
  to demo four screens in one file. **Do not build it** — screens are routes and the theme
  is a user preference.

These are prototypes in plain HTML/JS showing intended look and behaviour. They are **not
production code to copy**; recreate the designs using the target codebase's patterns.

## The stack, as built

The handoff suggested a stack; four of its choices were resolved differently, and knowing
which is the difference between reading the code and arguing with it.

- **Django 5 + Postgres** (FTS `search_vector` columns + `pg_trgm` for fuzzy fallback —
  SQLite cannot run either, which is why the suite needs a real Postgres).
- **django-ninja serves the ingest contract only.** `/api/ingest/*`, three endpoints, bearer
  auth. The handoff sketched a read API for the screens; the screens are server-rendered
  Django templates instead, so no such API exists. Don't add one to satisfy the sketch.
- **htmx + Alpine, both vendored** into `static/js/` (`VENDORED.md` records versions and
  licences). No build step, no CDN — the cluster environment can be offline. Fonts are
  self-hosted `.woff2` too; nothing loads from Google Fonts.
- **Celery + Redis**, not django-q. `beat` runs one job: the nightly public-list cache
  regeneration at 02:00. The workers run two more: ingest applies, and the
  software-request support notification (`requests_app/tasks.py`) — the one whose failure
  is user-visible, surfacing as the admin queue's un-notified `!` marker.
- **mozilla-django-oidc against Keycloak.** Any user the realm authenticates can sign in and
  gets an account on first login. **Admin is an email allow-list in this app, not a Keycloak
  group** — `ILIFU_ADMIN_EMAILS`, compared against the `email` claim at each login, with the
  *result* written into the `ilifu-software-admin` `auth.Group` that `accounts.permissions`
  gates on. The realm sends no `groups` or `realm_access` claim at all, which is why the
  earlier group-matching code could never have granted anyone anything. Locally,
  `ilifu_catalog.devauth` is a fake in-process issuer mounted only when `DEBUG`, with three
  fixture users (plain, admin, and an unverified one carrying the admin's address).
  `settings.prod` hardcodes `DEBUG = False` and drops every OIDC default, so production cannot
  boot pointed at the fake issuer.
- **The app stores no email address, anywhere.** Not on the user (stock `auth.User` keeps its
  `email` column; nothing writes it), not a hash, not a log line —
  `MappedIdentity` has no `email` field, so the backend cannot persist one by accident, and
  `describe_user_by_claims` is overridden because mozilla's default logs the address. Three
  consequences that look like bugs until you know: the admin badge names the env var instead
  of listing admins, support's request notification says "look the username up in Keycloak",
  and revoking an admin needs `manage.py revoke_software_admins` (membership is re-derived at
  *login*, and `cached_db` sessions read the cache before the table, so the command clears
  both). Two rules in `accounts/claims.py`: `email_verified` must be boolean `True`, and
  matching is exact after case/whitespace normalisation — no domain wildcards.
- **Identity is the OIDC `sub`, in `accounts.OIDCIdentity`; `User.username` is Keycloak's
  `preferred_username`.** They used to be the same field, so usernames were UUIDs and the
  header, the admin request queue and the support email all showed one. Match on
  `oidc_identity__subject`, never on username or email — both are reassignable. A collision
  with an existing username resolves by appending a hash of the subject, deterministically, and
  never by renaming the incumbent (which is how a break-glass `createsuperuser` account stays
  unreachable from OIDC). `OIDC_RP_SCOPES` must keep `profile`, or none of those claims arrive.
- **The watcher runs on the cluster, not the server.** The handoff imagined a server-side
  watchdog; a container cannot see cluster storage, so it is `ilifu-collector watch` on a
  cluster node instead, debouncing and pushing. This is why "rescan all" in the admin screen
  records an intention rather than triggering anything (the README "Open"
  list's rescan-all item).
- **Settings are a pydantic-settings model** (`settings/base.py::Settings`), not scattered
  `os.environ` reads. Adding a config variable means adding a typed field there.

## Design decisions that are easy to get wrong

- **The left pane has two modes**, and this is the central idea of the catalog screen.
  Empty query ⇒ domain accordion (browse). Non-empty query ⇒ result list. Nothing else on
  screen changes, so the detail pane never loses its content.
- **Binaries are first-class search results**, not just package attributes. A binary hit is
  its own result row whose meta says which package/version provides it; selecting it opens
  that package.
- **Anonymous users get names only.** The public list deliberately leaks no version
  inventory and no documentation — no versions, no man pages, nothing clickable. It is a
  cacheable static page regenerated nightly.
- **Licence gating is a product rule, not a nicety.** Only free/open-source software can be
  requested; the request form's submit button stays disabled until the open-source
  confirmation checkbox is ticked.
- **Desktop only, by decision.** Wrapper is `min-width: 1180px`. No mobile layout has been
  designed — don't invent one.
- **Categories cannot be inferred.** Domains come from an editable keyword/regex → domain
  mapping table plus an `Uncategorised` bucket for triage, never from guesswork. Both the
  rules *and the domains themselves* are editable from the admin screen's Category mapping
  panel, and a package can be re-homed from the catalog detail pane's `categorise as`
  control — which writes a per-package `CategoryRule` as well as `Package.domain`, because
  `recategorise` recomputes every domain from the rule table and would otherwise silently
  undo a bare domain write.
- **A domain's slug is derived once, from its name, and never changes** — renaming edits the
  display name only. `?domain=<slug>` is URL state that `HX-Push-Url` publishes, and
  `views_catalog._resolve_domain_slug` *silently drops* an unknown slug, so an editable slug
  would quietly degrade every shared catalog link into "nothing selected" with nothing
  saying why. It is also what makes renaming `Uncategorised` safe: three modules find that
  row by literal slug, so only its deletion is refused.
- **An ingest that reports zero packages for a populated root is refused, not applied**
  (`ingest._refuse_a_total_wipe`). Full-snapshot semantics make absence mean removal, but
  "the admin removed everything" and "the collector found nothing" arrive as the same empty
  list — and every other check passes for both. To retire a root, **delete** it on the admin
  screen, which cascades away its versions. Disabling is the softer option and only stops
  further ingest: `api._require_authorized` filters on `enabled=True`, so a disabled root
  answers 403 on all three endpoints — including mid-upload — while keeping what it already
  has. (Until recently `enabled` was read by nothing but the rescan flagger, so disabling a
  root stopped nothing at all.)
- **Selection cascades**: choosing a package resets version to newest, man page to the first
  available, and tab to `man pages`. Choosing a version resets the selected man page (man
  inventory is per version). Two documented exceptions, both a result row keeping its own
  promise: a binary hit carries the version it named, and a library hit carries `tab=libs`
  as well — landing a `numpy` click on `man pages (0)` would hide what was clicked.
- **Libraries are first-class search results too**, on the same rule as binaries: nothing in
  the catalogue is *named* `ggplot2` or `numpy`, so a result list that could not say
  "in R/4.4.1" would answer "no such software" to a question whose answer is a `module load`.
  The `has man` chip excludes them — a library has no man page of its own — and the facet
  count excludes them with it.
- **There are five tabs, where the handoff specifies four.** `libraries` was added because a
  library hit needs somewhere addressable to land (`tab` is URL state; a scroll position is
  not) and because 179 R libraries appended to the environment tab would push that tab's own
  two blocks below a scroll. A deviation, flagged in `views_catalog.TABS` for sign-off.
- **URL state is built, via response headers.** `q`, `src`, `has_man`, `domain`, `pkg`,
  `version`, `tab` and `man` live in the query string; every htmx fragment response carries
  an `HX-Push-Url` built from the *resolved* state, so a pasted URL and a live keystroke
  cannot disagree. The selection cascade is encoded in which parameters each link omits, not
  in imperative resets — there is no reset code to forget.
- No animations beyond instant state changes and two transient button labels
  (`copied ✓` 1400ms, `queued ✓` 1600ms). No shadows anywhere. Borders are 1px only.

## Design tokens

CSS custom properties on `:root`; themes override them wholesale. Full table in the handoff
README. Thirteen themes ship (the handoff specified three — a deviation, like the fifth
tab): the handoff's `dark` (the README calls it "terminal"), `idia` — now the **default**,
which also means `:root` carries *light* values, so a token omitted from a dark theme's
block paints light into it (a test guards block completeness) — and `amber`, plus ten
editor palettes in `tokens.css`, all from MIT-licensed themes except classic Monokai
(the free 2006 scheme — deliberately not the proprietary "Monokai Pro" product).
`theming.VALID_THEMES` is the canonical set; tests pin `accounts.Theme`, `THEME_LABELS`
and `THEME_ORDER` to it. A stored preference of `''` means "never chose" and tracks
`DEFAULT_THEME`.

Keep `--code` (terminal/code surface), `--field` (input surface) and `--on-accent` (text on
accent fills) **distinct** — collapsing them breaks contrast in the light theme. `--dim`
and `--fg2` must clear WCAG AA (4.5:1) on `--bg`, `--panel` *and* `--panel2` in every
theme — editor palettes' comment colours are tuned for large code text and mostly fail as
10px meta text, so several are tints/shades of the published value; a parametrised test
enforces this, so do not "correct" them back to the palette's originals.

The `idia` theme derives from `https://gateway.idia.ac.za/static/idia.css`. Its accent is
deliberately darkened to `#0079ad` so text and icons on white pass WCAG AA; brand
`#009ada` is only safe for large fills.

**Type**: `JetBrains Mono` (400/500/700) for all UI, labels, commands and man page headings
— the terminal feel comes from the type, not from a CLI. `IBM Plex Sans` (400/500) for prose
only (man DESCRIPTION/OPTIONS, helper text, notices).

**Assets**: none. No images, no icon set, no SVG — every glyph is a text character
(`▻ ▾ ▸ ✓ ✕ $ !`). The prototype loads fonts from Google Fonts; the app self-hosts them as
`.woff2` under `static/fonts/` (licences alongside) and reaches no external origin at all.
If embedding in the IDIA gateway, use its own `/static/img/idia_logo.svg`.

## Scan pipeline, as built

Split across the two sides, and the split is the point: the collector reads the filesystem
and knows nothing about the database; the server owns every interpretation step.

| stage | where | notes |
|---|---|---|
| Enumerate | `collector/lmod.py` | `spider -o spider-json <root>` for the module list, `module show <name>/<ver>` for each one's resolved directives. **lmod is a hard requirement** — see below. |
| Modules | `collector/modules.py` | read every `prepend_path`/`setenv` out of lmod's output, walk the PATH dirs for executables and the MANPATH dirs for `man*/**`. The install prefix is derived from the PATH entry ending in `bin`. |
| Libraries | `collector/libraries.py` (+ `containers.py` for images) | Module roots: walk the derived prefix for `lib{,64}/R/{site-,}library/*/DESCRIPTION` and `lib{,64}/python*/site-packages/*` metadata. Container images: the same layouts through `ContainerRuntime` — two bounded in-image `find`s per PATH-derived prefix (the command builders live in `libraries.py` beside the layout constants) plus one `cat` per metadata file, same parser, same `(ecosystem, name)` dedup. The system-prefix exclusion is **module-only** — inside an image `/usr/local` is the payload — and prefixes come from the image's own `PATH` in PATH order, so a conda install outranks the distro's. `dist-packages` (Debian) is read container-side only. Filesystem/`cat` only — nothing runs `Rscript` or `pip`, on either side. |
| Containers | `collector/containers.py`, `runtime.py` | Recursive `*.sif` walk of the root (package = parent dir, version = stem; directory symlinks not followed; first image in sorted walk order wins a `(package, version)` collision). Legacy-format files (squashfs/ext magic — pre-SIF Singularity, whatever their extension) are skipped at discovery with a warning: apptainer would convert them to a /tmp sandbox per exec. **Neither magic is at a fixed file offset**: Singularity 2.4+ prepends a 31-byte `#!/usr/bin/env run-singularity` launch header, so each magic is checked both at 0 and past that header — on the real ilifu root all 179 images carry the header and *none* has `hsqs` at 0, so the offset-0-only sniff this replaced recognised no legacy image at all. SIF is the exception and really is at 32 (its launch field is fixed-size), and a file carrying it is never sniffed as legacy. Then `apptainer exec <sif> sh -c 'echo $PATH'` (not `singularity`), list those dirs inside the image (flat — PATH semantics), recursive man walk, the library scan (see the Libraries row), and — last, only once every listing has succeeded — the image's definition file via `apptainer inspect --deffile` (a second runtime primitive, not an exec inside the image). Its three wire values are the point: text, `''` (inspected, the image records none — a fact the provenance tab states), and `None` (not collected — a failed inspect is **item-grade**: the payload is kept, excluded from the cache so the next scan retries, and the server keeps its stored value rather than erasing it). An image still on disk appears in a snapshot **only** as a payload the collector trusts: a fresh successful scan, or the last successful one reused verbatim — its own `image_digest` included, which is what makes the *next* scan re-probe instead of digest-skipping. A failed **listing** (either env probe, any `find`) falls back to that cached payload and ends the probe there, rather than spending the remaining execs — hundreds of them on a conda image, at up to `--exec-timeout` each — on a payload already certain to be discarded; a failed **read** of one man page or metadata file — or of the definition file — costs only that item, because the listing already named the rest. With no cached payload to fall back on — and likewise on a hash-read `OSError` with none — the scan raises `UntrustworthyImageScanError` and uploads **nothing**, leaving the catalogue exactly as it was. Absence *and* emptiness both mean removal, so there is no truthful snapshot to build; this reverses the earlier "one image never kills the root's scan" property on purpose, because a stopped scan is recoverable and a silently emptied catalogue is not. What is kept **out of the scan cache** is a payload this scan *built* around a known gap (a failed `cat`, a relative `PATH` entry refused): real digest, incomplete listings, and a `.sif`'s bytes never change, so caching it would make the gap permanent. A *reused* payload is cached — it carries its own digest, so it is the last good scan of exactly those bytes, and caching it is what leaves the next scan a fallback to use in turn instead of escalating to a refusal. Two images are allowed to disappear: a legacy one (skipped at discovery) and one that answers `FileNotFoundError` at the hash, which is a deploy replacing it mid-walk and the one absence that is simply true. A missing `apptainer` binary aborts the scan loudly (`ApptainerNotAvailableError`) instead of skipping every image. |
| Upload | `collector/client.py` → `software/api.py` | full snapshot per root, chunked; open → N package batches → complete. Every body is gzipped and each distinct man page's roff is sent once per batch (`SnapshotBatch.blobs`); the server inflates in `software/middleware.py` and re-expands in `snapshots.resolve_manpage_blobs`. Measured: 17.8 MB of JSON → a 1.4 MB largest request. |
| Stage | `software/snapshots.py` | batches held in `INGEST_REDIS_URL` (its own logical DB) with a TTL until the apply runs. |
| Diff & apply | `software/ingest.py` via `software/tasks.py` | off the request cycle; writes `ChangeEvent` rows (added/updated/removed). |
| Man rendering | `software/manpages.py` | roff → `mandoc -T html` → sanitise with `nh3`. **Server-side, at index time**, so a sanitiser fix re-renders without a rescan. |
| Categorise | `software/categories.py` | keyword/regex rule table → domain, `Uncategorised` otherwise. Never inferred. |
| Watch | `collector/cli.py::watch` | debounced watchdog **on the cluster node**, re-running the same scan. |

Three robustness properties, each once a recorded gap: every `apptainer exec` is bounded by
`--exec-timeout` / `ILIFU_COLLECTOR_EXEC_TIMEOUT` (60s default — a hung image ends its own
scan, falling back to its cached payload, rather than hanging the watcher forever); the
container **digest-skip engages** via
`collector/snapshot_cache.py`, which persists the last *accepted* upload's cleanly-scanned
payloads per `(root, kind)` in a local JSON file (`--cache-dir` / `ILIFU_COLLECTOR_CACHE_DIR`, XDG default — a lost or
corrupt cache is one full rescan, never a failed one; the file carries a `CACHE_FORMAT`
marker, so a collector upgrade that records new payload content ignores the old cache and
rescans once, at INFO); and applies for one root serialise on
a `select_for_update` of the `ScanRoot` row, so a redelivered `/complete`'s duplicate apply
blocks and then no-ops.

**A module scan needs lmod, and will not start without it.** The collector used to parse
`*.lua` as text and could not: lmod's language is a real language, and 173 of the 187
modulefiles on the real cluster write `prepend_path('PATH', bin_dir)` with single quotes,
which the old regex missed — so the scan recorded **no binaries and no man pages for 92% of
the tree**, silently. `module show` is lmod's own evaluator and emits everything resolved
(locals substituted, `pathJoin` expanded, paths absolute, quoting uniform), which is why
`modules.py` is now two regexes over string literals. The cost is that lmod evaluates
cluster-provided lua in its own sandbox — the same thing every user does with `module load`.
`$LMOD_CMD`/`$LMOD_DIR` or `lmod` on `PATH`; roughly 0.04s per modulefile.

Two lmod details are easy to get wrong and are pinned by tests: `module show` writes the
modulefile to **stderr** (stdout carries shell `export` statements), and it resolves
`name/version` through `MODULEPATH` and will not take a file path — so `MODULEPATH` is
narrowed to the one root being scanned, which also stops one root's snapshot containing
another's modules.

Collector tests use `FakeLmodRuntime` and need no lmod; a few run the real thing and skip
without it, the way the man renderer already treats `mandoc`.
