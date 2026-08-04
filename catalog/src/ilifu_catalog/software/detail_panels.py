"""Data assembly for the catalog screen's four tab panels — M4 of the handoff.

`views_catalog` owns the detail pane's header, its tab bar and all URL
building; this module owns what sits *below* the tab bar. The split is
deliberate: the panels are the only part of the screen that reads a
version's inventory (binaries, man pages, environment) and its provenance,
and that is the part with an N+1 waiting in it.

## One tab, one build

`build_panel` returns exactly one panel object — the tab that is being
rendered — rather than a container holding all four. Nothing else in the
codebase then has to remember to make the other three lazy: a tab that is
not on screen issues no queries because its builder is never called.

Query cost, asserted in `tests/test_detail_panels.py` against a version with
one binary and a version with twenty:

| tab | queries |
|---|---|
| man pages | 2 — the page index, then the selected page's stored HTML |
| binaries | 0 — reuses the list `views_catalog` already fetched |
| libraries | 1 — every `Library` row for the version, grouped in Python |
| environment | 1 — every `EnvVar` row for the version, grouped in Python |
| provenance | 0 — every field is on the `Version` row itself |

The man reader deliberately does not fetch `rendered_html` for the whole
index: a version with thirty pages would drag thirty rendered documents out
of the database to display one. Two small queries beat one large one here.

## Provenance is a promise

The provenance tab exists to let a user verify the record themselves, so
every value on it is read from the stored row — `Version.modulefile`,
`Version.image_digest`, the `*_discovered_via` labels the collector chose,
and for a container the definition file block, whose three states are
`Version.deffile`'s three values verbatim (see `DefinitionFile`).
The same rule governs the environment tab: variables come from the `EnvVar`
rows ingest wrote, never from a plausible-looking f-string. A container's
`SIF` row is the one synthesised entry and it is still a stored value
(`Version.image_path`), not a guess.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode

from django.urls import reverse
from django.utils.timesince import timesince

from ilifu_catalog.software.models import (
    Binary,
    LibraryEcosystem,
    ManPage,
    Package,
    SoftwareKind,
    Version,
)
from ilifu_catalog.support import support_email

if TYPE_CHECKING:  # pragma: no cover - import cycle broken at runtime
    from ilifu_catalog.software.views_catalog import Link

#: Builds the `Link` for selecting one man page by name. Supplied by
#: `views_catalog`, which owns every URL on this screen — passing the builder
#: in rather than importing it keeps URL construction in one module and keeps
#: this one free of screen state.
ManLinkBuilder = Callable[[str], 'Link']

#: The tab keys. `views_catalog.TABS` is the authority on which tabs the
#: screen offers; a test asserts these two agree, so a tab added there fails
#: loudly here instead of rendering a blank panel.
TAB_MAN: Final[str] = 'man'
TAB_BINARIES: Final[str] = 'bin'
TAB_LIBRARIES: Final[str] = 'libs'
TAB_ENVIRONMENT: Final[str] = 'env'
TAB_PROVENANCE: Final[str] = 'prov'
PANEL_TABS: Final[frozenset[str]] = frozenset(
    {TAB_MAN, TAB_BINARIES, TAB_LIBRARIES, TAB_ENVIRONMENT, TAB_PROVENANCE}
)

#: The design's sbatch block, verbatim: `--job-name` on its own line, the
#: other three directives sharing the next one.
_SBATCH_RESOURCES: Final[str] = '#SBATCH --cpus-per-task=8 --mem=32G --time=04:00:00'

#: Environment variables the handoff names, in the order it names them. Any
#: further variable the scan recorded follows, in stored (alphabetical) order
#: — the list decides *ordering*, never *existence*.
_MODULE_VARIABLE_ORDER: Final[tuple[str, ...]] = ('PATH', 'MANPATH', 'LD_LIBRARY_PATH')
_CONTAINER_VARIABLE_ORDER: Final[tuple[str, ...]] = ('PATH', 'MANPATH', 'BINDS')

#: Inside a container, `PATH` and `MANPATH` are the image's, not the host's,
#: and the design labels them so.
_IN_CONTAINER_LABELS: Final[dict[str, str]] = {
    'PATH': 'PATH (in container)',
    'MANPATH': 'MANPATH (in container)',
}

_RECORD_TYPE_LABELS: Final[dict[str, str]] = {
    SoftwareKind.MODULE: 'lua module',
    SoftwareKind.CONTAINER: 'singularity container',
}

#: Characters allowed to survive into the `filename=` of the raw-roff
#: response. Man page names come off cluster storage, so they are untrusted
#: input to a header value.
_SAFE_FILENAME_CHARS: Final[re.Pattern[str]] = re.compile(r'[^A-Za-z0-9._-]+')

_TAGS: Final[re.Pattern[str]] = re.compile(r'<[^>]*>')
_WHITESPACE: Final[re.Pattern[str]] = re.compile(r'\s+')

#: Elements that never open a nesting level, so the section scanner must not
#: count them. nh3's default allowlist permits several of these.
_VOID_ELEMENTS: Final[frozenset[str]] = frozenset(
    {
        'area',
        'base',
        'br',
        'col',
        'embed',
        'hr',
        'img',
        'input',
        'link',
        'meta',
        'source',
        'track',
        'wbr',
    }
)

#: Man page section headings the design styles individually, mapped to the
#: BEM modifier `tabs/_man.html` puts on the section. Anything else — EXIT
#: STATUS, FILES, BUGS — renders with the prose treatment.
_SECTION_MODIFIERS: Final[dict[str, str]] = {
    'NAME': 'name',
    'SYNOPSIS': 'synopsis',
    'DESCRIPTION': 'description',
    'OPTIONS': 'options',
    'SEE ALSO': 'see-also',
}
_OTHER_SECTION: Final[str] = 'other'

_NO_MAN_PAGES: Final[str] = "No man pages found on this version's MANPATH."
_NO_MANUAL: Final[str] = 'no manual available'
_NOT_RENDERED: Final[str] = (
    'This page is stored but has no rendered HTML yet. The raw roff source is '
    'available from the link above.'
)
_NO_VARIABLES: Final[str] = 'This version’s scan recorded no environment variables.'
_BINARIES_INTRO: Final[str] = (
    "Executables found on this version's PATH. Names in the accent colour have a man page."
)
_LIBRARIES_INTRO: Final[str] = (
    "Libraries installed alongside this version, read from the install prefix's own metadata."
)
_NO_LIBRARIES: Final[str] = (
    'This version’s scan found no R library or Python site-packages tree in its prefix.'
)
_PROVENANCE_INTRO: Final[str] = 'Where this record came from, so you can verify it yourself.'
_NO_DEFFILE_RECORDED: Final[str] = 'No definition file is recorded in this image.'
_DEFFILE_NOT_COLLECTED: Final[str] = (
    'This image’s definition file has not been collected — the image has not been '
    'rescanned since the collector began reading definition files, or the last scan '
    'could not read it.'
)


# --------------------------------------------------------------------------
# panel shapes
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ManEntry:
    """One row of the 190px man page list."""

    name: str
    label: str
    selected: bool
    link: Link


@dataclass(frozen=True)
class ManSection:
    """One `NAME` / `SYNOPSIS` / … block of a rendered man page.

    `body_html` is a slice of `ManPage.rendered_html` and is rendered
    unescaped — see `split_man_sections` for why that is sound.
    """

    heading: str
    modifier: str
    body_html: str


@dataclass(frozen=True)
class ManPanel:
    entries: tuple[ManEntry, ...]
    empty_note: str
    meta_line: str
    sections: tuple[ManSection, ...]
    raw_roff_url: str
    unrendered_note: str


@dataclass(frozen=True)
class BinaryRow:
    name: str
    path: str
    man_label: str
    documented: bool


@dataclass(frozen=True)
class BinariesPanel:
    intro: str
    rows: tuple[BinaryRow, ...]


@dataclass(frozen=True)
class LibraryRow:
    name: str
    version: str


@dataclass(frozen=True)
class LibraryGroup:
    """One ecosystem's libraries, under its own heading.

    Grouped so each heading can use the domain's own word — R calls them
    libraries, Python calls them packages — rather than one neutral term that
    is wrong for both.
    """

    heading: str
    rows: tuple[LibraryRow, ...]


@dataclass(frozen=True)
class LibrariesPanel:
    intro: str
    groups: tuple[LibraryGroup, ...]
    empty_note: str


@dataclass(frozen=True)
class EnvRow:
    key: str
    value: str


@dataclass(frozen=True)
class EnvironmentPanel:
    interactive_command: str
    sbatch_snippet: str
    variables: tuple[EnvRow, ...]
    variables_note: str


@dataclass(frozen=True)
class ProvenanceRow:
    key: str
    value: str


# NOTE: a deviation from the handoff, whose provenance tab (README §1, "Tab:
# provenance") is key/value rows and the report line only. A definition file
# is not a key/value — it is the build recipe, and it is the strongest
# provenance a container version has. Flagged for design sign-off, like the
# fifth tab in `views_catalog.TABS`.
@dataclass(frozen=True)
class DefinitionFile:
    """The image's `apptainer inspect --deffile` output, or why there is none.

    Exactly one of `text` and `note` is non-empty — the same "nothing to
    show, and here is which kind of nothing" shape as `LibrariesPanel`'s
    `empty_note` and `EnvironmentPanel`'s `variables_note`. The two notes
    this distinguishes are the stored column's `''` and `NULL`, and the
    distinction is the point: "the image records none" is a finding, "nothing
    has been collected" is an admission, and a provenance tab that renders
    them alike claims the first when it only knows the second.
    """

    text: str
    note: str


@dataclass(frozen=True)
class ProvenancePanel:
    intro: str
    rows: tuple[ProvenanceRow, ...]
    #: None for a module version — it has no image to inspect, so it gets no
    #: block at all rather than an empty one explaining an absence nobody
    #: expected.
    definition: DefinitionFile | None
    report_url: str


#: What `build_panel` returns. The template renders exactly one branch, so
#: only that branch's attributes are ever touched.
TabPanel = ManPanel | BinariesPanel | LibrariesPanel | EnvironmentPanel | ProvenancePanel


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------


def build_panel(
    *,
    package: Package,
    version: Version,
    binaries: Sequence[Binary],
    tab: str,
    selected_man: str,
    man_link: ManLinkBuilder,
) -> TabPanel:
    """Assemble the one panel `tab` names.

    `binaries` is passed in already fetched because `views_catalog` needs the
    same list to build the load line: refetching it here would double the
    cost of every detail render for no gain.
    """
    if tab == TAB_MAN:
        return _man_panel(package, version, selected_man, man_link)
    if tab == TAB_BINARIES:
        return _binaries_panel(version, binaries)
    if tab == TAB_LIBRARIES:
        return _libraries_panel(version)
    if tab == TAB_ENVIRONMENT:
        return _environment_panel(package, version, binaries)
    if tab == TAB_PROVENANCE:
        return _provenance_panel(package, version)
    raise ValueError(f'unknown tab {tab!r}; expected one of {sorted(PANEL_TABS)}')


def raw_roff_filename(manpage_name: str, section: int) -> str:
    """A safe `name.section` filename for the raw-roff `Content-Disposition`.

    The name is read off cluster storage, so it is untrusted: everything
    outside `[A-Za-z0-9._-]` is dropped rather than quoted, and a name that
    survives as nothing at all falls back to a constant.
    """
    stem = _SAFE_FILENAME_CHARS.sub('', manpage_name) or 'manpage'
    return f'{stem}.{section}'


# --------------------------------------------------------------------------
# man pages
# --------------------------------------------------------------------------


def _man_panel(
    package: Package, version: Version, selected_man: str, man_link: ManLinkBuilder
) -> ManPanel:
    index = list(version.manpages.values('pk', 'name', 'section'))
    selected = next((row for row in index if row['name'] == selected_man), None)
    # TODO: the screen's `man` URL parameter carries a page NAME (M3's state
    # contract), but `ManPage` is unique on (version, name, section) — so a
    # version carrying both `printf(1)` and `printf(3)` has two rows one link
    # cannot tell apart, and only the lower-numbered section is reachable.
    # Marking selected by primary key rather than by name at least keeps the
    # index from claiming to show a page the reader is not showing; making
    # the second page reachable needs the section in the URL, which is a
    # change to state parsing this module does not own.
    entries = tuple(
        ManEntry(
            name=str(row['name']),
            label=f'{row["name"]}({row["section"]})',
            selected=selected is not None and row['pk'] == selected['pk'],
            link=man_link(str(row['name'])),
        )
        for row in index
    )
    if selected is None:
        return ManPanel(
            entries=entries,
            empty_note='' if entries else _NO_MAN_PAGES,
            meta_line=_NO_MANUAL,
            sections=(),
            raw_roff_url='',
            unrendered_note='',
        )

    rendered_html = (
        ManPage.objects.filter(pk=selected['pk']).values_list('rendered_html', flat=True).first()
        or ''
    )
    sections = split_man_sections(rendered_html)
    return ManPanel(
        entries=entries,
        empty_note='',
        meta_line=(
            f'{str(selected["name"]).upper()}({selected["section"]}) · rendered from roff · '
            f'{package.name}/{version.version}'
        ),
        sections=sections,
        raw_roff_url=reverse('manpage_raw', args=[selected['pk']]),
        unrendered_note='' if sections else _NOT_RENDERED,
    )


def split_man_sections(rendered_html: str) -> tuple[ManSection, ...]:
    """Split stored man page HTML into the design's per-section blocks.

    ## Why splitting is needed at all

    The design gives each section its own typography — NAME and SYNOPSIS in
    the mono face, DESCRIPTION in the sans one, OPTIONS as flag/description
    pairs, SEE ALSO in the accent colour. `nh3` strips mandoc's own classes
    and ids (see `manpages.py`), so what reaches the database is a flat run
    of `<h1>` headings and their siblings with nothing to hang a selector on.
    CSS cannot select "the paragraphs following the heading whose text is
    DESCRIPTION", so the split happens here.

    ## Why the slices are safe to render unescaped

    Nothing is re-serialised: each body is a *substring* of the stored,
    already-sanitised HTML, cut at element boundaries the parser found. A
    section runs from just after its `</h1>` to the start of the next `<h1>`
    at the same nesting depth, or to the tag that closes the element the
    headings live in. Both cut points sit between siblings, so a slice is
    always balanced and can never begin or end inside a tag or an attribute.
    Text stays exactly as `nh3` escaped it — a page whose prose mentions
    `&lt;h1&gt;` is text to the parser, not a heading, and stays text.

    A document with no headings at all is returned whole as a single
    unlabelled section rather than dropped: showing what was stored beats
    showing nothing.
    """
    if not rendered_html.strip():
        return ()

    scanner = _ManSectionScanner(rendered_html)
    scanner.feed(rendered_html)
    scanner.close()
    if not scanner.sections:
        return (ManSection(heading='', modifier=_OTHER_SECTION, body_html=rendered_html),)

    return tuple(
        ManSection(
            heading=heading,
            modifier=_SECTION_MODIFIERS.get(heading, _OTHER_SECTION),
            body_html=rendered_html[body_start:body_end],
        )
        for heading, body_start, body_end in scanner.sections
    )


class _ManSectionScanner(HTMLParser):
    """Records where each top-level `<h1>` section of a man page begins and ends.

    Depth-aware rather than regex-based so that a `<div>` or `<pre>` block
    *inside* a section cannot be mistaken for the end of it, and so the last
    section stops at the wrapper mandoc puts around the page instead of
    swallowing its closing tag and the footer table after it.
    """

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self._source = source
        self._line_starts = [0] + [index + 1 for index, char in enumerate(source) if char == '\n']
        #: `(heading text, body start offset, body end offset)`, in document order.
        self.sections: list[tuple[str, int, int]] = []
        self._depth = 0
        self._heading_start: int | None = None
        self._heading_depth = 0
        #: `(heading text, body start offset)` of the section still being read.
        self._open: tuple[str, int] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'h1' and self._heading_start is None:
            offset = self._offset()
            self._close_open_section(offset)
            self._heading_depth = self._depth
            self._heading_start = offset + len(self.get_starttag_text() or '')
        if tag not in _VOID_ELEMENTS:
            self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_ELEMENTS:
            return
        offset = self._offset()
        self._depth -= 1
        if tag == 'h1' and self._heading_start is not None:
            heading = _heading_text(self._source[self._heading_start : offset])
            self._heading_start = None
            self._open = (heading, self._source.index('>', offset) + 1)
        elif self._open is not None and self._depth < self._heading_depth:
            self._close_open_section(offset)

    def close(self) -> None:
        super().close()
        self._close_open_section(len(self._source))

    def _close_open_section(self, body_end: int) -> None:
        if self._open is None:
            return
        heading, body_start = self._open
        self.sections.append((heading, body_start, body_end))
        self._open = None

    def _offset(self) -> int:
        """The absolute offset of the tag currently being handled."""
        line, column = self.getpos()
        return self._line_starts[line - 1] + column


def _heading_text(heading_html: str) -> str:
    """`<a href="#SEE_ALSO">SEE\n  ALSO</a>` -> `SEE ALSO`."""
    return _WHITESPACE.sub(' ', unescape(_TAGS.sub('', heading_html))).strip().upper()


# --------------------------------------------------------------------------
# binaries
# --------------------------------------------------------------------------


def _binaries_panel(version: Version, binaries: Sequence[Binary]) -> BinariesPanel:
    is_container = version.record_type == SoftwareKind.CONTAINER
    return BinariesPanel(
        intro=_BINARIES_INTRO,
        rows=tuple(
            BinaryRow(
                name=binary.name,
                # A container's binary lives inside the image, so the stored
                # path alone would not tell anyone how to reach it: the row
                # names the .sif and then the path within it, which together
                # are the whole answer.
                path=f'{version.image_path} → {binary.path}' if is_container else binary.path,
                man_label='yes' if binary.has_man else '—',
                documented=binary.has_man,
            )
            for binary in binaries
        ),
    )


# --------------------------------------------------------------------------
# libraries
# --------------------------------------------------------------------------


def _libraries_panel(version: Version) -> LibrariesPanel:
    """The R libraries and Python distributions installed in this version's prefix.

    One query, grouped in Python — the same shape as `_environment_panel`,
    and for the same reason: a `GROUP BY` per ecosystem would be two queries
    to sort a list the database has already handed over in order.

    `Library.Meta.ordering` is `['ecosystem', 'name']`, so the rows arrive
    grouped and alphabetised and this only has to split them.
    """
    rows_by_ecosystem: dict[str, list[LibraryRow]] = {}
    for ecosystem, name, library_version in version.libraries.values_list(
        'ecosystem', 'name', 'library_version'
    ):
        rows_by_ecosystem.setdefault(ecosystem, []).append(
            LibraryRow(name=name, version=library_version)
        )

    groups = tuple(
        LibraryGroup(
            heading=f'{LibraryEcosystem(ecosystem).label} ({len(rows)})',
            rows=tuple(rows),
        )
        for ecosystem, rows in rows_by_ecosystem.items()
    )
    return LibrariesPanel(
        intro=_LIBRARIES_INTRO,
        groups=groups,
        # "Nothing is installed" and "nothing was recorded" are different
        # claims, and only the second is ours to make — the same rule
        # `_NO_VARIABLES` follows. A container version has no prefix scanned
        # for libraries at all, so saying otherwise would be a guess.
        empty_note='' if groups else _NO_LIBRARIES,
    )


# --------------------------------------------------------------------------
# environment
# --------------------------------------------------------------------------


def _environment_panel(
    package: Package, version: Version, binaries: Sequence[Binary]
) -> EnvironmentPanel:
    is_container = version.record_type == SoftwareKind.CONTAINER
    # The same fallback `views_catalog._load_line` uses: a version with no
    # indexed binaries still needs a runnable-looking line, and the package
    # name is the best guess available.
    primary_binary = binaries[0].name if binaries else package.name
    variables = _environment_variables(version, is_container=is_container)

    return EnvironmentPanel(
        interactive_command=(
            f'singularity exec {version.image_path} {primary_binary}'
            if is_container
            else f'module load {package.name}/{version.version} && {primary_binary}'
        ),
        sbatch_snippet=_sbatch_snippet(package, version, primary_binary, is_container=is_container),
        variables=variables,
        variables_note='' if variables else _NO_VARIABLES,
    )


def _sbatch_snippet(
    package: Package, version: Version, primary_binary: str, *, is_container: bool
) -> str:
    launch = (
        f'srun singularity exec {version.image_path} \\\n  {primary_binary} [args]'
        if is_container
        else f'module load {package.name}/{version.version}\nsrun {primary_binary} [args]'
    )
    return f'#!/bin/bash\n#SBATCH --job-name={package.name}\n{_SBATCH_RESOURCES}\n\n{launch}'


def _environment_variables(version: Version, *, is_container: bool) -> tuple[EnvRow, ...]:
    """Every variable the scan recorded, in the order the design names them.

    `EnvVar` is one row per prepended path entry (`Meta.ordering` is
    `['key', 'position']`), so a multi-valued variable is rejoined here with
    the separator a shell would have used. Nothing is added that ingest did
    not store — a module whose modulefile never set `LD_LIBRARY_PATH` simply
    has no such row.
    """
    grouped: dict[str, list[str]] = {}
    for key, value in version.env_vars.values_list('key', 'value'):
        grouped.setdefault(key, []).append(value)

    preferred = _CONTAINER_VARIABLE_ORDER if is_container else _MODULE_VARIABLE_ORDER
    ordered_keys = [key for key in preferred if key in grouped]
    ordered_keys += [key for key in grouped if key not in preferred]

    rows = [
        EnvRow(
            key=_IN_CONTAINER_LABELS.get(key, key) if is_container else key,
            value=':'.join(grouped[key]),
        )
        for key in ordered_keys
    ]
    if is_container and version.image_path:
        # Not a fabrication: the image path is a stored column, and it is the
        # one piece of a container's environment that is not an `EnvVar` row.
        rows.insert(0, EnvRow(key='SIF', value=version.image_path))
    return tuple(rows)


# --------------------------------------------------------------------------
# provenance
# --------------------------------------------------------------------------


def _provenance_panel(package: Package, version: Version) -> ProvenancePanel:
    scanned = f'{timesince(version.last_scanned)} ago'
    if version.record_type == SoftwareKind.CONTAINER:
        if version.digest_changed_at is not None:
            scanned += f' (digest changed {timesince(version.digest_changed_at)} ago)'
        located: tuple[tuple[str, str], ...] = (
            ('image', version.image_path),
            ('digest', version.image_digest),
        )
    else:
        located = (('modulefile', version.modulefile), ('prefix', version.prefix))

    rows = (
        ('record type', _RECORD_TYPE_LABELS[version.record_type]),
        *located,
        ('binaries from', version.get_binaries_discovered_via_display()),
        ('man pages from', version.get_manpages_discovered_via_display()),
        ('last scanned', scanned),
    )
    return ProvenancePanel(
        intro=_PROVENANCE_INTRO,
        rows=tuple(ProvenanceRow(key=key, value=value) for key, value in rows),
        definition=_definition_file(version),
        report_url=_report_url(package, version),
    )


def _definition_file(version: Version) -> DefinitionFile | None:
    """The def-file block's three container states, or None for a module."""
    if version.record_type != SoftwareKind.CONTAINER:
        return None
    if version.deffile is None:
        return DefinitionFile(text='', note=_DEFFILE_NOT_COLLECTED)
    if not version.deffile:
        return DefinitionFile(text='', note=_NO_DEFFILE_RECORDED)
    return DefinitionFile(text=version.deffile, note='')


def _report_url(package: Package, version: Version) -> str:
    """A prefilled mail to support, so "report a problem" actually reports one."""
    subject = urlencode(
        {'subject': f'Software catalogue correction: {package.name}/{version.version}'}
    )
    return f'mailto:{support_email()}?{subject}'
