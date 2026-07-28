# Handoff: ilifu Software Catalog

## Overview
A web catalogue of software available on the ilifu HPC cluster. Software reaches users two ways — **Lua modules** and **Singularity containers** — and this app makes both searchable: which packages exist, which versions are installed, which binaries each version puts on PATH, and their man pages. Logged-in users (Keycloak) get search, versions, man pages and a software-request form; anonymous visitors get a names-only public list. Admins configure the filesystem roots that are scanned.

Four screens: **catalog**, **request**, **public**, **admin**.

## About the Design Files
The files in this bundle are **design references created in HTML** — prototypes that show intended look and behaviour. They are **not production code to copy**. The task is to recreate these designs in the target codebase's environment using its established patterns and libraries.

Stated stack for the real implementation (from the design conversation):
- **Django** for models/storage, **django-ninja** for the HTTP API.
- **Keycloak** (OIDC) for auth; admin gated on a Keycloak group/role claim (`ilifu-software-admin`).
- A **background watcher** (watchdog/inotify + a task queue such as django-q or Celery) that re-scans module/container roots when they change.
- Frontend framework is the implementer's choice; the prototype is plain HTML/JS and should be rebuilt in whatever the project standardises on.

## Fidelity
**High fidelity** for `ilifu Software Catalog.dc.html` — final colours, type, spacing, states and interactions; recreate closely.
**Low fidelity** for `ilifu Software Catalog Wireframes.dc.html` — the exploration that preceded it (options 1a–1d, 2a–2c). Useful for rationale and rejected alternatives; do not build from it. The hi-fi design implements wireframe option **2a** plus the request form from **2c**.

---

## Screens / Views

### 0. Prototype chrome (do NOT build)
The top strip labelled `WIREFRAME · PROTOTYPE` with screen tabs and theme buttons exists only to demo the four screens in one file. In the real app, screens are routes and the theme is a user preference.

Routes: `/software` (public if anonymous, catalog if authed) · `/software/request` · `/admin/software/scan`.

---

### 1. Catalog (authenticated) — `data-screen-label="catalog"`
**Purpose:** find software, pick a version, get the exact load/run line, read the manual.

**Layout**
- App header: full width, `padding: 12px 18px`, `background: --panel`, `border-bottom: 1px solid --line`. Left: wordmark `ilifu / software` (15px, 700 on "ilifu", 500 on "software", `--dim` slash). Then a 11px `--dim` stats line: "1,412 packages · 8,930 binaries · scanned 12 min ago". Right (`margin-left:auto`, gap 14px, 11.5px): links `request software`, `docs`, `support`, then a 24px circular avatar (`background --accent2`, `border 1px --line2`, 10px accent initials) + username, separated by `border-left: 1px solid --line` with `padding-left: 8px`.
- Body: flex row, `min-height: calc(100vh - 34px - 50px)`.
  - **Left pane** — `width: 326px; flex: none`, `background --panel`, `border-right: 1px solid --line`.
  - **Right pane** — `flex: 1; min-width: 0`, column.
- App wrapper has `min-width: 1180px` (desktop-only by decision; no mobile layout designed yet).

**Left pane — search block** (`padding: 13px`, `border-bottom: 1px solid --line`, gap 9px)
- Search field: row, `background --field`, `border 1px solid --line2`, `radius 4px`, `padding 8px 10px`, gap 7px. Leading `▻` glyph in `--accent` (12px). Transparent borderless `<input>`, 12px, placeholder "search software, binaries, man pages…". Trailing hint: `⌘K` when empty, `✕` (clears) when there is a query, 11px `--dim`.
- Filter chips row (gap 6px): `all sources` / `module` / `container` / `has man`. Chip = `padding 4px 9px`, `radius 3px`, 10.5px. Inactive: transparent bg, `--fg2` text, `1px solid --line2`. Active: `--accent` bg, `--on-accent` text, `--accent` border, weight 500. Source chips are a single-select group; `has man` is an independent toggle.

