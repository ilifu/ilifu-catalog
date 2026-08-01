"""Search over the software catalogue: package, blurb, binary name and man page text.

A binary hit is a **first-class result row**, not merely an attribute of a
package — the design's central search rule (see the handoff README,
"Interactions & Behavior"). `search()` therefore returns a single ranked,
heterogeneous list of `PackageHit` and `BinaryHit` objects rather than a
package queryset with binaries nested underneath; selecting a `BinaryHit`
opens the package/version named on it.

Everything here is Postgres-only: `Package.search_vector` and
`Binary.search_vector` (`SearchVectorField`, GIN-indexed, kept fresh by a
database trigger — see the 0004 migration and the `# NOTE:` on
`Package.search_vector` for why a trigger rather than an ingest hook) back the
free-text query; `pg_trgm` backs `check_name_exists`, the request form's
fuzzy "does this already exist?" check.

This module never returns a bare `QuerySet`: every public function returns a
plain, already-evaluated dataclass, so the view layer never has to know a
Postgres-specific field or lookup exists.

**Ranking.** Every hit's `rank` is `SearchRank(search_vector, query)` — which
already favours higher-weighted fields, since `ts_rank`'s default weight
array (D=0.1, C=0.2, B=0.4, A=1.0) is a 5x gap between the lowest and highest
weight — plus two explicit boosts on the *name* field: an exact
case-insensitive match adds `_EXACT_NAME_BOOST`, a prefix match adds
`_PREFIX_NAME_BOOST`. The boosts are what make the guarantee unconditional
rather than "usually true": relying on `ts_rank` alone would leave the
ordering between an exact name match and a heavily-repeated man-page mention
dependent on document length and term frequency, which is not a promise
worth making. `test_should_rank_exact_package_name_match_above_a_manpage_only_mention`
pins this down against a real query.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from django.contrib.postgres.search import SearchQuery, SearchRank, TrigramSimilarity
from django.db.models import (
    Case,
    Count,
    Exists,
    Expression,
    F,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.functions import Lower

from ilifu_catalog.software.models import Binary, Library, ManPage, Package, SoftwareKind

#: `source` filter value meaning "don't filter by source at all".
ALL_SOURCES = 'all'

#: `django.contrib.postgres.search.SearchQuery`'s text search configuration.
_SEARCH_CONFIG = 'english'

#: Added to `rank` when the query is an exact (case-insensitive) match of a
#: name; see the module docstring's "Ranking" section.
_EXACT_NAME_BOOST = 100.0
#: Added when the query is a (case-insensitive) prefix of a name — smaller
#: than `_EXACT_NAME_BOOST` so an exact match anywhere still outranks a
#: prefix match, but large enough to outrank any plausible `SearchRank` score.
_PREFIX_NAME_BOOST = 10.0

#: Matches the design's "Max 14 results" for the catalog screen's left pane.
_DEFAULT_RESULT_LIMIT = 14

#: `pg_trgm`'s own conventional default (`SHOW pg_trgm.similarity_threshold`).
_DEFAULT_SIMILARITY_THRESHOLD = 0.3
_DEFAULT_EXISTENCE_CHECK_LIMIT = 5


@dataclass(frozen=True)
class PackageHit:
    """One package matching a search query."""

    kind: ClassVar[str] = 'package'

    package_id: int
    slug: str
    name: str
    blurb: str
    source: str
    domain_name: str
    version_count: int
    has_man: bool
    rank: float


@dataclass(frozen=True)
class BinaryHit:
    """One binary matching a search query — a first-class result, not a package attribute.

    Carries everything the design's result row needs to render "in
    `<package>/<version>`" and to navigate straight to that package/version
    when selected, without the view layer touching the ORM.
    """

    kind: ClassVar[str] = 'binary'

    binary_id: int
    name: str
    has_man: bool
    package_id: int
    package_slug: str
    package_name: str
    version_id: int
    version: str
    source: str
    rank: float


@dataclass(frozen=True)
class LibraryHit:
    """One R library or Python distribution matching a query — also first-class.

    First-class for exactly the reason a binary is: `numpy` is what someone
    types, and nothing in the catalogue is *named* `numpy` — it lives inside
    `python/3.13.2`. A result list that could not say so would answer "no such
    software" to a question whose answer is `module load python/3.13.2`.

    Carries the owning package and version so the row can render "in
    `python/3.13.2`" and navigate straight there, without the view layer
    touching the ORM.
    """

    kind: ClassVar[str] = 'library'

    library_id: int
    name: str
    ecosystem: str
    library_version: str
    package_id: int
    package_slug: str
    package_name: str
    version_id: int
    version: str
    source: str
    rank: float


#: The heterogeneous result row type `search()` returns, interleaved by rank.
SearchHit = PackageHit | BinaryHit | LibraryHit


@dataclass(frozen=True)
class FacetCounts:
    """How many hits each filter value would produce against the same query.

    Each count is computed with every *other* active filter already applied
    (source when counting `has_man`, `has_man` when counting `module` /
    `container` / `all_sources`) but not the filter the count is itself for —
    the standard faceted-search convention, and what lets a facet UI show
    "module (12) - container (3)" that stays consistent with the currently
    selected filters instead of resetting to unfiltered totals.
    """

    all_sources: int
    module: int
    container: int
    has_man: int


@dataclass(frozen=True)
class SearchResult:
    """The typed result of one `search()` call — never a raw queryset.

    `facets` is `None` when the caller passed `with_facets=False`, rather than
    a tuple of zeros: a caller that does read it then fails loudly instead of
    quietly believing every count is nought.
    """

    query: str
    hits: tuple[SearchHit, ...]
    facets: FacetCounts | None


@dataclass(frozen=True)
class FuzzyMatch:
    """One existing package or binary name similar to a candidate request-form name."""

    kind: str
    name: str
    similarity: float


def search(
    query: str,
    *,
    source: str = ALL_SOURCES,
    has_man_only: bool = False,
    limit: int = _DEFAULT_RESULT_LIMIT,
    with_facets: bool = True,
) -> SearchResult:
    """Search packages, blurbs, binary names and man page text for `query`.

    Empty (or whitespace-only) `query` is browse mode in the design — this
    module only implements search mode, so it returns an empty result rather
    than guessing at "browse by domain" behaviour that belongs to a different
    module.

    `source` is `ALL_SOURCES`, `SoftwareKind.MODULE` or `SoftwareKind.CONTAINER`.
    `has_man_only` restricts to packages that have at least one man page
    somewhere in their versions, and to binaries that themselves have one.

    `with_facets=False` skips the facet counts entirely and leaves
    `SearchResult.facets` as `None`. They are eight unbounded `COUNT(*)`
    queries — one per (facet value x table), none of them carrying the
    `LIMIT` the hit queries do — and the catalog screen's left pane draws no
    facet at all while running this function on every keystroke. Opting out
    is therefore not a micro-optimisation: it is the difference between
    fourteen queries per keystroke and six, with the eight that scale with
    the size of the catalogue being exactly the ones dropped.
    """
    normalized_query = _normalise_query_text(query)
    if not normalized_query:
        empty_facets = FacetCounts(0, 0, 0, 0) if with_facets else None
        return SearchResult(query=query, hits=(), facets=empty_facets)

    # `websearch_to_tsquery` never raises on malformed input (unbalanced
    # quotes, stray operators) — essential for a query built from every
    # keystroke rather than a validated form field.
    tsquery = SearchQuery(normalized_query, config=_SEARCH_CONFIG, search_type='websearch')

    package_hits = _matching_packages(tsquery, normalized_query, source, has_man_only, limit)
    binary_hits = _matching_binaries(tsquery, normalized_query, source, has_man_only, limit)
    library_hits = _matching_libraries(tsquery, normalized_query, source, has_man_only, limit)

    all_hits: list[SearchHit] = [*package_hits, *binary_hits, *library_hits]
    combined = sorted(all_hits, key=lambda hit: (-hit.rank, hit.name))[:limit]

    return SearchResult(
        query=query,
        hits=tuple(combined),
        facets=(
            _facet_counts(tsquery, normalized_query, source, has_man_only) if with_facets else None
        ),
    )


def check_name_exists(
    candidate_name: str,
    *,
    similarity_threshold: float = _DEFAULT_SIMILARITY_THRESHOLD,
    limit: int = _DEFAULT_EXISTENCE_CHECK_LIMIT,
) -> tuple[FuzzyMatch, ...]:
    """Fuzzy, case-insensitive "does this already exist?" check for the request form.

    Compares `candidate_name` against every package and binary name using
    `pg_trgm` trigram similarity (both sides lowercased first — trigram
    similarity itself is case-sensitive), so a near-miss like `Bwa-Meth` vs
    `bwa-meth` is caught, not just an exact match. Returns the closest
    matches first, packages and binaries interleaved by similarity.
    """
    normalized_name = _normalise_query_text(candidate_name)
    if not normalized_name:
        return ()
    lowered_name = normalized_name.lower()

    # TODO: two full-table `TrigramSimilarity` scans (packages, then
    # binaries) per keystroke of `/request/name-check` — `similarity(a, b)`
    # as an annotation cannot use the trigram index the way the `%` operator
    # can, so each query is a sequential scan plus sort. Debounced
    # client-side and small today; if either table grows, pre-filter with
    # the index-served `name__trigram_similar` lookup and rank only the
    # survivors.
    package_matches = (
        Package.objects.annotate(similarity=TrigramSimilarity(Lower('name'), lowered_name))
        .filter(similarity__gte=similarity_threshold)
        .order_by('-similarity')[:limit]
    )
    binary_matches = (
        Binary.objects.annotate(similarity=TrigramSimilarity(Lower('name'), lowered_name))
        .filter(similarity__gte=similarity_threshold)
        .order_by('-similarity')[:limit]
    )

    matches = [
        FuzzyMatch(kind='package', name=package.name, similarity=package.similarity)
        for package in package_matches
    ] + [
        FuzzyMatch(kind='binary', name=binary.name, similarity=binary.similarity)
        for binary in binary_matches
    ]
    matches.sort(key=lambda match: -match.similarity)
    return tuple(matches[:limit])


# -- query normalisation -------------------------------------------------------


def _normalise_query_text(raw_query: str) -> str:
    """Trim `raw_query` and drop NUL bytes, which Postgres text cannot carry.

    Both entry points here take a raw string straight off the wire — the
    catalog screen's search box filters on every keystroke, and the request
    form's live catalogue check does the same — so `?q=%00` is an ordinary
    request, not an attack. psycopg raises `DataError` for a NUL in any bind
    parameter, which would turn that into a 500 rather than an empty result,
    so the character is stripped here rather than defended against at every
    call site.
    """
    return raw_query.replace('\x00', '').strip()


# -- package hits ------------------------------------------------------------


def _name_rank_boost(query_text: str) -> Case:
    """Score a name-based rank boost: exact match highest, prefix match next, else none."""
    return Case(
        When(name__iexact=query_text, then=Value(_EXACT_NAME_BOOST)),
        When(name__istartswith=query_text, then=Value(_PREFIX_NAME_BOOST)),
        default=Value(0.0),
    )


def _rank_expression(tsquery: SearchQuery, query_text: str) -> Expression:
    return _name_rank_boost(query_text) + SearchRank(F('search_vector'), tsquery)


def _annotate_package_has_man(queryset: QuerySet[Package]) -> QuerySet[Package]:
    # NOTE: django-stubs types `.annotate()`'s return as a plain
    # `QuerySet[Package]` — it has no way to carry the annotated `has_man`
    # attribute through this function's declared return type. Every
    # `.filter(has_man=...)` and `package.has_man` read below the call site
    # is therefore a deliberate, narrow `# type: ignore`, not a real type
    # error: `has_man` genuinely exists on every row this queryset yields.
    return queryset.annotate(
        has_man=Exists(ManPage.objects.filter(version__package=OuterRef('pk')))
    )


def _name_or_full_text_match(tsquery: SearchQuery, query_text: str) -> Q:
    """`name` substring match, OR'd with the full-text match.

    Postgres full-text search matches whole lexemes, not substrings —
    `search_vector @@ to_tsquery('blast')` does not match a package named
    `blastn`, because `blastn` stems to its own distinct lexeme. The design
    calls for search-as-you-type substring matching on names ("Search
    filters on input"), so `name__icontains` is OR'd in alongside the
    full-text match, which still covers blurbs and man page text (fields
    `name__icontains` never looks at).
    """
    # TODO: on Postgres `icontains` compiles to `UPPER(name) LIKE UPPER(%s)`,
    # which neither the trigram GIN nor the FTS GIN can serve — so every
    # keystroke pays a sequential scan of packages (and of binaries, which
    # match names the same way). Cheap at today's ~1400 rows; when it stops
    # being cheap, emit `ILIKE` (pg_trgm's `gin_trgm_ops` serves that) rather
    # than dropping the substring promise.
    return Q(search_vector=tsquery) | Q(name__icontains=query_text)


def _matching_packages(
    tsquery: SearchQuery, query_text: str, source: str, has_man_only: bool, limit: int
) -> list[PackageHit]:
    queryset = _annotate_package_has_man(
        Package.objects.filter(_name_or_full_text_match(tsquery, query_text)).select_related(
            'domain'
        )
    ).annotate(
        rank=_rank_expression(tsquery, query_text),
        version_count=Count('versions', distinct=True),
    )
    if source != ALL_SOURCES:
        queryset = queryset.filter(source=source)
    if has_man_only:
        queryset = queryset.filter(has_man=True)  # type: ignore[misc]

    return [
        PackageHit(
            package_id=package.pk,
            slug=package.slug,
            name=package.name,
            blurb=package.blurb,
            source=package.source,
            domain_name=package.domain.name,
            version_count=package.version_count,
            has_man=package.has_man,  # type: ignore[attr-defined]
            rank=package.rank,
        )
        # Sliced on the queryset, not on the materialised list: `search()`
        # keeps at most `limit` hits either way, but slicing afterwards would
        # make a one-character query (the design filters on every keystroke)
        # pull every matching row in the catalogue into Python first.
        for package in queryset.order_by('-rank', 'name')[:limit]
    ]


# -- binary hits --------------------------------------------------------------


def _matching_binaries(
    tsquery: SearchQuery, query_text: str, source: str, has_man_only: bool, limit: int
) -> list[BinaryHit]:
    queryset = Binary.objects.filter(_name_or_full_text_match(tsquery, query_text)).select_related(
        'version', 'version__package'
    )
    queryset = queryset.annotate(rank=_rank_expression(tsquery, query_text))
    if source != ALL_SOURCES:
        queryset = queryset.filter(version__package__source=source)
    if has_man_only:
        queryset = queryset.filter(has_man=True)

    return [
        BinaryHit(
            binary_id=binary.pk,
            name=binary.name,
            has_man=binary.has_man,
            package_id=binary.version.package_id,
            package_slug=binary.version.package.slug,
            package_name=binary.version.package.name,
            version_id=binary.version_id,
            version=binary.version.version,
            source=binary.version.package.source,
            rank=binary.rank,
        )
        # See the identical slice in `_matching_packages`.
        for binary in queryset.order_by('-rank', 'name')[:limit]
    ]


# -- library hits -------------------------------------------------------------


def _matching_libraries(
    tsquery: SearchQuery, query_text: str, source: str, has_man_only: bool, limit: int
) -> list[LibraryHit]:
    if has_man_only:
        # The `has man` chip promises documentation, and a library has no man
        # page of its own — its docs are `?numpy` in a REPL, or a website.
        # Excluding libraries outright is the honest reading. The tempting
        # alternative (does the enclosing *version* have man pages) would let
        # the one filter whose job is guaranteeing documentation return rows
        # that carry none.
        return []

    queryset = Library.objects.filter(_name_or_full_text_match(tsquery, query_text)).select_related(
        'version', 'version__package'
    )
    queryset = queryset.annotate(rank=_rank_expression(tsquery, query_text))
    if source != ALL_SOURCES:
        queryset = queryset.filter(version__package__source=source)

    return [
        LibraryHit(
            library_id=library.pk,
            name=library.name,
            ecosystem=library.ecosystem,
            library_version=library.library_version,
            package_id=library.version.package_id,
            package_slug=library.version.package.slug,
            package_name=library.version.package.name,
            version_id=library.version_id,
            version=library.version.version,
            source=library.version.package.source,
            rank=library.rank,
        )
        # See the identical slice in `_matching_packages`. The `.filter()` is
        # applied here rather than inside the helper so the queryset keeps the
        # `rank` annotation django-stubs cannot carry through a declared
        # `QuerySet[Library]` return type — the same limitation
        # `_annotate_package_has_man` documents.
        for library in queryset.filter(
            pk__in=_newest_library_per_package(queryset).values('pk')
        ).order_by('-rank', 'name')[:limit]
    ]


def _newest_library_per_package(queryset: QuerySet[Library]) -> QuerySet[Library]:
    """One row per `(package, ecosystem, name)`, keeping the newest version.

    A library row exists per *version*, and 19 python versions each install
    `numpy`. Left uncollapsed a common library returns 19 rows that read
    identically and share one rank, so they sort adjacently, fill `limit`,
    and push out the package hits that answer the question better.

    The key is deliberately not `(ecosystem, name)` alone. `numpy` in
    `python` and `numpy` in `python-ml` are two different answers to "where
    do I get numpy", and collapsing across packages would hide one of them —
    whereas `numpy` in nineteen *versions* of `python` is one answer repeated.
    Ecosystem is in the key for the same reason: an R library and a Python
    distribution sharing a name are different software.

    Newest wins because the row is an instruction. It says `in python/3.13.2`
    and someone types `module load python/3.13.2`; naming whichever version
    happened to sort first would send them to an install they have no reason
    to prefer.

    Consumed as a `pk__in` subquery rather than applied directly because
    Postgres requires `DISTINCT ON` to match the leading `ORDER BY`, and the
    outer list has to be ordered by rank instead.
    """
    return queryset.order_by(
        'version__package_id', 'ecosystem', 'name', '-version__sort_key'
    ).distinct('version__package_id', 'ecosystem', 'name')


# -- facets -------------------------------------------------------------------


def _facet_counts(
    tsquery: SearchQuery, query_text: str, source: str, has_man_only: bool
) -> FacetCounts:
    packages = _annotate_package_has_man(
        Package.objects.filter(_name_or_full_text_match(tsquery, query_text))
    )
    binaries = Binary.objects.filter(_name_or_full_text_match(tsquery, query_text))
    libraries = Library.objects.filter(_name_or_full_text_match(tsquery, query_text))

    def package_count(*, filter_source: str | None, filter_has_man: bool) -> int:
        queryset = packages
        if filter_source is not None:
            queryset = queryset.filter(source=filter_source)
        if filter_has_man:
            queryset = queryset.filter(has_man=True)  # type: ignore[misc]
        return queryset.count()

    def binary_count(*, filter_source: str | None, filter_has_man: bool) -> int:
        queryset = binaries
        if filter_source is not None:
            queryset = queryset.filter(version__package__source=filter_source)
        if filter_has_man:
            queryset = queryset.filter(has_man=True)
        return queryset.count()

    def library_count(*, filter_source: str | None, filter_has_man: bool) -> int:
        # Zero whenever the documented filter is on, matching
        # `_matching_libraries`. A facet has to describe the list its filter
        # would actually produce, or it promises results the filter refuses.
        if filter_has_man:
            return 0
        queryset = libraries
        if filter_source is not None:
            queryset = queryset.filter(version__package__source=filter_source)
        # Counted the way `_matching_libraries` collapses, or the facet
        # promises rows the list will not produce — nineteen python versions
        # holding `numpy` would report nineteen results and show one.
        return (
            queryset.order_by()
            .values('version__package_id', 'ecosystem', 'name')
            .distinct()
            .count()
        )

    def total(*, filter_source: str | None, filter_has_man: bool) -> int:
        return (
            package_count(filter_source=filter_source, filter_has_man=filter_has_man)
            + binary_count(filter_source=filter_source, filter_has_man=filter_has_man)
            + library_count(filter_source=filter_source, filter_has_man=filter_has_man)
        )

    active_source = source if source != ALL_SOURCES else None
    return FacetCounts(
        all_sources=total(filter_source=None, filter_has_man=has_man_only),
        module=total(filter_source=SoftwareKind.MODULE, filter_has_man=has_man_only),
        container=total(filter_source=SoftwareKind.CONTAINER, filter_has_man=has_man_only),
        has_man=total(filter_source=active_source, filter_has_man=True),
    )
