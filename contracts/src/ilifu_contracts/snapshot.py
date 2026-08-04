"""Shared snapshot payload schema.

The collector builds these models while scanning module trees and container
images on an ilifu login node; the Django app parses them at the ingest API
boundary and diffs a snapshot against current database state. Both sides
import this module, so a malformed payload — an impossible module/container
mix, a duplicate version, an unexpected field — must fail validation *here*,
at the contract boundary, rather than three layers into the diff engine.

All models are frozen (they are messages, not mutable state) and forbid
unknown fields (``extra='forbid'``): a collector sending a field the server
does not understand fails loudly instead of the extra data being silently
dropped.

# NOTE: `frozen=True` blocks *field reassignment* (`version.version = ...`
# raises), but the `env`/`binaries`/`manpages` containers are still ordinary
# `dict`/`list` instances whose contents can be mutated in place. The shared
# contract shape (`snapshot.py` docstring in the handoff) specifies these as
# lists/dicts, and pydantic v2 does not deep-freeze nested mutable containers
# without extra machinery (e.g. wrapping every list in a custom immutable
# sequence). We accept shallow immutability rather than add that machinery:
# these are short-lived request/response payloads, not long-lived state.
"""

from __future__ import annotations

import hashlib
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

MIN_MAN_SECTION = 1
MAX_MAN_SECTION = 9

#: Must equal `software.Library.name.max_length` and `.library_version`'s. A
#: test in the catalog suite asserts they agree, so widening the column
#: without widening these fails in the suite rather than as a 422 from a
#: cluster login node.
MAX_LIBRARY_NAME_LENGTH = 200
MAX_LIBRARY_VERSION_LENGTH = 100


class SnapshotPayload(BaseModel):
    """Base for every snapshot payload model: immutable, unknown fields refused."""

    model_config = ConfigDict(frozen=True, extra='forbid')


class BinaryPayload(SnapshotPayload):
    """An executable found on PATH for a given version."""

    name: str
    path: str


class ManPagePayload(SnapshotPayload):
    """A single man page, shipped as raw roff or as a reference to it.

    The roff is the untouched source text as read from disk (or extracted
    from a container image) — the server runs mandoc and sanitises with nh3 at
    render time, never at ingest, so a sanitiser fix can re-render every man
    page without a rescan.

    It arrives one of two ways, and exactly one:

    - `roff`, inline. Simple, and what a collector predating the blob map
      sends.
    - `roff_sha256`, naming an entry in the enclosing `SnapshotBatch.blobs`.
      Every version of a package carries its own full man page inventory and
      adjacent versions ship near-identical pages — on the real cluster 6,448
      man pages are only 3,469 distinct blobs, so 37% of the raw bytes are
      literal duplicates. Compression does not reach them: gzip's window is
      32 KB and the copies sit megabytes apart. Referencing them by digest
      does, and it is the only place in the pipeline that can.
    """

    name: str
    section: int = Field(ge=MIN_MAN_SECTION, le=MAX_MAN_SECTION)
    roff: str | None = None
    roff_sha256: str | None = None

    @model_validator(mode='after')
    def _require_roff_xor_digest(self) -> Self:
        if (self.roff is None) == (self.roff_sha256 is None):
            raise ValueError(
                f'man page {self.name!r} must carry exactly one of roff (inline) or '
                'roff_sha256 (a reference into the batch blob map)'
            )
        return self


class LibraryPayload(SnapshotPayload):
    """One library installed *inside* a version's prefix.

    `Library` rather than `Package` deliberately, even though Python's own
    word is "package": `Package` is already this catalogue's top-level entity,
    and `numpy` inside `python/3.13.2` is emphatically not one of those — it
    has no domain, no slug, and no versions of its own in the catalogue's
    sense. The domain-term mismatch (R says library, Python says package)
    belongs at the display layer, where a heading can say "PYTHON PACKAGES".

    `version` is the *library's* version, which has nothing to do with the
    enclosing `VersionPayload.version`: `numpy 2.1.0` inside `python 3.13.2`.

    Discovered from on-disk metadata only — an R `DESCRIPTION`, a wheel's
    `METADATA`, an egg's `PKG-INFO`. Nothing runs `Rscript` or `pip`: an
    installed library tree already carries its own inventory as text, so
    there is nothing to gain by executing anything to read it.
    """

    #: The lengths of `software.Library.name` and `.library_version`. Bounded
    #: here because both values come from files nobody in this project wrote
    #: — thousands of third-party `METADATA` and `DESCRIPTION` headers — and
    #: an over-long one reaching Postgres is a `DataError` that aborts the
    #: whole of `apply_snapshot`'s transaction. Every rescan then reads the
    #: same file and fails the same way, so one unlucky library costs the root
    #: every future scan. A 422 names the file instead, before anything is
    #: staged.
    ecosystem: Literal['r', 'python']
    name: str = Field(max_length=MAX_LIBRARY_NAME_LENGTH)
    version: str = Field(max_length=MAX_LIBRARY_VERSION_LENGTH)

    @model_validator(mode='after')
    def _reject_unnamed_library(self) -> Self:
        if not self.name.strip() or not self.version.strip():
            raise ValueError('a library must carry a non-empty name and version')
        return self