**Left pane — two modes (this is the key idea of the design)**
- **Browse mode** (query empty): heading `BROWSE BY DOMAIN` (10px, `letter-spacing .1em`, `--dim`). One accordion row per domain: caret (`▾`/`▸`, `--accent`, 10px fixed width), name (12.5px; open = weight 500 + `background --panel2`), count right-aligned 10px `--dim`. Open domain reveals its packages indented `padding-left: 24px`: package name (11.5px), a tiny source tag (`mod`/`sif`, 9.5px, `1px solid --line2`, radius 2px), version count (`4v`) right-aligned, then a `show all N →` link in `--accent` (10px). Selected package row: `background --sel`, `--fg` text, `border-left: 2px solid --accent`.
  Domains and totals: Radio astronomy 214 · Bioinformatics 386 · Languages & compilers 97 · ML & data science 128 · Workflow & utilities 241 · Uncategorised 146.
- **Search mode** (query non-empty): the same column becomes the result list. Heading "N results for \"q\"". Result row: name (12.5px, weight 500), kind tag (`module` | `container` | `binary`), right-aligned meta (`4 versions` for packages, `in blast/2.15.0` for binaries), then a 10.5px `--dim` blurb. Selection styling identical to browse rows. Max 14 results.
- **Scope strip** (browse mode with a domain open): `padding 8px 13px`, `background --panel2`, 10.5px `--dim`, text "browsing <Domain>", right-aligned `clear` link in `--accent`.
- **Empty state** (query with no matches): dashed `1px --line2` box, radius 4, `padding 13px`, gap 9 — title `No software matching "x"` (12px), a 10.5px sans explanation ("Nothing in the modules or containers we scan provides this. If it's free and open source, we can look at installing it."), and a solid accent button `request it →` that navigates to the request form **with the query prefilled**.

**Right pane — package header** (`padding: 15px 18px 13px`, `border-bottom 1px solid --line`, gap 12px)
1. Breadcrumb, 11px `--dim`: `<Domain> / <package> / <version>`.
2. Title row: package name 22px/700/`letter-spacing -.02em`; source badge (10px, `--accent` text + `1px solid --accent`, radius 2, `padding 1px 5px`); one-line blurb 11.5px `--fg2` in the sans face.
3. Version row: label `VERSION` (10px, tracking .1em, `--dim`), then version pills (`padding 4px 10px`, 11px, same active/inactive treatment as filter chips), then a note "· newest first" / "· only version installed". `white-space: nowrap`.
4. Load line: `background --code`, `1px solid --line`, radius 4, `padding 10px 12px`. Accent `$`, then the command (12px, ellipsised), then a `copy` button right-aligned (transparent, `1px --line2`, 10.5px) that switches to `copied ✓` for 1400ms.
   - module: `module load <name>/<version>`
   - container: `singularity exec <sif path> <primary binary>`

**Right pane — tab bar**: `padding: 0 18px`, `border-bottom 1px solid --line`, `white-space: nowrap`. Tabs `man pages (N)` · `binaries (N)` · `environment` · `provenance`. Tab = transparent, `padding 11px 14px`, 11.5px; active gets `border-bottom: 2px solid --accent`, `--fg`, weight 500; inactive `--dim`.

**Tab: man pages** — two columns.
- Man list: `width 190px`, `border-right 1px solid --line`, `padding 12px 8px`. Heading `MAN PAGES`. Entry `name(1)`, 11.5px, `padding 6px 7px`, radius 3; selected = `background --sel`, `--fg`, weight 500. If the version has none: 10.5px `--dim` "No man pages found on this version's MANPATH."
- Reader: meta bar (`padding 9px 16px`, `background --panel2`, `border-bottom 1px --line`, 10.5px `--dim`) reading `CASA(1) · rendered from roff · casa/6.6.4`, right side a `find in page` pill (`1px --line2`, radius 3, `padding 3px 7px`) and a `view raw roff ↗` link. Body `padding 18px 22px`, `max-width 760px`, gap 16px. Section headings 11px/700/`letter-spacing .12em` in `--accent`: NAME, SYNOPSIS, DESCRIPTION, OPTIONS, SEE ALSO. Content indented `padding-left 18px`. NAME/SYNOPSIS in mono 12.5px (`--fg`/`--fg2`, line-height 1.7). DESCRIPTION paragraphs in the **sans** face 13px/1.65, `--fg2`, `text-wrap: pretty`. OPTIONS = list of (flag in mono 12px `--fg`) + (indented sans 12.5px/1.6 `--fg2`) pairs, gap 11px. SEE ALSO in `--accent` (cross-links to other man pages).

