# Container definition files on the provenance tab

*2026-08-04 · lands on the `container-libraries` branch*

## Problem

The catalogue records what a container image *contains* (binaries, man pages,
libraries) but nothing about how it was *built*. Each SIF image usually carries its
build recipe — the Apptainer definition file — readable via
`apptainer inspect --deffile <image.sif>`.

## Decisions

- **Provenance tab block**, below the existing key-value rows. The tab's charter
  ("where this record came from, nothing computed to look plausible") is exactly what
  a def file is; no sixth tab, no new URL state.
- **Display-only.** No FTS/search work — search already finds packages, binaries and
  libraries by name.
- **Absence is stated, not hidden.** A container whose image records no def file shows
  "No definition file is recorded in this image." A module version gets no block at all.

## Design

**Three-valued semantics, end to end.** Verified against apptainer source:
`inspect --deffile` answers exit 0 with empty stdout for an image without a def file
(SIF `DataDeffile` descriptor, falling back to `cat /.singularity.d/Singularity`
guarded by `[ -f ]`; real failures exit 255). So the wire field
(`VersionPayload.deffile`), the DB column (`Version.deffile`, nullable TextField) and
the panel all distinguish:

| value | meaning | server on update | tab |
|---|---|---|---|
| `None`/NULL | not collected (old collector, or inspect failed) | keeps stored value | "not collected yet" note |
| `''` | inspected; image records none | overwrites | "no definition file recorded" note |
| text | the recipe (collector-stripped) | overwrites + `definition file` change tag | scrollable code block |

**Collector.** `ContainerRuntime` gains a second primitive, `inspect_deffile` — it is
not an exec inside the image, so it is not an `exec_capture` command. The scan reads
the def file *last*, only once every listing has succeeded (no exec spent on a payload
already doomed). A failed inspect is **item-grade**: payload kept, image excluded from
the scan cache so the next scan retries — a `.sif`'s bytes never change, so a cached
hole would replay via digest-skip forever. `CACHE_FORMAT` 3 → 4 (one full rescan).

**Server.** `deffile` is a column on `Version`, so the provenance tab keeps its
0-query promise (`('prov', 0)` in the query-count test). Rendering is Django
autoescape in a `<pre class="detail-code detail-code--deffile">` — no nh3, no mandoc,
no new tokens; the block rides on `--code`/`--on-code` so all thirteen themes are
covered. The block is height-capped (320px, scrolls internally) so the report link
stays reachable.

**Deployment order: server first.** The contract is `extra='forbid'`, so a new
collector posting `deffile` to an old server 422s the whole upload. Deploy catalog,
migrate, `docker compose restart worker beat`, then upgrade the collector. The first
scan after the upgrade is a full rescan and runs down the no-cached-payload path —
run it attended.

## Deviations flagged

- The handoff's provenance tab is key/value rows and the report line only; the
  def-file block is flagged for design sign-off in `detail_panels.DefinitionFile`,
  like the fifth tab in `views_catalog.TABS`.
