"""Domain model for the ilifu Software Catalog.

Software reaches ilifu users two ways — Lua modules and Singularity/Apptainer
containers — and every model here is shaped around that split: a `Package`
has a `source`; a `Version` is either a module install (`prefix` +
`modulefile`) or a container image (`image_path` + `image_digest`), never
both, mirroring the same discriminator `ilifu_contracts.snapshot
.VersionPayload` enforces at the ingest boundary. Enforcing it again here
(`Version.clean`) is deliberate defense in depth: the contract guards the
network boundary, this guards direct ORM use (an admin action, a management
command, a future script) that never passes through ingest at all.

Domains cannot be inferred from a package's name or metadata (an explicit
product decision — see the handoff README and `categories.py`), so
categorisation is data, not code: an editable, prioritised `CategoryRule`
table plus an `Uncategorised` fallback domain.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Any, Self

from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.core.exceptions import ValidationError
from django.db import models

# NOTE: numeric runs in a version string are zero-padded to this width before
# being concatenated back together into `Version.sort_key`, so that a plain
# lexicographic (string) ORDER BY in Postgres matches numeric version
# ordering: `6.10.0` sorts after `6.9.0` once "10" and "9" are both padded to
# the same width ("0000000010" > "0000000009"), which is false for the raw
# strings ("10" < "9" as text once compared character-by-character... in
# fact "10" < "9" only if compared as bare digits without padding). Ten
# digits comfortably covers any version component this catalogue will ever
# see; a component wider than that still compares correctly against another
# equally-overlong component, it just loses the guarantee against
# differently-padded neighbours, which is an acceptable, documented edge case
# for software version numbers.
_NUMERIC_TOKEN_WIDTH = 10
_VERSION_TOKEN_PATTERN = re.compile(r'\d+|\D+')


def version_sort_key(version: str) -> str:
    """Build a natural-sort key so plain lexicographic ordering is numeric.

    Splits `version` into alternating runs of digits and non-digits, zero-
    pads every digit run to `_NUMERIC_TOKEN_WIDTH`, and concatenates the
    tokens back together. The result is never meant to be displayed — only
    compared — which is why `Version.sort_key` is `editable=False` and
    excluded from every serialisation.
    """
    tokens = _VERSION_TOKEN_PATTERN.findall(version)
    return ''.join(
        token.zfill(_NUMERIC_TOKEN_WIDTH) if token.isdigit() else token for token in tokens
    )


class SoftwareKind(models.TextChoices):
    """The two ways software reaches ilifu users."""

    MODULE = 'module', 'Module'
    CONTAINER = 'container', 'Container'


class ScanRootStatus(models.TextChoices):
    HEALTHY = 'healthy', 'Healthy'
    QUEUED = 'queued', 'Queued'
    UNREADABLE = 'unreadable', 'Unreadable'


class CategoryRuleType(models.TextChoices):
    KEYWORD = 'keyword', 'Keyword'
    REGEX = 'regex', 'Regex'


class BinaryDiscoveryMethod(models.TextChoices):
    """How a version's binaries were found, shown verbatim on the provenance tab."""

    MODULE_PATH_WALK = 'module_path_walk', 'prepend_path("PATH", …) → directory walk'
    CONTAINER_PATH_WALK = (
        'container_path_walk',
        "apptainer exec … sh -c 'echo $PATH' → directory walk",
    )


class ManPageDiscoveryMethod(models.TextChoices):
    """How a version's man pages were found, shown verbatim on the provenance tab."""

    MODULE_MANPATH_WALK = 'module_manpath_walk', 'prepend_path("MANPATH", …) → man*/**, roff → HTML'
    CONTAINER_MANPATH_WALK = (
        'container_manpath_walk',
        'MANPATH walk inside image → man*/**, roff → HTML',
    )


class LibraryEcosystem(models.TextChoices):
    """The two library trees the collector reads out of an install prefix.

    The values mirror `ilifu_contracts.snapshot.LibraryPayload.ecosystem`, and
    a test asserts the two agree — so a value added on one side fails in the
    suite rather than arriving as a 422 from a cluster login node.

    The labels are the domain's own words rather than a uniform one: R calls
    them libraries, Python calls them packages, and the detail pane says so.
    """

    R = 'r', 'R libraries'
    PYTHON = 'python', 'Python packages'