**Tab: binaries** — `max-width 820px`. Intro line 10.5px `--dim` sans. Table `1px solid --line`, radius 4: header row `background --panel2`, 10px tracking .08em `--dim`, grid `200px 1fr 90px` — BINARY / PATH / MAN. Rows `padding 9px 12px`, `border-top 1px --line`, 11.5px; binaries that have a man page render their name and the `yes` cell in `--accent`, others `--fg`/`--dim` with `—`. Paths ellipsised: `<prefix>/bin/<bin>` for modules, `<sif> → /opt/bin/<bin>` for containers.

**Tab: environment** — three blocks, `max-width 820px`, each with a 10px tracking-.1em `--dim` label:
- `HOW TO RUN — INTERACTIVE` — one-line command in a `--code` block.
- `SBATCH SNIPPET` — multi-line `white-space: pre-wrap` `--code` block with shebang, `#SBATCH --job-name/--cpus-per-task=8/--mem=32G/--time=04:00:00`, then `module load …; srun …` or `srun singularity exec …`.
- `VARIABLES SET BY THIS VERSION` — key/value rows (grid `150px 1fr`), keys in `--accent`, values `--fg2` ellipsised. Modules: PATH, MANPATH, LD_LIBRARY_PATH, `<NAME>_HOME`. Containers: SIF, PATH (in container), MANPATH (in container), BINDS.

**Tab: provenance** — key/value rows (grid `160px 1fr`) proving where the record came from, then "Something wrong here? / report a problem with this entry".
- module: record type, modulefile path (`…/<name>/<version>.lua`), prefix, `binaries from: prepend_path("PATH", …) → directory walk`, `man pages from: prepend_path("MANPATH", …) → man*/**, roff → HTML`, last scanned.
- container: record type, image path, digest (`sha256:…`), `binaries from: singularity exec … sh -c 'echo $PATH'`, `man pages from: MANPATH walk inside image, roff → HTML`, last scanned (+ when the digest last changed).

---

### 2. Request software (authenticated only) — `data-screen-label="request"`
**Purpose:** ask for software that isn't installed. Login-gated so every request carries a real identity and research group.

**Layout:** `max-width 1180px`, centred, `padding 26px 22px 60px`, flex row gap 30px — form column (`flex: 1`) + `width 310px` sidebar.

**Form column**
- Breadcrumb `software / request` (11px), title "Request software" (22px/700), 13px sans intro (`max-width 620px`).
- **Licence notice** — box `1px solid --warn`, radius 4, `padding 12px 14px`, an `!` glyph in `--warn`, then 12.5px sans: **"Only free and open-source software can be requested."** (bold, `--fg`) + "Licensed or commercial packages can't be installed on shared cluster storage from a request — contact support@ilifu.ac.za to arrange your own licence."
- Fields (`max-width 620px`, gap 16px). Every label is 10px, tracking .1em, `--dim`, uppercase. Every input: `background --field`, `1px solid --line2`, radius 4, `padding 10px 12px`, 12.5px, `color --fg`, `outline: 0`.
  1. `SOFTWARE NAME *` — placeholder "e.g. bwa-meth". Below it a **live catalogue check** (10.5px): empty → "Checked against the catalogue as you type." (`--dim`); match → "⚠ <name> already exists on the cluster — check it before requesting." (`--warn`); no match → "✓ no match on the cluster — this looks like a genuine gap." (`--accent`). Matching is case-insensitive against package names **and** binary names.
  2. Row of two: `VERSION *` (placeholder "e.g. 0.2.7 or latest") and `LICENCE` `<select>` — MIT, BSD-3-Clause, GPL-3.0, Apache-2.0, Other open licence, Not sure.
  3. `WHERE CAN IT BE OBTAINED? *` — placeholder "https://github.com/… · conda package · docker://… · release tarball URL"; helper text "A repository, release tarball, conda/PyPI package, or container registry reference. Source we can build from is best."
  4. `PREFERRED DELIVERY` — three chips, single-select: `no preference` (default) / `lua module` / `container`; `padding 7px 12px`, 11.5px, same active treatment as filter chips.
  5. `WHAT DO YOU NEED IT FOR?` — `<textarea>` `min-height 88px`, `resize: vertical`, sans face, placeholder "Project, research group, and roughly how many people will use it."
  6. **Open-source confirmation checkbox** — 15px square, `1px solid --line2`, radius 3; checked = `--accent` fill with an `--on-accent` ✓. Label 12.5px sans: "I confirm this software is free and openly licensed."
