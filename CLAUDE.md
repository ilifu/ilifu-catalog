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
uv run ilifu-collector scan --root <path> --kind module --api-base-url <url> --token <tok>

docker compose up -d                    # full stack on :80
docker compose exec -T web python manage.py migrate
docker compose exec -T web python manage.py recategorise
```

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
`modules.py` and `containers.py`. Reaching that with assertion-free tests defeats the
purpose; the gate exists to make those modules trustworthy.

**`djlint --check` is not sufficient for templates.** It checks formatting only. The
pre-commit hook additionally runs `--lint --configuration=.djlintrc`, which catches things
`--check` passes — a template that passed `--check` and failed the hook turned CI red once.
Run `pre-commit`, not `djlint`, before claiming a template is clean.

## Current state

All six milestones are complete: the uv workspace and Compose stack, the domain model with
chunked snapshot ingest and the cluster collector, and all four screens (public list,
catalog, request form, admin). See the README's status table.

The known gaps, ranked, are listed under "Open" in the README. The first is that **three
themes ship and no UI control sets one** — the read path works, but the handoff never
designed the control, so it was wired rather than invented.

## The product

A web catalogue of software on the ilifu HPC cluster. Software reaches users two ways —
**Lua modules** (lmod) and **Singularity containers** — and the app makes both searchable:
packages, installed versions, the binaries each version puts on PATH, and man pages.

Four screens: `catalog` (authed), `request` (authed), `public` (anonymous), `admin`.
Routes: `/software` (public list if anonymous, catalog if authed) · `/software/request` ·
`/admin/software/scan`.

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

## Intended stack (from the handoff, not yet built)

- **Django** for models/storage, **django-ninja** for the HTTP API.
- **Keycloak** (OIDC) for auth. Admin gated on the group/role claim `ilifu-software-admin`.
- A **background watcher** (watchdog/inotify + django-q or Celery) re-scanning module and
  container roots on change, enqueuing jobs so a large rescan never blocks the API.
- Frontend framework is the implementer's choice — the prototype is plain HTML/JS.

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
  mapping table plus an `Uncategorised` bucket for triage, never from guesswork.
- **Selection cascades**: choosing a package resets version to newest, man page to the first
  available, and tab to `man pages`. Choosing a version resets the selected man page (man
  inventory is per version).
- `query/srcFilter/manOnly/openDomain/pkg/version/tab/man` should be **URL state** in
  production, so a search or man page can be pasted into a support ticket.
- No animations beyond instant state changes and two transient button labels
  (`copied ✓` 1400ms, `queued ✓` 1600ms). No shadows anywhere. Borders are 1px only.

## Design tokens

CSS custom properties on `:root`; themes override them wholesale. Full table in the handoff
README. Three themes ship — the default is keyed `dark` in `THEMES` (the README calls it
"terminal"), plus `idia` (light) and `amber`.

Keep `--code` (terminal/code surface), `--field` (input surface) and `--on-accent` (text on
accent fills) **distinct** — collapsing them breaks contrast in the light theme.

The `idia` theme derives from `https://gateway.idia.ac.za/static/idia.css`. Its accent is
deliberately darkened to `#0079ad` so text and icons on white pass WCAG AA; brand
`#009ada` is only safe for large fills.

**Type**: `JetBrains Mono` (400/500/700) for all UI, labels, commands and man page headings
— the terminal feel comes from the type, not from a CLI. `IBM Plex Sans` (400/500) for prose
only (man DESCRIPTION/OPTIONS, helper text, notices).

**Assets**: none. No images, no icon set, no SVG — every glyph is a text character
(`▻ ▾ ▸ ✓ ✕ $ !`). Fonts load from Google Fonts in the prototype; self-host in production.
If embedding in the IDIA gateway, use its own `/static/img/idia_logo.svg`.

## Scan pipeline to implement

- **Modules**: `module show`/lmod spider → parse `prepend_path("PATH"|"MANPATH", …)` → walk
  those dirs for executables and `man*/**` pages.
- **Containers**: `singularity exec <sif> sh -c 'echo $PATH'` → list those dirs inside the
  image → same man walk. Store the image **digest** and skip unchanged images.
- **Man rendering**: roff → HTML at index time (`mandoc -T html` or groff), sanitise, store;
  also index the man text for search.
- **Watcher**: inotify/watchdog on every root, debounce, enqueue scan jobs. Write
  `ChangeEvent` rows (added/updated/removed) — they feed the admin log and a "changed this
  week" feed.