class ChangeEventKind(models.TextChoices):
    ADDED = 'added', 'Added'
    UPDATED = 'updated', 'Updated'
    REMOVED = 'removed', 'Removed'


#: slug of the one `Domain` row every package falls back to when no
#: `CategoryRule` matches it. `categories.py` never hardcodes this string —
#: callers look the row up themselves — but it is the one seed migrations and
#: fixtures agree on, so it lives here rather than being duplicated.
UNCATEGORISED_DOMAIN_SLUG = 'uncategorised'

#: The six domains from the design (`(name, slug)`, in display order). The
#: seed data migration is the only place this is consumed at runtime; it is
#: exposed here too so tests don't have to duplicate the list by hand.
#: Seeded by `0003_seed_default_domains`, whose `enumerate` turns this order
#: into `display_order` — so the sequence here is the order the accordion and
#: the admin table show, and `Uncategorised` stays last on purpose.
#:
#: `system` is the design's six plus one. It was not in the handoff; it was
#: added by an admin through the Category mapping panel once a real cluster
#: scan showed how much of the catalogue is toolchain plumbing (`hwloc`,
#: `pmix`, `jemalloc`, `gettext`, …) that belongs in none of the six and made
#: `Uncategorised` unusable as a triage queue. Seeded rather than left to be
#: recreated by hand because `0005`'s rules now point at it.
DEFAULT_DOMAINS: tuple[tuple[str, str], ...] = (
    ('Radio astronomy', 'radio-astronomy'),
    ('system', 'system'),
    ('Bioinformatics', 'bioinformatics'),
    ('Languages & compilers', 'languages-compilers'),
    ('ML & data science', 'ml-data-science'),
    ('Workflow & utilities', 'workflow-utilities'),
    ('Uncategorised', UNCATEGORISED_DOMAIN_SLUG),
)


