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

from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

MIN_MAN_SECTION = 1
MAX_MAN_SECTION = 9


class SnapshotPayload(BaseModel):
    """Base for every snapshot payload model: immutable, unknown fields refused."""

    model_config = ConfigDict(frozen=True, extra='forbid')


class BinaryPayload(SnapshotPayload):
    """An executable found on PATH for a given version."""

    name: str
    path: str


class ManPagePayload(SnapshotPayload):
    """A single man page, shipped as raw roff.

    `roff` is the untouched source text as read from disk (or extracted from
    a container image) — the server runs mandoc and sanitises with nh3 at
    render time, never at ingest, so a sanitiser fix can re-render every man
    page without a rescan.
    """

    name: str
    section: int = Field(ge=MIN_MAN_SECTION, le=MAX_MAN_SECTION)
    roff: str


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
    env: dict[str, list[str]] = Field(default_factory=dict)
    binaries: list[BinaryPayload] = Field(default_factory=list)
    manpages: list[ManPagePayload] = Field(default_factory=list)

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
    """

    batch_index: int = Field(ge=0)
    packages: list[PackagePayload]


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