- Actions: `Submit request` — **disabled until the checkbox is ticked** (disabled: `background --line`, `--dim` text, `cursor: not-allowed`; enabled: `--accent` bg, `--on-accent` text; `padding 11px 17px`, 12.5px/500, radius 4). `Cancel` (transparent, `1px --line2`). Right-aligned hint 10.5px `--dim`: "confirm the licence to submit" → "goes to the ilifu support queue".

**Sidebar — `YOUR REQUESTS`**: `1px solid --line`, radius 4, `padding 15px`, `background --panel`. Each item: status badge (9.5px, coloured text + 1px border of the same colour, radius 2 — `building` `--warn`, `installed` `--accent`, `declined` `--err`), name 12px, right-aligned relative date 10px `--dim`, then a 10.5px `--dim` sans note; `border-bottom 1px --line`. Footer line: "Median turnaround for open-source builds: about 8 working days."

---

### 3. Public list (anonymous) — `data-screen-label="public"`
**Purpose:** show that the cluster has the software, without leaking version inventory or docs. Cacheable static page.

- Header as the catalog but right side is `docs`, `request an account`, and a solid accent `Sign in with ilifu` button (`padding 8px 13px`, 11.5px/500, radius 4, `--on-accent` text).
- Body `max-width 1060px` centred, `padding 34px 22px 60px`, gap 26px. Title "Software on the ilifu cluster" (24px/700). Intro 14px sans/1.65 `--fg2` with an inline "Sign in" link: "Everything below is available to ilifu users as a Lua module or a Singularity container. Sign in to search, see which versions are installed, read man pages, and request new software."
- One group per domain (Uncategorised excluded): heading row (13px/500 name + 10.5px `--dim` "N packages") with `border-bottom 1px --line`, `padding-bottom 6px`; then a wrapping row of name chips (`1px solid --line2`, radius 3, `padding 4px 9px`, 11.5px, `--fg2`), gap 7px. **Names only — no versions, no man pages, nothing clickable.**
- Request prompt: dashed `1px --line2` box, `padding 15px 17px` — 12.5px sans copy ("Need something that isn't listed? Free and open-source software can be requested from inside the catalogue once you're signed in.") + right-aligned outline button `Sign in to request →` (accent text + accent border).
- Footer note 10.5px `--dim`: "Package names only · versions and documentation require an account · list regenerated nightly".

---

### 4. Admin — scan configuration — `data-screen-label="admin"`
**Purpose:** the one thing only staff can supply — where to scan — plus proof the scanner is working.