class VersionPayload(SnapshotPayload):
    """One installed version of a package: either a module or a container.

    `env` maps an environment variable name to the list of path entries it
    was prepended with (`prepend_path("PATH", ...)` / `prepend_path("MANPATH",
    ...)` are multi-valued, hence a list even for the common case of a single
    entry). Single-valued variables such as `<NAME>_HOME` are represented as
    a one-element list rather than a bare string, so `env` has one uniform
    shape regardless of the variable.
    """

    version: str
    prefix: str | None = None
    modulefile: str | None = None
    image_path: str | None = None
    image_digest: str | None = None
    #: The image's Apptainer definition file, three-valued on purpose:
    #:
    #: - ``None`` — not collected: an older collector, or an inspect that
    #:   failed this scan. The server must leave whatever it stored alone.
    #: - ``''`` — collected, and the image records none. `apptainer inspect
    #:   --deffile` answers exit 0 with empty stdout for an image built
    #:   without a def file, so absence is a fact, not a failure, and the
    #:   catalogue says so explicitly.
    #: - text — the definition file, whitespace-stripped by the collector.
    deffile: str | None = None
    env: dict[str, list[str]] = Field(default_factory=dict)
    binaries: list[BinaryPayload] = Field(default_factory=list)
    manpages: list[ManPagePayload] = Field(default_factory=list)
    libraries: list[LibraryPayload] = Field(default_factory=list)

    @model_validator(mode='after')
    def _reject_duplicate_library_keys(self) -> Self:
        seen: set[tuple[str, str]] = set()
        for library in self.libraries:
            key = (library.ecosystem, library.name)
            if key in seen:
                raise ValueError(
                    f'duplicate library {library.name!r} ({library.ecosystem}) within version '
                    f'{self.version!r}; the diff engine keys on (ecosystem, name)'
                )
            seen.add(key)
        return self

    @model_validator(mode='after')
    def _require_module_xor_container_fields(self) -> Self:
        is_module = self.prefix is not None and self.modulefile is not None
        is_container = self.image_path is not None and self.image_digest is not None
        module_field_set = self.prefix is not None or self.modulefile is not None
        container_field_set = self.image_path is not None or self.image_digest is not None

        if (is_module and container_field_set) or (is_container and module_field_set):
            raise ValueError(
                'a version must set exactly one of {prefix, modulefile} (module) or '
                '{image_path, image_digest} (container), not both'
            )
        if not is_module and not is_container:
            raise ValueError(
                'a version must set exactly one of {prefix, modulefile} (module) or '
                '{image_path, image_digest} (container); got neither, or a partial set'
            )
        return self

    @model_validator(mode='after')
    def _reject_deffile_on_a_module_version(self) -> Self:
        # A module has no image to inspect, so a def file on one — even an
        # empty one, which would claim "inspected, none found" — is a
        # collector bug rather than an unusual module. `image_path` is the
        # same shape test `ingest._require_payload_matches_kind` uses, and the
        # xor validator above has already settled that the payload is one
        # shape or the other.
        if self.deffile is not None and self.image_path is None:
            raise ValueError(
                'a definition file belongs to a container version; module version '
                f'{self.version!r} must not carry one'
            )
        return self

    @model_validator(mode='after')
    def _reject_empty_version_string(self) -> Self:
        if not self.version.strip():
            raise ValueError('version must not be empty')
        return self