class Domain(models.Model):
    """One of the six top-level groupings packages are browsed by."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True)
    display_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['display_order', 'name']

    def __str__(self) -> str:
        return self.name


class CategoryRule(models.Model):
    """One row of the editable keyword/regex → domain mapping table.

    The matching logic itself lives in `categories.py`, not here — this
    model only stores the data and validates that a `REGEX` rule's pattern
    actually compiles (`clean`), catching an admin typo at save time rather
    than at the next scan when `categories.resolve_domain` runs it.
    """

    pattern = models.CharField(max_length=200)
    rule_type = models.CharField(
        max_length=10, choices=CategoryRuleType.choices, default=CategoryRuleType.KEYWORD
    )
    domain = models.ForeignKey(Domain, on_delete=models.CASCADE, related_name='rules')
    priority = models.PositiveIntegerField(
        default=100,
        help_text='Lower values are evaluated first; the first matching rule wins.',
    )

    class Meta:
        ordering = ['priority', 'pattern']
        indexes = [models.Index(fields=['priority'])]

    def __str__(self) -> str:
        return f'{self.pattern!r} ({self.rule_type}) → domain #{self.domain_id}'

    def clean(self) -> None:
        if self.rule_type == CategoryRuleType.REGEX:
            try:
                re.compile(self.pattern)
            except re.error as invalid_pattern:
                raise ValidationError(
                    {'pattern': f'not a valid regular expression: {invalid_pattern}'}
                ) from invalid_pattern


class ScanRoot(models.Model):
    """A filesystem root the collector scans: a module tree or a container directory.

    A row's existence is an *authorisation*, not a scan trigger: the collector
    is told its path with `--root` on its own command line and pushes, and
    `api._require_authorized` accepts the upload only if a matching enabled
    row exists in the token's `allowed_roots`. `path` is stored normalised the
    way `str(pathlib.Path)` normalises (`views_admin._normalise_path`), so the
    equality that authorisation depends on cannot be broken by a trailing
    slash.

    `enabled` is a pause, checked wherever ingest can act: all three API
    endpoints (so unticking it halts an upload in flight) and the apply task
    (so it also halts a snapshot accepted moments before the untick). A
    disabled root keeps everything it has and answers the same 403 as a root
    that does not exist. Deleting the row is the retirement that cascades away
    its versions.
    """

    path = models.CharField(max_length=500, unique=True)
    kind = models.CharField(max_length=10, choices=SoftwareKind.choices)
    enabled = models.BooleanField(default=True)
    status = models.CharField(
        max_length=12, choices=ScanRootStatus.choices, default=ScanRootStatus.QUEUED
    )
    last_scanned = models.DateTimeField(null=True, blank=True)
    # NOTE: the raw count of scanned filesystem items (modulefiles or .sif
    # images), matching the admin table's "412 modulefiles" / "96 .sif"
    # column — not a derived package/version count, which the ORM can compute
    # from `versions.count()` whenever it's needed instead of caching it here.
    item_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['kind', 'path']
        indexes = [models.Index(fields=['kind', 'enabled'])]

    def __str__(self) -> str:
        return self.path


class Package(models.Model):
    """A piece of software, installed as one or more versions from one source."""

    slug = models.SlugField(max_length=200, unique=True)
    name = models.CharField(max_length=200)
    domain = models.ForeignKey(Domain, on_delete=models.PROTECT, related_name='packages')
    source = models.CharField(max_length=10, choices=SoftwareKind.choices)
    blurb = models.TextField(blank=True, default='')
    # NOTE: maintained by a Postgres trigger (see the 0004 migration), not by
    # application code — `search.py` only ever reads this column. Ingest
    # writes `Binary`/`ManPage` rows via `bulk_create`, which Django
    # deliberately does not send `post_save` for, so a signal-based approach
    # would silently miss everything indexed through a scan. A trigger fires
    # on the actual SQL statement regardless of how it was issued.
    search_vector = SearchVectorField(editable=False, null=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['domain', 'source']),
            models.Index(fields=['name']),
            GinIndex(fields=['search_vector'], name='pkg_search_vector_gin'),
            # NOTE: the trigram GIN index backing `search.check_name_exists`'s
            # fuzzy lookup (`gin_trgm_ops` on `lower(name)`) is *not* declared
            # here as a `GinIndex(OpClass(Lower('name'), ...))`, and the
            # reason is ordering, not expressiveness. Django 6 emits correct
            # SQL for that form — verified, it produces
            # `USING gin ((LOWER("name")) gin_trgm_ops)` — but a
            # model-declared index is created by `0001_initial`, and
            # `gin_trgm_ops` does not exist until `TrigramExtension()` has
            # run in `0002`. Postgres rejects the index outright
            # (`operator class "gin_trgm_ops" does not exist`). Declaring it
            # here would therefore mean hand-editing a generated migration to
            # hoist the extension, which is the practice that let a stale
            # trigger survive in a dev database once already. The 0004
            # migration creates the index with hand-written SQL instead,
            # after the extension exists.
        ]

    def __str__(self) -> str:
        return self.name


class Version(models.Model):
    """One installed version of a `Package`: either a module or a container.

    `sort_key` is maintained automatically by `save()` from `version` via
    `version_sort_key` — never set it directly. Model-level ordering
    (`-sort_key`) is what makes "newest first" correct: version strings are
    not lexicographically sortable (`6.10.0` sorts *before* `6.9.0` as bare
    text), so ordering by `version` itself would silently misorder the
    version pills the design calls for.
    """

    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name='versions')
    scan_root = models.ForeignKey(ScanRoot, on_delete=models.CASCADE, related_name='versions')

    version = models.CharField(max_length=100)
    # NOTE: `version_sort_key` widens every digit run to
    # `_NUMERIC_TOKEN_WIDTH`, so the key can be several times longer than the
    # string it came from — worst case for a 100-character `version` of
    # alternating digits and separators is 550 characters. This column has to
    # clear that, or a legal `version` aborts the whole snapshot with a
    # `DataError` on a column the caller never even sets.
    sort_key = models.CharField(max_length=1000, editable=False, db_index=True)

    prefix = models.CharField(max_length=500, blank=True, default='')
    modulefile = models.CharField(max_length=500, blank=True, default='')
    image_path = models.CharField(max_length=500, blank=True, default='')
    image_digest = models.CharField(max_length=200, blank=True, default='')
    # NOTE: nullable, which Django discourages on a text field, because here
    # NULL and '' are different claims and the provenance tab says which:
    # NULL means no scan has ever recorded a definition file for this image
    # (an older collector, or an inspect that failed), '' means a scan looked
    # and the image records none. Collapsing them would turn "we don't know"
    # into "there is none", on the one tab whose entire purpose is being true.
    deffile = models.TextField(null=True, blank=True, default=None)

    record_type = models.CharField(max_length=10, choices=SoftwareKind.choices)
    binaries_discovered_via = models.CharField(max_length=32, choices=BinaryDiscoveryMethod.choices)
    manpages_discovered_via = models.CharField(
        max_length=32, choices=ManPageDiscoveryMethod.choices
    )

    last_scanned = models.DateTimeField()
    # Only ever set for container versions, when a rescan finds the image's
    # digest has changed since the last scan; stays null for module versions
    # and for a container version whose digest has never changed.
    digest_changed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['package', '-sort_key']
        constraints = [
            models.UniqueConstraint(fields=['package', 'version'], name='unique_package_version'),
        ]
        indexes = [models.Index(fields=['package', 'sort_key'])]

    def __str__(self) -> str:
        return f'{self.package_id}/{self.version}'

    def clean(self) -> None:
        is_module = bool(self.prefix) and bool(self.modulefile)
        is_container = bool(self.image_path) and bool(self.image_digest)
        module_field_set = bool(self.prefix) or bool(self.modulefile)
        container_field_set = bool(self.image_path) or bool(self.image_digest)

        if (is_module and container_field_set) or (is_container and module_field_set):
            raise ValidationError(
                'a version must set exactly one of {prefix, modulefile} (module) or '
                '{image_path, image_digest} (container), not both'
            )
        if not is_module and not is_container:
            raise ValidationError(
                'a version must set exactly one of {prefix, modulefile} (module) or '
                '{image_path, image_digest} (container); got neither, or a partial set'
            )
        if self.deffile is not None and not is_container:
            raise ValidationError(
                'a definition file belongs to a container version; a module version '
                'must leave it unset'
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.sort_key = version_sort_key(self.version)
        super().save(*args, **kwargs)


class Binary(models.Model):
    """An executable a `Version` puts on `PATH`."""

    version = models.ForeignKey(Version, on_delete=models.CASCADE, related_name='binaries')
    name = models.CharField(max_length=200)
    path = models.CharField(max_length=500)
    has_man = models.BooleanField(default=False)
    # NOTE: same trigger-maintained approach as `Package.search_vector` — see
    # the note there. This one only ever depends on `name`, its own row, so
    # the 0004 migration wires it up with Postgres' built-in
    # `tsvector_update_trigger` rather than a bespoke function.
    search_vector = SearchVectorField(editable=False, null=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['version', 'name'], name='unique_version_binary'),
        ]
        indexes = [
            models.Index(fields=['name']),
            GinIndex(fields=['search_vector'], name='bin_search_vector_gin'),
            # See the identical `# NOTE:` on `Package.Meta.indexes` — the
            # trigram index on `lower(name)` is created by hand-written SQL
            # in the 0004 migration instead of `GinIndex(OpClass(...))`.
        ]

    def __str__(self) -> str:
        return self.name


class Library(models.Model):
    """One R library or Python distribution installed inside a `Version`'s prefix.

    `Library`, not `Package`, even though Python's own word is "package":
    `Package` is this catalogue's top-level entity, and a `numpy` inside
    `python/3.13.2` is not one of those — it has no domain, no slug, and no
    versions of its own in the catalogue's sense. `library_version` rather
    than `version` for the mirror-image reason: `version` is the FK to the
    enclosing `Version`, matching `Binary` and `ManPage`.
    """

    version = models.ForeignKey(Version, on_delete=models.CASCADE, related_name='libraries')
    ecosystem = models.CharField(max_length=10, choices=LibraryEcosystem.choices)
    name = models.CharField(max_length=200)
    library_version = models.CharField(max_length=100)
    # NOTE: trigger-maintained, same as `Binary.search_vector` and for the
    # same reason — ingest writes these with `bulk_create`, for which Django
    # sends no `post_save`. It depends on `name` alone, its own row, so the
    # 0004 migration uses Postgres' built-in `tsvector_update_trigger` rather
    # than the statement-level machinery `Package.search_vector` needs.
    search_vector = SearchVectorField(editable=False, null=True)

    class Meta:
        ordering = ['ecosystem', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['version', 'ecosystem', 'name'], name='unique_version_library'
            ),
        ]
        indexes = [
            models.Index(fields=['name']),
            GinIndex(fields=['search_vector'], name='lib_search_vector_gin'),
            # See the identical `# NOTE:` on `Package.Meta.indexes` — the
            # trigram index on `lower(name)` is created by hand-written SQL
            # in the 0004 migration instead of `GinIndex(OpClass(...))`.
        ]

    def __str__(self) -> str:
        return f'{self.name} {self.library_version}'


class ManPage(models.Model):
    """A single man page belonging to a `Version`, stored as raw roff.

    `rendered_html` is populated by `manpages.render_manpage` at index time,
    never at ingest — the collector ships `roff_source` only, so a sanitiser
    fix can re-render every man page without a rescan.
    """

    version = models.ForeignKey(Version, on_delete=models.CASCADE, related_name='manpages')
    name = models.CharField(max_length=200)
    section = models.PositiveSmallIntegerField()
    roff_source = models.TextField()
    rendered_html = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name', 'section']
        constraints = [
            models.UniqueConstraint(
                fields=['version', 'name', 'section'], name='unique_version_manpage'
            ),
            models.CheckConstraint(
                condition=models.Q(section__gte=1) & models.Q(section__lte=9),
                name='manpage_section_between_1_and_9',
            ),
        ]
        indexes = [models.Index(fields=['name'])]

    def __str__(self) -> str:
        return f'{self.name}({self.section})'


class EnvVar(models.Model):
    """One entry of a `Version`'s environment.

    `prepend_path("PATH"|"MANPATH", …)` is multi-valued, so a variable such
    as `PATH` has several `EnvVar` rows sharing a `key`, ordered by
    `position` (the order the collector found them prepended in) — the same
    shape `ilifu_contracts.snapshot.VersionPayload.env` uses on the wire.
    """

    version = models.ForeignKey(Version, on_delete=models.CASCADE, related_name='env_vars')
    key = models.CharField(max_length=100)
    value = models.CharField(max_length=1000)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['key', 'position']
        constraints = [
            models.UniqueConstraint(
                fields=['version', 'key', 'position'], name='unique_version_env_position'
            ),
        ]
        indexes = [models.Index(fields=['version', 'key'])]

    def __str__(self) -> str:
        return f'{self.key}={self.value}'


class ChangeEvent(models.Model):
    """One entry of the admin change log: something added, updated or removed by a scan."""

    kind = models.CharField(max_length=10, choices=ChangeEventKind.choices)
    target_description = models.CharField(max_length=300)
    scan_root = models.ForeignKey(ScanRoot, on_delete=models.CASCADE, related_name='change_events')
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['scan_root', '-timestamp']),
            models.Index(fields=['kind']),
        ]

    def __str__(self) -> str:
        return f'{self.kind}: {self.target_description}'


def hash_token(raw_token: str) -> str:
    """Hash a bearer token for storage. Never store or log `raw_token` itself."""
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


class CollectorToken(models.Model):
    """A long-lived bearer token the collector authenticates ingest requests with.

    Only `token_hash` is ever persisted — the plaintext exists for the one
    moment `issue()` returns it to the caller and is never written down
    anywhere after that.
    """

    name = models.CharField(max_length=100, unique=True)
    token_hash = models.CharField(max_length=64, unique=True)
    allowed_roots = models.ManyToManyField(ScanRoot, related_name='collector_tokens', blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self) -> str:
        return self.name

    def matches(self, raw_token: str) -> bool:
        """Constant-time comparison against the stored hash."""
        return hmac.compare_digest(self.token_hash, hash_token(raw_token))

    @classmethod
    def issue(cls, *, name: str) -> tuple[Self, str]:
        """Create a token, returning `(row, raw_token)`. `raw_token` is shown once."""
        raw_token = secrets.token_urlsafe(32)
        token = cls.objects.create(name=name, token_hash=hash_token(raw_token))
        return token, raw_token