- Title row: "Scan configuration" (22px/700), an `admin only` badge in `--warn`, right-aligned 11px `--dim` "keycloak group: ilifu-software-admin".
- Two columns, gap 22px: main (`flex: 1`) and `width 300px` sidebar.
- **MODULE ROOTS** / **CONTAINER ROOTS** — each a 10px tracking-.1em `--dim` label plus a 10.5px `--dim` explanation ("scanned with \`module show\` — PATH / MANPATH parsed from each modulefile" · "*.sif inspected for PATH binaries and man pages; skipped when the digest is unchanged"), then a bordered table. Row grid: `12px 1fr 130px 120px 60px` — status dot (8px circle: `--accent` healthy / `--warn` queued / `--err` unreadable), path (ellipsised), count ("412 modulefiles", "96 .sif"), status text in the matching colour, right-aligned `edit`. Last row of each table is an add form: text input (placeholder `/path/to/modulefiles` / `/path/to/containers`) + outline accent `add path` button.
- **WATCHER** — bordered card: status line (8px `--accent` dot, "running" in `--accent`, then `--dim` "last event 3 min ago · 4 scan jobs today · 0 failed"), right-aligned `rescan all` button that flips to `queued ✓` for 1600ms. Below it a `--code` log block, 10.5px/1.6, rows of `timestamp` (`--dim`, `flex: none`) + message; indexing lines in `--accent`, warnings in `--warn`. The log deliberately shows the pipeline: inotify event → `parsed prepend_path PATH(2) MANPATH(1)` → `indexed 12 binaries, 6 man pages (roff → html)` → digest change on a .sif → `singularity exec: resolved PATH inside image` → a permissions warning.
- Sidebar cards (`1px --line`, radius 4, `padding 14px`, `background --panel`): **INDEX** stats (packages 1,412 · versions 3,806 · binaries 8,930 · man pages 4,271 · index size 218 MB · full rescan ~19 min); **REQUEST QUEUE** with a "3 new" accent count and rows of status badge + name + requester; **CATEGORY MAPPING** — "146 packages are uncategorised. Domains come from an editable keyword map, not guesswork." + `edit mapping rules →`.

---

## Interactions & Behavior
- **Search** filters on input (no submit). Matches package names, blurbs, and **binary names** — a binary hit is a first-class result row whose meta says which package/version provides it; selecting it opens that package.
- **Left pane mode switch**: non-empty query ⇒ results; empty query ⇒ domain tree. Nothing else changes, so the detail pane never loses its content.
- **Domain accordion**: single-open. Clicking the open domain closes it.
- Selecting a package resets version to newest, man page to the first available, and the tab to `man pages`.
- Selecting a version resets the selected man page (man inventory is per version).
- `copy` on the load line → clipboard, label becomes `copied ✓` for 1400ms. `rescan all` → `queued ✓` for 1600ms.
- Empty search → `request it →` navigates to the form with the software name prefilled.
- Request form: live catalogue check on the name field (debounce ~250ms in production, fuzzy/trigram match); submit disabled until the open-source checkbox is ticked.
- **Theme** is a user preference (three options shipped); the prototype's top-bar switcher is not part of the product.
- No animations beyond instant state changes and the two transient button labels. Hover/focus: links go `--accent` → `--fg` with underline; buttons and rows lift to `--panel2`/`--sel`.
- **Responsive:** desktop only by decision. Wrapper `min-width: 1180px`. A mobile layout (left pane as a sheet) has not been designed.

## State Management
Client state in the prototype: `screen`, `theme`, `query`, `srcFilter` (all|module|container), `manOnly`, `openDomain`, `pkg`, `version`, `tab` (man|bin|env|prov), `man`, `copied`, `reqName`, `delivery`, `oss`, `rescanned`. In production, `query/srcFilter/manOnly/openDomain/pkg/version/tab/man` should be URL state so a search or a man page can be pasted into a support ticket.

Suggested API (django-ninja):
- `GET /api/domains` → name, count (cached).
- `GET /api/search?q=&domain=&source=&has_man=&page=` → mixed package/binary hits + facet counts computed from the same query.
- `GET /api/packages/{slug}` → blurb, domain, source, versions[].
- `GET /api/versions/{id}` → binaries[], man index, env vars, provenance.
- `GET /api/man/{id}` → sanitised HTML (+ `?raw=1` for the roff source).
- `POST /api/requests`, `GET /api/requests/mine`.
- `GET/POST/PATCH /api/admin/scan-roots`, `POST /api/admin/rescan`, `GET /api/admin/events`.