class PackagePayload(SnapshotPayload):
    """A software package and every version of it found on this root."""

    name: str
    blurb: str | None = None
    versions: list[VersionPayload]

    @model_validator(mode='after')
    def _reject_empty_name(self) -> Self:
        if not self.name.strip():
            raise ValueError('package name must not be empty')
        return self

    @model_validator(mode='after')
    def _reject_duplicate_version_strings(self) -> Self:
        seen_versions: set[str] = set()
        for version in self.versions:
            if version.version in seen_versions:
                raise ValueError(
                    f'duplicate version {version.version!r} within package {self.name!r}; '
                    'the diff engine keys on (package, version)'
                )
            seen_versions.add(version.version)
        return self


class SnapshotOpen(SnapshotPayload):
    """Request body for `POST /api/ingest/snapshots`: declares a new snapshot."""

    root: str
    kind: Literal['module', 'container']
    scanned_at: AwareDatetime
    collector_version: str


class SnapshotOpened(SnapshotPayload):
    """Response body for `POST /api/ingest/snapshots`."""

    snapshot_id: int = Field(ge=1)


class SnapshotBatch(SnapshotPayload):
    """Request body for one `POST /api/ingest/snapshots/{id}/packages` chunk.

    `batch_index` is the chunk's own zero-based position in the upload, and it
    is what makes a batch POST *idempotent*. The collector retries a request
    that timed out or returned 5xx, and it cannot tell a request the server
    never saw from one whose response was lost on the way back — so without an
    index, staging could only ever append, and a retry of an already-staged
    batch would silently double its packages. The count check in
    `SnapshotComplete` would then fail the whole scan, blaming a *duplicated*
    chunk on the mechanism meant to catch a *dropped* one. Keyed by index, a
    re-sent batch overwrites its own slot and staging converges on the same
    state however many times any batch is delivered.

    `blobs` maps a SHA-256 digest to the roff every man page in this batch
    that names it shares. It is scoped to the batch on purpose: a reference
    is always resolvable from the same request, so there is no server state to
    keep, no extra round trip, and no question of what to do when the server
    no longer holds a blob a collector assumed it had. The saving is real
    without any of that — 4.92 MB to 3.41 MB gzipped across a whole module
    root, and 16.75 MB to 1.77 MB for `openmpi`, its worst single package.
    """

    batch_index: int = Field(ge=0)
    packages: list[PackagePayload]
    blobs: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode='after')
    def _require_blobs_keyed_by_their_own_digest(self) -> Self:
        for digest, roff in self.blobs.items():
            actual = hashlib.sha256(roff.encode()).hexdigest()
            if actual != digest:
                raise ValueError(
                    f'blob {digest!r} does not match the SHA-256 of its content ({actual!r})'
                )
        return self

    @model_validator(mode='after')
    def _require_every_referenced_blob_to_be_present(self) -> Self:
        for package in self.packages:
            for version in package.versions:
                for manpage in version.manpages:
                    if manpage.roff_sha256 is not None and manpage.roff_sha256 not in self.blobs:
                        raise ValueError(
                            f'man page {manpage.name!r}({manpage.section}) in package '
                            f'{package.name!r} references roff blob {manpage.roff_sha256!r}, '
                            'which this batch does not carry'
                        )
        return self


class SnapshotComplete(SnapshotPayload):
    """Request body for `POST /api/ingest/snapshots/{id}/complete`.

    `package_count` is a sanity check against how many packages the server
    actually received across all batches, guarding against a dropped or
    duplicated chunk.
    """

    package_count: int = Field(ge=0)


class SnapshotAccepted(SnapshotPayload):
    """Response body for `POST /api/ingest/snapshots/{id}/complete`.

    `/complete` *enqueues* the diff-and-apply rather than running it inline —
    a full ~1400-package root must never be diffed on the request/response
    cycle — so all it can honestly tell the collector is that the snapshot
    was accepted for processing. This lives here, in the shared contract,
    rather than only in the server: it is what the collector parses off the
    wire, and the one time this shape was declared on the server alone the
    two sides silently disagreed about it (the collector read `/complete`'s
    reply as a `SnapshotResult`, which has none of these fields).
    """

    snapshot_id: int = Field(ge=1)
    status: Literal['accepted'] = 'accepted'


class SnapshotResult(SnapshotPayload):
    """The outcome of diffing and applying a snapshot.

    Produced by the server's ingest pipeline once the enqueued apply has
    actually run — it is the *task's* result, not a response body any of the
    three ingest endpoints returns. See `SnapshotAccepted` for what
    `/complete` replies with.
    """

    added: int = Field(ge=0)
    updated: int = Field(ge=0)
    removed: int = Field(ge=0)
