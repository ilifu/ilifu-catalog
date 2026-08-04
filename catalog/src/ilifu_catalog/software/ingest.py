"""Diff a full snapshot of one scan root against the catalogue and apply it.

The collector never touches the database. It ships a *full snapshot per
root* — every package, version, binary, man page and environment variable it
found under one `ScanRoot` — and this module works out what changed, applies
it, and writes the `ChangeEvent` rows the admin log and the "changed this
week" feed read.

Three properties matter more than anything else here:

**Idempotent.** Applying the same snapshot twice must be a no-op: no change
events, no re-rendered man pages, no churn. Every comparison below is against
the stored value, never against "did we see this in the request".

**Removal-detecting.** Anything present in the database for this root but
absent from the snapshot is deleted. This is the entire reason the design
ships full snapshots rather than deltas — a delta protocol cannot tell
"unchanged" from "gone".

**Scoped to one root.** Every query that can delete is filtered by
`scan_root`. A snapshot for root A must never remove, nor silently adopt, a
version belonging to root B; a scoping bug here would quietly empty the
catalogue. `apply_snapshot` additionally refuses a snapshot whose declared
root or kind disagrees with the `ScanRoot` it was handed, and refuses a
container version payload arriving on a module root (and vice versa), rather
than trusting the caller to have matched them up.

The whole application runs inside one `transaction.atomic()` block, so a
failure part-way through leaves the database exactly as it was. The one
deliberate exception is man page rendering: a single page that mandoc cannot
render is recorded in `IngestReport.render_failures` and stored with empty
`rendered_html`, because one malformed roff source on shared cluster storage
must not cost the operator an entire root's scan.

# TODO: the single transaction is also the perf ceiling — a full apply holds
# its row locks and one pooled connection for the entire diff, minutes on a
# large root, during which vacuum cannot reclaim anything it churns.
# Accepted at the current cadence (nightly scan timers); revisit — a chunked
# apply behind a staged swap — before scans become frequent.

# NOTE: `clock` is injected rather than calling `timezone.now()` inline so
# that `digest_changed_at` — the one timestamp the *server* originates rather
# than reads out of the payload — can be asserted exactly in tests instead of
# approximately. Every other timestamp written here comes from the
# collector's `scanned_at`, which is already part of the snapshot contract.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from ilifu_catalog.software.categories import resolve_domain
from ilifu_catalog.software.manpages import ManpageRenderResult, render_manpage
from ilifu_catalog.software.models import (
    UNCATEGORISED_DOMAIN_SLUG,
    Binary,
    BinaryDiscoveryMethod,
    CategoryRule,
    ChangeEvent,
    ChangeEventKind,
    Domain,
    EnvVar,
    Library,
    ManPage,
    ManPageDiscoveryMethod,
    Package,
    ScanRoot,
    ScanRootStatus,
    SoftwareKind,
    Version,
)
from ilifu_contracts.snapshot import (
    ManPagePayload,
    PackagePayload,
    SnapshotOpen,
    SnapshotResult,
    VersionPayload,
)

logger = logging.getLogger(__name__)

#: Returns the server's current time. Injected so tests can pin it exactly.
Clock = Callable[[], datetime]

#: Turns raw roff into sanitised HTML. Matches `manpages.render_manpage`,
#: whose extra parameters are all keyword-only with defaults.
ManpageRenderer = Callable[[str], ManpageRenderResult]

_BINARY_DISCOVERY_METHOD: dict[str, str] = {
    SoftwareKind.MODULE: BinaryDiscoveryMethod.MODULE_PATH_WALK,
    SoftwareKind.CONTAINER: BinaryDiscoveryMethod.CONTAINER_PATH_WALK,
}
_MANPAGE_DISCOVERY_METHOD: dict[str, str] = {
    SoftwareKind.MODULE: ManPageDiscoveryMethod.MODULE_MANPATH_WALK,
    SoftwareKind.CONTAINER: ManPageDiscoveryMethod.CONTAINER_MANPATH_WALK,
}

#: `Version` fields copied straight across from the payload, where a `None`
#: on the wire means "empty" in the database. `image_digest` is deliberately
#: absent: a change to it also stamps `digest_changed_at`, so it is handled
#: on its own below. `deffile` is absent for the opposite reason: this
#: group's `None -> ''` coercion is exactly what must not happen to it —
#: `None` means "not collected, keep what is stored", `''` means "collected,
#: the image records none" — so it too is handled on its own.
_COPIED_LOCATION_FIELDS = ('prefix', 'modulefile', 'image_path')

#: How much of a package name `package_slug` keeps verbatim. `Package.slug`
#: holds 200 characters and `Package.name` holds 200, so the readable part
#: has to be capped to leave room for the digest and the kind suffix.
_SLUG_BASE_MAX_LENGTH = 150
_SLUG_DIGEST_LENGTH = 12
#: Stands in for the readable part when a name slugifies to nothing at all
#: (`'++'`, `'--'`), so the slug never starts with a bare separator.
_SLUG_EMPTY_BASE = 'package'


class SnapshotScopeError(Exception):
    """A snapshot was applied to a `ScanRoot` it does not describe.

    Raised before anything is written. Covers a mismatched root path, a
    mismatched kind, and an individual version payload whose module/container
    shape disagrees with the root's kind.
    """


class EmptySnapshotError(Exception):
    """A snapshot reported no packages for a root that currently holds some.

    Raised before any deletion, so a collector that came back empty for a
    reason other than "everything really was removed" cannot silently empty
    the catalogue. See `_SnapshotApplication._refuse_a_total_wipe`.
    """


class UnresolvedManPageError(Exception):
    """A man page reached the diff engine still referencing its roff by digest."""


def _resolved_roff(page: ManPagePayload) -> str:
    """The man page's text, which is always present by the time ingest runs.

    A payload may name its roff by SHA-256 rather than carrying it, so one
    copy can be shared by every version that ships an identical page (see
    `SnapshotBatch.blobs`). That is purely a transport saving, and
    `snapshots.resolve_manpage_blobs` undoes it before anything is staged —
    so nothing from here down deals in references.

    The guard exists because the alternative failure is silent: a `None` roff
    would be stored as an empty `roff_source`, render to an empty page, and
    then compare *equal* on every later scan, so the emptiness would never
    heal. Raising is the only outcome that stays visible.
    """
    if page.roff is None:
        raise UnresolvedManPageError(
            f'man page {page.name!r}({page.section}) reached the diff engine carrying only '
            f'roff_sha256 {page.roff_sha256!r}; blob references must be resolved before staging'
        )
    return page.roff


@dataclass(frozen=True)
class ManPageRenderFailure:
    """One man page that could not be rendered, and why."""

    package: str
    version: str
    manpage: str
    section: int
    error: str


@dataclass(frozen=True)
class IngestReport:
    """What applying a snapshot did.

    `added`/`updated`/`removed` are exactly the number of `ChangeEvent` rows
    written by kind, so the summary the collector gets back and the admin
    change log can never disagree. `render_failures` is extra detail the
    contract's `SnapshotResult` has no room for — it is for the operator, via
    the API layer, not for the collector's own bookkeeping.
    """

    added: int
    updated: int
    removed: int
    render_failures: tuple[ManPageRenderFailure, ...] = ()

    def as_snapshot_result(self) -> SnapshotResult:
        """Narrow this report to the response body the ingest contract defines."""
        return SnapshotResult(added=self.added, updated=self.updated, removed=self.removed)


def package_slug(name: str, kind: str) -> str:
    """Build the globally unique URL slug for the package `name` of `kind`.

    # NOTE: the kind is part of the slug because `Package.source` is
    # single-valued while `Package.slug` is globally unique — the same name
    # available both as a Lua module and as a container is two `Package` rows,
    # which would collide on a bare `slugify(name)`. Encoding the kind is
    # deterministic and needs no collision-resolution pass, unlike "use the
    # bare name unless it is taken", which would make an install's URL depend
    # on the order the roots happened to be scanned in.

    `slugify` is lossy — it lowercases, drops `+`, collapses whitespace — so
    it maps distinct real module names onto one slug (`py-numpy` and
    `Py-NumPy`; `g++` and `g`). That is not a cosmetic clash: `Package.slug`
    is unique, so the second such name raises `IntegrityError` and aborts the
    entire root's ingest, every rescan, until someone renames a module. When
    `slugify` cannot round-trip the name — or the name is too long to fit the
    column alongside the kind — a digest of the *exact* name is folded in, so
    the slug stays deterministic (no dependence on scan order, no
    collision-resolution pass) while distinguishing names `slugify` alone
    cannot.
    """
    base = slugify(name)
    if base == name and len(base) <= _SLUG_BASE_MAX_LENGTH:
        return f'{base}-{kind}'
    # NOTE: two names could still collide if one is literally spelled like
    # another's disambiguated slug (a package actually named
    # `foo-<12 hex digits>` alongside a `Foo` whose digest opens with those
    # same digits). That is a ~2**-48 coincidence that also requires a
    # deliberately adversarial module name, and closing it properly means
    # giving up human-readable slugs entirely — not a trade worth making.
    digest = hashlib.sha256(name.encode('utf-8')).hexdigest()[:_SLUG_DIGEST_LENGTH]
    return f'{base[:_SLUG_BASE_MAX_LENGTH] or _SLUG_EMPTY_BASE}-{digest}-{kind}'


def apply_snapshot(
    *,
    scan_root: ScanRoot,
    declaration: SnapshotOpen,
    packages: Iterable[PackagePayload],
    clock: Clock = timezone.now,
    render: ManpageRenderer = render_manpage,
) -> IngestReport:
    """Diff `packages` against everything `scan_root` currently owns and apply it.

    `declaration` is the `SnapshotOpen` the collector sent; it must describe
    `scan_root` or `SnapshotScopeError` is raised before any write happens.
    """
    _require_declaration_matches_root(scan_root, declaration)
    application = _SnapshotApplication(scan_root, declaration, clock, render)
    with transaction.atomic():
        # Serialise applies per root. Celery is at-least-once, so a worker
        # restart or a redelivered task can run two applies for one root
        # concurrently: both create the same package slug and one dies on the
        # unique constraint, or one's removal pass deletes versions the other
        # just wrote. The second transaction blocks on this row lock until
        # the first commits, then diffs against the applied state — for the
        # duplicate-delivery case, a no-op. One single-row lock taken as the
        # transaction's first statement, so there is no second lock anywhere
        # for it to deadlock against; a captured-queries test pins its
        # presence (the threaded race test the original TODO feared would
        # flake in CI is exactly what this design makes unnecessary).
        ScanRoot.objects.select_for_update().get(pk=scan_root.pk)
        return application.run(packages)


def _require_declaration_matches_root(scan_root: ScanRoot, declaration: SnapshotOpen) -> None:
    if declaration.root != scan_root.path:
        raise SnapshotScopeError(
            f'snapshot declared root {declaration.root!r} but was applied to {scan_root.path!r}'
        )
    if declaration.kind != scan_root.kind:
        raise SnapshotScopeError(
            f'snapshot declared kind {declaration.kind!r} but root {scan_root.path!r} '
            f'is a {scan_root.kind!r} root'
        )


class _SnapshotApplication:
    """One run of the diff engine, holding the state a single snapshot needs.

    Kept as an object rather than a pile of functions purely so the scan
    root, the injected clock and renderer, and the running change counters
    do not have to be threaded through every helper by hand.
    """

    def __init__(
        self,
        scan_root: ScanRoot,
        declaration: SnapshotOpen,
        clock: Clock,
        render: ManpageRenderer,
    ) -> None:
        self.scan_root = scan_root
        self.declaration = declaration
        # Widened from the contract's `Literal['module', 'container']` to
        # plain `str` on purpose: it is compared against, and stored in,
        # `SoftwareKind` values, which mypy cannot see as overlapping with the
        # literal type even though they are the same two strings.
        self.kind: str = declaration.kind
        self.clock = clock
        self.render = render
        self.change_counts: Counter[str] = Counter()
        self.render_failures: list[ManPageRenderFailure] = []
        self.handled_package_ids: set[int] = set()

    # -- entry point -------------------------------------------------------

    def run(self, packages: Iterable[PackagePayload]) -> IngestReport:
        rules = list(CategoryRule.objects.select_related('domain').order_by('priority', 'pattern'))
        uncategorised = Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)

        surviving_version_ids: set[int] = set()
        scanned_item_count = 0
        for package_payload in packages:
            scanned_item_count += len(package_payload.versions)
            surviving_version_ids |= self._apply_package(package_payload, rules, uncategorised)

        self._refuse_a_total_wipe(surviving_version_ids)
        self._remove_absent(surviving_version_ids)
        self._stamp_scan_root(scanned_item_count)

        return IngestReport(
            added=self.change_counts[ChangeEventKind.ADDED],
            updated=self.change_counts[ChangeEventKind.UPDATED],
            removed=self.change_counts[ChangeEventKind.REMOVED],
            render_failures=tuple(self.render_failures),
        )

    # -- packages ----------------------------------------------------------

    def _apply_package(
        self,
        payload: PackagePayload,
        rules: Sequence[CategoryRule],
        uncategorised: Domain,
    ) -> set[int]:
        blurb = payload.blurb or ''
        package = Package.objects.filter(name=payload.name, source=self.kind).first()

        if package is None:
            package = Package.objects.create(
                slug=package_slug(payload.name, self.kind),
                name=payload.name,
                domain=resolve_domain(payload.name, payload.blurb, rules, uncategorised),
                source=self.kind,
                blurb=blurb,
            )
            self._record(ChangeEventKind.ADDED, payload.name)
        elif package.blurb != blurb and self._may_refresh_blurb(package):
            # NOTE: only the blurb is refreshed on an existing package, never
            # the domain. Categorisation is a triage decision an admin may
            # have made by hand (the design's Uncategorised bucket exists for
            # exactly that), and re-running the rules on every scan would
            # silently undo it.
            package.blurb = blurb
            package.save(update_fields=['blurb'])
            self._record(ChangeEventKind.UPDATED, f'{payload.name}: blurb')

        self.handled_package_ids.add(package.pk)

        surviving_version_ids: set[int] = set()
        for version_payload in payload.versions:
            version_id = self._apply_version(package, version_payload)
            if version_id is not None:
                surviving_version_ids.add(version_id)
        return surviving_version_ids

    def _may_refresh_blurb(self, package: Package) -> bool:
        """Whether this snapshot is entitled to overwrite `package`'s blurb.

        A `Package` is catalogue-wide but a blurb is one root's reading of
        one modulefile, so two sources of the same name would otherwise take
        turns rewriting it — an `updated` event on every scan of either root,
        forever, describing no real change. Whoever wrote it first keeps it,
        the same rule `_apply_version` already applies to a version two roots
        both claim. Both cases are covered here: another root providing a
        version of this package, and the same snapshot naming the package in
        two separate payloads.
        """
        if package.pk in self.handled_package_ids:
            return False
        return not package.versions.exclude(scan_root=self.scan_root).exists()

    # -- versions ----------------------------------------------------------

    def _apply_version(self, package: Package, payload: VersionPayload) -> int | None:
        self._require_payload_matches_kind(package, payload)

        existing = Version.objects.filter(
            package=package, version=payload.version, scan_root=self.scan_root
        ).first()
        if existing is not None:
            changes = self._update_version(package, existing, payload)
            if changes:
                self._record(
                    ChangeEventKind.UPDATED,
                    f'{package.name}/{payload.version}: {", ".join(changes)}',
                )
            return existing.pk

        if Version.objects.filter(package=package, version=payload.version).exists():
            # `(package, version)` is unique catalogue-wide, so two roots
            # shipping the same install is a genuine ambiguity. Whoever
            # recorded it first keeps it: adopting it here would let the two
            # roots take turns removing each other's copy on every scan.
            logger.warning(
                'ignoring %s/%s from root %s: already provided by another scan root',
                package.name,
                payload.version,
                self.scan_root.path,
            )
            return None

        created = self._create_version(package, payload)
        self._record(ChangeEventKind.ADDED, f'{package.name}/{payload.version}')
        return created.pk

    def _require_payload_matches_kind(self, package: Package, payload: VersionPayload) -> None:
        payload_is_container = payload.image_path is not None
        root_is_container = self.kind == SoftwareKind.CONTAINER
        if payload_is_container and not root_is_container:
            raise SnapshotScopeError(
                f'container version {package.name}/{payload.version} arrived on the module '
                f'root {self.scan_root.path!r}'
            )
        if not payload_is_container and root_is_container:
            raise SnapshotScopeError(
                f'module version {package.name}/{payload.version} arrived on the container '
                f'root {self.scan_root.path!r}'
            )

    def _create_version(self, package: Package, payload: VersionPayload) -> Version:
        version = Version(
            package=package,
            scan_root=self.scan_root,
            version=payload.version,
            prefix=payload.prefix or '',
            modulefile=payload.modulefile or '',
            image_path=payload.image_path or '',
            image_digest=payload.image_digest or '',
            # Deliberately not `or ''`, unlike the location fields above:
            # None is a value here (never collected), not an absent string.
            deffile=payload.deffile,
            record_type=self.kind,
            binaries_discovered_via=_BINARY_DISCOVERY_METHOD[self.kind],
            manpages_discovered_via=_MANPAGE_DISCOVERY_METHOD[self.kind],
            last_scanned=self.declaration.scanned_at,
        )
        version.save()
        self._sync_children(package, version, payload)
        return version

    def _update_version(
        self, package: Package, version: Version, payload: VersionPayload
    ) -> list[str]:
        changes: list[str] = []

        if any(
            getattr(version, field_name) != (getattr(payload, field_name) or '')
            for field_name in _COPIED_LOCATION_FIELDS
        ):
            for field_name in _COPIED_LOCATION_FIELDS:
                setattr(version, field_name, getattr(payload, field_name) or '')
            changes.append('paths')

        incoming_digest = payload.image_digest or ''
        digest_changed = version.image_digest != incoming_digest
        if digest_changed:
            version.image_digest = incoming_digest
            version.digest_changed_at = self.clock()
            changes.append('image digest')

        # A payload that carries no definition file is not a payload that
        # says there is none: an older collector, or a scan whose inspect
        # failed, sends None, and erasing a stored def file on that would
        # lose it on the first bad night and never recover it — as long as
        # the stored text still describes the image on disk, i.e. the digest
        # is unchanged, so no later scan re-reads it. '' is the different,
        # and deliberate, claim that the image records none. When the digest
        # *did* change in this same update, that guarantee is gone: the
        # stored def file describes a replaced image, so a failed inspect on
        # the new one must clear it rather than keep showing stale text as
        # this image's provenance.
        if payload.deffile is not None and version.deffile != payload.deffile:
            version.deffile = payload.deffile
            changes.append('definition file')
        elif payload.deffile is None and digest_changed and version.deffile is not None:
            version.deffile = None
            changes.append('definition file')

        version.last_scanned = self.declaration.scanned_at
        version.save()

        changes.extend(self._sync_children(package, version, payload))
        return changes

    def _sync_children(
        self, package: Package, version: Version, payload: VersionPayload
    ) -> list[str]:
        """Reconcile a version's env vars, man pages, binaries and libraries.

        Man pages come before binaries because `Binary.has_man` is derived
        from the man page inventory of the same version. Libraries depend on
        none of the others and go last.
        """
        changes: list[str] = []
        if self._sync_env_vars(version, payload):
            changes.append('environment')
        documented_names, manpages_changed = self._sync_manpages(package, version, payload)
        if manpages_changed:
            changes.append('man pages')
        if self._sync_binaries(version, payload, documented_names):
            changes.append('binaries')
        if self._sync_libraries(version, payload):
            changes.append('libraries')
        return changes

    # -- a version's children ---------------------------------------------

    def _sync_env_vars(self, version: Version, payload: VersionPayload) -> bool:
        stored = {(row.key, row.position): row.value for row in version.env_vars.all()}
        incoming = {
            (key, position): value
            for key, values in payload.env.items()
            for position, value in enumerate(values)
        }
        if stored == incoming:
            return False

        # NOTE: env vars, like binaries below, are replaced wholesale rather
        # than three-way merged. A version has a handful of each, the whole
        # ingest is one transaction, and the change log's granularity is the
        # version anyway — so a per-row diff would buy nothing but branches.
        version.env_vars.all().delete()
        EnvVar.objects.bulk_create(
            EnvVar(version=version, key=key, value=value, position=position)
            for (key, position), value in incoming.items()
        )
        return True

    def _sync_manpages(
        self, package: Package, version: Version, payload: VersionPayload
    ) -> tuple[set[str], bool]:
        """Reconcile man pages, returning (documented page names, did anything change).

        Unlike env vars and binaries this *is* a per-page diff: rendering
        shells out to mandoc, so a page whose roff source is byte-identical to
        what is stored keeps its existing HTML and is never re-rendered. That
        is what makes re-applying an unchanged snapshot cheap as well as
        correct.

        # NOTE: the diff is per page but the *writes* are batched into at most
        # three statements — one delete, one insert, one update. That is not a
        # round-trip micro-optimisation. `software_manpage` carries the trigger
        # that refreshes `Package.search_vector` (see the 0004 migration), and
        # that refresh re-aggregates the text of every man page of every
        # version of the package from scratch. Writing pages one at a time made
        # the cost of ingesting a package quadratic in its own man pages —
        # thirty pages meant thirty refreshes, each reading all thirty
        # documents back out of TOAST — on the single hottest path in the
        # system. Batched writes plus the statement-level trigger the migration
        # now installs make it a fixed handful of refreshes per version
        # regardless of page count.
        """
        stored = {(row.name, row.section): row for row in version.manpages.all()}
        incoming = {(page.name, page.section): page for page in payload.manpages}

        removed_keys = stored.keys() - incoming.keys()
        if removed_keys:
            ManPage.objects.filter(pk__in=[stored[key].pk for key in removed_keys]).delete()

        to_create: list[ManPage] = []
        to_update: list[ManPage] = []
        for key, page in incoming.items():
            roff = _resolved_roff(page)
            current = stored.get(key)
            if current is not None and current.roff_source == roff:
                continue
            rendered_html = self._render_manpage(package, version, page, roff)
            if current is None:
                to_create.append(
                    ManPage(
                        version=version,
                        name=page.name,
                        section=page.section,
                        roff_source=roff,
                        rendered_html=rendered_html,
                    )
                )
            else:
                current.roff_source = roff
                current.rendered_html = rendered_html
                to_update.append(current)

        if to_create:
            ManPage.objects.bulk_create(to_create)
        if to_update:
            ManPage.objects.bulk_update(to_update, ['roff_source', 'rendered_html'])

        changed = bool(removed_keys or to_create or to_update)
        return {name for name, _ in incoming}, changed

    def _render_manpage(
        self, package: Package, version: Version, page: ManPagePayload, roff: str
    ) -> str:
        result = self.render(roff)
        if result.error is None:
            return result.html or ''

        logger.warning(
            'could not render man page %s(%d) of %s/%s: %s',
            page.name,
            page.section,
            package.name,
            version.version,
            result.error,
        )
        self.render_failures.append(
            ManPageRenderFailure(
                package=package.name,
                version=version.version,
                manpage=page.name,
                section=page.section,
                error=result.error,
            )
        )
        return ''

    def _sync_binaries(
        self, version: Version, payload: VersionPayload, documented_names: set[str]
    ) -> bool:
        stored = {row.name: (row.path, row.has_man) for row in version.binaries.all()}
        incoming = {
            binary.name: (binary.path, binary.name in documented_names)
            for binary in payload.binaries
        }
        if stored == incoming:
            return False

        version.binaries.all().delete()
        Binary.objects.bulk_create(
            Binary(version=version, name=name, path=path, has_man=has_man)
            for name, (path, has_man) in incoming.items()
        )
        return True

    def _sync_libraries(self, version: Version, payload: VersionPayload) -> bool:
        """Reconcile the R libraries and Python distributions this version installs.

        Keyed on `(ecosystem, name)` and compared as *dicts*, so the
        comparison cannot depend on order. That is the load-bearing choice
        here: the collector builds these by walking a filesystem, and
        `os.scandir` order is not a promise on shared cluster storage. An
        order-sensitive comparison would write an "updated … libraries" change
        event on every scan of an install nobody had touched — on the real
        cluster that is two thousand rows across twenty-five versions, every
        night, burying the events that mean something.

        Replaced wholesale rather than diffed row by row, like env vars and
        binaries above. Unlike man pages there is nothing expensive to
        preserve — no rendering, no mandoc — so a per-row diff would buy only
        branches. A container version compares empty to empty and returns on
        the first line.
        """
        stored = {(row.ecosystem, row.name): row.library_version for row in version.libraries.all()}
        incoming = {
            (library.ecosystem, library.name): library.version for library in payload.libraries
        }
        if stored == incoming:
            return False

        version.libraries.all().delete()
        Library.objects.bulk_create(
            Library(
                version=version, ecosystem=ecosystem, name=name, library_version=library_version
            )
            for (ecosystem, name), library_version in incoming.items()
        )
        return True

    # -- removals ----------------------------------------------------------

    def _refuse_a_total_wipe(self, surviving_version_ids: set[int]) -> None:
        """Refuse a snapshot that would delete everything this root holds.

        Full-snapshot semantics make absence the instruction to remove, and
        that is right — but "the administrator removed it" and "the collector
        found nothing" arrive here as the same empty set, and only the first
        is an answer. Every other check passes for both: the declaration
        names the right root, the batches are well formed, the token is
        scoped. So the wipe is applied and reported as a successful scan.

        The known way to produce the second is upstream in `lmod.py`, whose
        `mpath` filter compares an operator-typed root path against what
        spider reports; a symlinked root matches no entry and the scan yields
        zero packages. That filter now logs when it rejects everything, but a
        log line on a cluster node is not a control — this is.

        Raising rather than logging, and raising *before* `_remove_absent`,
        because the whole point is that nothing is deleted. It sits inside
        `apply_snapshot`'s `transaction.atomic()`, so the scan root's own
        stamping rolls back with it and the root is not left claiming a
        healthy scan it refused.

        The escape hatch for a root genuinely retired is to disable or delete
        it on the admin screen, which cascades — a deliberate act, rather than
        an indistinguishable side effect of an empty upload.
        """
        if surviving_version_ids:
            return
        current_version_count = Version.objects.filter(scan_root=self.scan_root).count()
        if current_version_count == 0:
            return

        raise EmptySnapshotError(
            f'snapshot for root {self.scan_root.path!r} ({self.scan_root.kind}) reported no '
            f'packages, which would remove all {current_version_count} version(s) the root '
            f'currently holds. Refusing to apply it. If the root really is empty now, disable '
            f'or delete it on the admin screen; otherwise check the collector log — a scan root '
            f'registered by a symlinked path makes lmod report every module under a different '
            f'path, and the scan comes back empty.'
        )

    def _remove_absent(self, surviving_version_ids: set[int]) -> None:
        """Delete everything this root owns that the snapshot did not mention.

        Both queries are filtered by `scan_root`, which is the whole of the
        per-root scoping guarantee: another root's versions are never in the
        candidate set, and a package is only deleted once *no* root provides
        a version of it any more.
        """
        stale_versions = list(
            Version.objects.filter(scan_root=self.scan_root)
            .exclude(pk__in=surviving_version_ids)
            .select_related('package')
        )
        emptied_package_ids = set()
        for version in stale_versions:
            self._record(ChangeEventKind.REMOVED, f'{version.package.name}/{version.version}')
            emptied_package_ids.add(version.package_id)
            version.delete()

        for package in Package.objects.filter(pk__in=emptied_package_ids):
            if not package.versions.exists():
                self._record(ChangeEventKind.REMOVED, package.name)
                package.delete()

    # -- bookkeeping -------------------------------------------------------

    def _stamp_scan_root(self, scanned_item_count: int) -> None:
        self.scan_root.last_scanned = self.declaration.scanned_at
        self.scan_root.item_count = scanned_item_count
        self.scan_root.status = ScanRootStatus.HEALTHY
        self.scan_root.save(update_fields=['last_scanned', 'item_count', 'status'])

    def _record(self, kind: str, target_description: str) -> None:
        ChangeEvent.objects.create(
            kind=kind, target_description=target_description, scan_root=self.scan_root
        )
        self.change_counts[kind] += 1