Scan pipeline to implement behind that API:
- **Modules:** `module show`/lmod spider → parse `prepend_path("PATH"|"MANPATH", …)` → walk those dirs for executables and `man*/**` pages.
- **Containers:** `singularity exec <sif> sh -c 'echo $PATH'` → list those dirs inside the image → same man walk. Store the image **digest** and skip unchanged images.
- **Man rendering:** roff → HTML at index time (`mandoc -T html` or groff), sanitise, store; also index the man text for search.
- **Watcher:** inotify/watchdog on every root, debounce, enqueue scan jobs so a large rescan never blocks the API. Write `ChangeEvent` rows (added/updated/removed) — they feed the admin log and a "changed this week" feed.
- **Categories** cannot be inferred reliably: keep an editable keyword/regex → domain mapping table plus an `Uncategorised` bucket for triage.
- `SoftwareRequest(user, name, version, source_url, licence, delivery_pref, justification, status, admin_note)`; status enum new / accepted / building / installed / declined; on `installed`, link to the catalogue entry the scanner created.

## Design Tokens
CSS custom properties on `:root`; themes override them wholesale. `--code` is the terminal/code surface, `--field` the input surface, `--on-accent` text drawn on accent fills — keep those three distinct (collapsing them breaks contrast in light themes).

| token | terminal (default) | idia | amber |
|---|---|---|---|
| `--bg` | #0c0f0e | #f4f6f8 | #100d08 |
| `--panel` | #131716 | #ffffff | #171309 |
| `--panel2` | #191e1c | #eef2f5 | #1d180d |
| `--line` | #252c29 | #dde3e8 | #2c2413 |
| `--line2` | #323a36 | #c2ccd4 | #3d331c |
| `--fg` | #dfe6e2 | #00355e | #f0d9a7 |
| `--fg2` | #aab5af | #3c5063 | #c4ab7c |
| `--dim` | #7d8a83 | #6c7b8a | #8d7a55 |
| `--accent` | #5fd39a | #0079ad | #e8a33d |
| `--accent2` | #1d3b30 | #dcf0f9 | #3a2a10 |
| `--warn` | #dcb166 | #8a5b0c | #e8c23d |
| `--err` | #df7a62 | #a3301c | #d9694a |
| `--code` | #080a09 | #00355e | #0a0805 |
| `--field` | #080a09 | #ffffff | #0a0805 |
| `--on-accent` | #080a09 | #ffffff | #0a0805 |
| `--sel` | #1c2b25 | #e2f2fa | #332510 |

The **idia** theme is derived from `https://gateway.idia.ac.za/static/idia.css` (`--darkblue #00355e`, `--lightblue #009ada`). The accent is deliberately darkened to **#0079ad** so text and icons on white pass WCAG AA; use #009ada only for large fills if you need an exact brand match.

**Type**: `JetBrains Mono` (400/500/700) for all UI, labels, commands and man page headings — the terminal feel comes from the type, not from a CLI. `IBM Plex Sans` (400/500) for prose only: man DESCRIPTION/OPTIONS text, helper text, notices. Sizes in use: 9.5, 10, 10.5, 11, 11.5, 12, 12.5, 13, 15, 22, 24px. Tracking: `-.02em` on 22–24px titles, `.1em` on 10px uppercase labels, `.12em` on man section headings.

**Spacing**: 2, 4, 6, 7, 9, 11, 13, 14, 16, 18, 22, 26, 30px. **Radius**: 2 (tiny tags), 3 (chips, inner blocks), 4 (cards, inputs, code blocks), 50% (avatar/dots). **Borders**: 1px only. **Shadows**: none anywhere.

## Assets
None. No images, no icon set, no SVG — every glyph is a text character (`▻ ▾ ▸ ✓ ✕ $ !`). Fonts load from Google Fonts; self-host them in production. If the app is embedded in the IDIA gateway, use the gateway's own logo asset (`/static/img/idia_logo.svg`) rather than reproducing it.

## Files
- `ilifu Software Catalog.dc.html` — **the hi-fi design**. Single self-contained HTML file: markup between `<x-dc>` tags, behaviour in the `class Component` script (state, sample data `PKGS`, theme table `THEMES`, per-screen `renderVals` output). Open it directly in a browser; use the top bar to move between the four screens and three themes.
- `ilifu Software Catalog Wireframes.dc.html` — lo-fi exploration and annotations (green = UX rationale, amber = backend logic). Turn 2 options are the accepted direction; turn 1 shows the alternatives considered.
