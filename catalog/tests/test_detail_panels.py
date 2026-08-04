"""Tests for the four detail-pane tab panels — M4 of the handoff design.

Three groups, deliberately separated:

1. `split_man_sections` is pure and gets pure tests. It is the one piece of
   this milestone that takes stored HTML apart, so it is tested against the
   real shape `mandoc -T html | nh3.clean` produces (captured verbatim in
   `MANDOC_HTML`) rather than against hand-written markup that might be
   friendlier than the real thing.
2. The panel builders get database tests that assert the *values* come from
   stored rows, never from a plausible-looking f-string. The provenance tab
   exists only to be true, so its test names say so.
3. Query counts are asserted per tab against two datasets of different sizes.
   A fixed number proves nothing on its own — the same number for a version
   with one binary and a version with twenty is what rules out an N+1.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ilifu_catalog.software import detail_panels, views_catalog
from ilifu_catalog.software.models import (
    Binary,
    BinaryDiscoveryMethod,
    Domain,
    EnvVar,
    Library,
    LibraryEcosystem,
    ManPage,
    ManPageDiscoveryMethod,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
)
from ilifu_catalog.software.views_catalog import Link

pytestmark = pytest.mark.django_db

DETAIL_URL = '/detail'

#: A real `mandoc -T html` document for a man(7) page, passed through
#: `nh3.clean()` exactly as `manpages.render_manpage` does — captured from
#: the running pipeline, not written by hand. Note the leading/trailing
#: chrome tables, the `<div>` wrapper around every section, the anchors
#: inside each `<h1>`, and the `SEE\n  ALSO` heading broken across a line.
MANDOC_HTML = """<table>
  <tbody><tr>
    <td>CASA(1)</td>
    <td>ilifu</td>
    <td>CASA(1)</td>
  </tr>
</tbody></table>
<div>

<h1><a href="#NAME" rel="noopener noreferrer">NAME</a></h1>
<p>casa - Common Astronomy Software Applications</p>


<h1><a href="#SYNOPSIS" rel="noopener noreferrer">SYNOPSIS</a></h1>
<p><b>casa</b> [--nogui]</p>


<h1><a href="#DESCRIPTION" rel="noopener noreferrer">DESCRIPTION</a></h1>
<p>CASA is a suite of tasks and tools.</p>
<p>On ilifu, run CASA on a compute node.</p>


<h1><a href="#OPTIONS" rel="noopener noreferrer">OPTIONS</a></h1>
<dl>
  <dt><a href="#nogui" rel="noopener noreferrer"><b>--nogui</b></a></dt>
  <dd>Start without the graphical logger.</dd>
</dl>


<h1><a href="#SEE_ALSO" rel="noopener noreferrer">SEE
  ALSO</a></h1>
<p><b>casaviewer</b>(1)</p>

</div>
<table>
  <tbody><tr>
    <td>2026-07-28</td>
    <td>6.6.4</td>
  </tr>
</tbody></table>"""


# --------------------------------------------------------------------------
# fixtures and builders
# --------------------------------------------------------------------------


@pytest.fixture
def user() -> User:
    return User.objects.create_user(username='n.mokoena', password='irrelevant')


@pytest.fixture
def client(user: User) -> Client:
    signed_in = Client()
    signed_in.force_login(user)
    return signed_in


def _scan_root(kind: str) -> ScanRoot:
    path = '/software/modules' if kind == SoftwareKind.MODULE else '/software/containers'
    return ScanRoot.objects.get_or_create(path=path, kind=kind)[0]


def make_version(
    *,
    name: str = 'casa',
    version: str = '6.6.4',
    source: str = SoftwareKind.MODULE,
    prefix: str = '/idia/software/casa/6.6.4',
    image_path: str = '/idia/software/containers/casa-6.6.4.sif',
    digest: str = 'sha256:4f1c9ae73b',
    digest_changed_at: Any = None,
    deffile: str | None = None,
) -> Version:
    is_module = source == SoftwareKind.MODULE
    package = Package.objects.create(
        slug=name,
        name=name,
        domain=Domain.objects.get(slug='radio-astronomy'),
        source=source,
        blurb='Common Astronomy Software Applications',
    )
    return Version.objects.create(
        package=package,
        scan_root=_scan_root(source),
        version=version,
        prefix=prefix if is_module else '',
        modulefile=f'/idia/modules/{name}/{version}.lua' if is_module else '',
        image_path='' if is_module else image_path,
        image_digest='' if is_module else digest,
        record_type=source,
        binaries_discovered_via=(
            BinaryDiscoveryMethod.MODULE_PATH_WALK
            if is_module
            else BinaryDiscoveryMethod.CONTAINER_PATH_WALK
        ),
        manpages_discovered_via=(
            ManPageDiscoveryMethod.MODULE_MANPATH_WALK
            if is_module
            else ManPageDiscoveryMethod.CONTAINER_MANPATH_WALK
        ),
        last_scanned=timezone.now(),
        digest_changed_at=digest_changed_at,
        deffile=None if is_module else deffile,
    )


def add_binary(version: Version, name: str, *, path: str = '', has_man: bool = False) -> Binary:
    return Binary.objects.create(
        version=version,
        name=name,
        path=path or f'{version.prefix}/bin/{name}',
        has_man=has_man,
    )


def add_manpage(version: Version, name: str, *, section: int = 1, html: str = '') -> ManPage:
    return ManPage.objects.create(
        version=version,
        name=name,
        section=section,
        roff_source=f'.TH {name.upper()} {section}\n.SH NAME\n{name} \\- a thing\n',
        rendered_html=html or MANDOC_HTML,
    )


def fake_link(man_name: str) -> Link:
    return Link(href=f'/?man={man_name}', fragment=f'/detail?man={man_name}')


def build(
    version: Version,
    *,
    tab: str,
    selected_man: str = '',
    man_link: Callable[[str], Link] = fake_link,
) -> Any:
    return detail_panels.build_panel(
        package=version.package,
        version=version,
        binaries=list(version.binaries.all()),
        tab=tab,
        selected_man=selected_man,
        man_link=man_link,
    )


# --------------------------------------------------------------------------
# split_man_sections — pure
# --------------------------------------------------------------------------


class TestSplitManSections:
    def test_should_yield_one_section_per_heading_when_given_real_mandoc_output(self) -> None:
        sections = detail_panels.split_man_sections(MANDOC_HTML)

        assert [section.heading for section in sections] == [
            'NAME',
            'SYNOPSIS',
            'DESCRIPTION',
            'OPTIONS',
            'SEE ALSO',
        ]

    def test_should_collapse_a_heading_broken_across_lines_when_mandoc_wraps_it(self) -> None:
        sections = detail_panels.split_man_sections(MANDOC_HTML)

        assert sections[-1].heading == 'SEE ALSO'
        assert sections[-1].modifier == 'see-also'

    def test_should_give_each_known_section_its_own_modifier_when_split(self) -> None:
        modifiers = [section.modifier for section in detail_panels.split_man_sections(MANDOC_HTML)]

        assert modifiers == ['name', 'synopsis', 'description', 'options', 'see-also']

    def test_should_label_an_unrecognised_heading_as_other_when_split(self) -> None:
        html = '<div><h1>EXIT STATUS</h1><p>Zero on success.</p></div>'

        sections = detail_panels.split_man_sections(html)

        assert sections[0].heading == 'EXIT STATUS'
        assert sections[0].modifier == 'other'

    def test_should_keep_a_sections_own_markup_when_split(self) -> None:
        sections = detail_panels.split_man_sections(MANDOC_HTML)
        options = next(section for section in sections if section.modifier == 'options')

        assert '<dt>' in options.body_html
        assert '<dd>Start without the graphical logger.</dd>' in options.body_html
        assert '<h1>' not in options.body_html

    def test_should_drop_the_mandoc_chrome_tables_when_sections_are_present(self) -> None:
        sections = detail_panels.split_man_sections(MANDOC_HTML)

        assert not any('CASA(1)' in section.body_html for section in sections)
        assert not any('<table>' in section.body_html for section in sections)

    def test_should_close_the_last_section_at_the_wrapper_when_the_document_ends(self) -> None:
        sections = detail_panels.split_man_sections(MANDOC_HTML)

        assert '</div>' not in sections[-1].body_html
        assert sections[-1].body_html.strip() == '<p><b>casaviewer</b>(1)</p>'

    def test_should_keep_a_nested_block_inside_its_section_when_the_page_uses_one(self) -> None:
        html = (
            '<div><h1>DESCRIPTION</h1><p>Intro.</p>'
            '<div><pre>example --flag</pre></div>'
            '<h1>SEE ALSO</h1><p>other(1)</p></div>'
        )

        sections = detail_panels.split_man_sections(html)

        assert '<pre>example --flag</pre>' in sections[0].body_html
        assert sections[0].body_html.count('<div>') == sections[0].body_html.count('</div>')

    def test_should_keep_its_depth_when_the_page_contains_a_self_closing_void_element(self) -> None:
        """`.br` renders as `<br />`, which opens no nesting level.

        Counting it as one would push every following sibling a level down
        and end the section at the first real closing tag, silently
        truncating the page.
        """
        html = (
            '<div><h1>SYNOPSIS</h1><p>casa<br />casaviewer</p>'
            '<h1>SEE ALSO</h1><p>other(1)</p></div>'
        )

        sections = detail_panels.split_man_sections(html)

        assert [section.heading for section in sections] == ['SYNOPSIS', 'SEE ALSO']
        assert sections[0].body_html == '<p>casa<br />casaviewer</p>'

    def test_should_not_treat_escaped_markup_as_a_heading_when_the_text_mentions_one(self) -> None:
        html = '<div><h1>DESCRIPTION</h1><p>Write &lt;h1&gt;OPTIONS&lt;/h1&gt; to start.</p></div>'

        sections = detail_panels.split_man_sections(html)

        assert len(sections) == 1
        assert sections[0].heading == 'DESCRIPTION'

    def test_should_return_the_whole_document_as_one_section_when_it_has_no_headings(self) -> None:
        sections = detail_panels.split_man_sections('<p>Nothing but a paragraph.</p>')

        assert len(sections) == 1
        assert sections[0].heading == ''
        assert sections[0].modifier == 'other'
        assert sections[0].body_html == '<p>Nothing but a paragraph.</p>'

    def test_should_return_nothing_when_the_stored_html_is_empty(self) -> None:
        assert detail_panels.split_man_sections('') == ()
        assert detail_panels.split_man_sections('   ') == ()


# --------------------------------------------------------------------------
# man tab
# --------------------------------------------------------------------------


class TestManPanel:
    def test_should_label_each_entry_with_its_real_section_when_built(self) -> None:
        version = make_version()
        add_manpage(version, 'casa', section=1)
        add_manpage(version, 'casarc', section=5)

        panel = build(version, tab='man', selected_man='casa')

        assert [entry.label for entry in panel.entries] == ['casa(1)', 'casarc(5)']

    def test_should_mark_only_the_selected_entry_when_one_is_selected(self) -> None:
        version = make_version()
        add_manpage(version, 'casa')
        add_manpage(version, 'casaviewer')

        panel = build(version, tab='man', selected_man='casaviewer')

        assert [entry.selected for entry in panel.entries] == [False, True]

    def test_should_mark_only_the_page_being_read_when_two_share_a_name(self) -> None:
        # `printf(1)` and `printf(3)` are two different pages with one name,
        # and the reader can only be showing one of them. Marking both
        # selected would have the index contradict the meta bar above it.
        version = make_version()
        add_manpage(version, 'printf', section=1)
        add_manpage(version, 'printf', section=3)

        panel = build(version, tab='man', selected_man='printf')

        assert [entry.selected for entry in panel.entries] == [True, False]
        assert panel.meta_line.startswith('PRINTF(1)')

    def test_should_carry_a_link_per_entry_when_built(self) -> None:
        version = make_version()
        add_manpage(version, 'casa')

        panel = build(version, tab='man', selected_man='casa')

        assert panel.entries[0].link.fragment == '/detail?man=casa'

    def test_should_show_the_manpath_note_when_the_version_has_no_man_pages(self) -> None:
        panel = build(make_version(), tab='man')

        assert panel.entries == ()
        assert panel.empty_note == "No man pages found on this version's MANPATH."
        assert panel.sections == ()

    def test_should_build_the_meta_bar_from_the_stored_page_when_one_is_selected(self) -> None:
        version = make_version(name='casa', version='6.6.4')
        add_manpage(version, 'casa', section=1)

        panel = build(version, tab='man', selected_man='casa')

        assert panel.meta_line == 'CASA(1) · rendered from roff · casa/6.6.4'

    def test_should_point_the_raw_link_at_the_selected_page_when_one_is_selected(self) -> None:
        version = make_version()
        manpage = add_manpage(version, 'casa')

        panel = build(version, tab='man', selected_man='casa')

        assert panel.raw_roff_url == f'/manpage/{manpage.pk}/raw'

    def test_should_render_the_stored_sections_when_a_page_is_selected(self) -> None:
        version = make_version()
        add_manpage(version, 'casa')

        panel = build(version, tab='man', selected_man='casa')

        assert [section.heading for section in panel.sections][0] == 'NAME'

    def test_should_explain_itself_when_the_selected_page_has_no_rendered_html(self) -> None:
        version = make_version()
        add_manpage(version, 'casa', html=' ')

        panel = build(version, tab='man', selected_man='casa')

        assert panel.sections == ()
        assert 'roff' in panel.unrendered_note
        assert panel.raw_roff_url != ''


# --------------------------------------------------------------------------
# binaries tab
# --------------------------------------------------------------------------


class TestLibrariesPanel:
    @staticmethod
    def _add_library(
        version: Version,
        name: str,
        *,
        library_version: str = '1.0',
        ecosystem: str = LibraryEcosystem.PYTHON,
    ) -> Library:
        return Library.objects.create(
            version=version, ecosystem=ecosystem, name=name, library_version=library_version
        )

    def test_should_list_a_library_with_its_own_version(self) -> None:
        version = make_version()
        self._add_library(version, 'numpy', library_version='2.2.6')

        panel = build(version, tab='libs')

        assert panel.groups[0].rows == (detail_panels.LibraryRow(name='numpy', version='2.2.6'),)

    def test_should_group_each_ecosystem_under_the_word_that_ecosystem_uses(self) -> None:
        """R says "libraries", Python says "packages", and neither is wrong.

        One neutral heading would be wrong for both, which is why
        `LibraryEcosystem`'s labels are the domain's own words and this panel
        prints them rather than inventing one.
        """
        version = make_version()
        self._add_library(version, 'dplyr', ecosystem=LibraryEcosystem.R)
        self._add_library(version, 'numpy', ecosystem=LibraryEcosystem.PYTHON)

        panel = build(version, tab='libs')

        assert [group.heading for group in panel.groups] == [
            'Python packages (1)',
            'R libraries (1)',
        ]

    def test_should_count_each_group_in_its_own_heading(self) -> None:
        version = make_version()
        for index in range(3):
            self._add_library(version, f'lib{index}')

        panel = build(version, tab='libs')

        assert panel.groups[0].heading == 'Python packages (3)'

    def test_should_list_libraries_alphabetically(self) -> None:
        version = make_version()
        self._add_library(version, 'zope')
        self._add_library(version, 'attrs')

        panel = build(version, tab='libs')

        assert [row.name for row in panel.groups[0].rows] == ['attrs', 'zope']

    def test_should_say_nothing_was_found_when_the_prefix_holds_no_library_tree(self) -> None:
        # "Nothing is installed" and "nothing was recorded" are different
        # claims, and only the second is ours to make.
        panel = build(make_version(), tab='libs')

        assert panel.groups == ()
        assert 'no R library or Python site-packages tree' in panel.empty_note

    def test_should_carry_no_empty_note_when_the_version_has_libraries(self) -> None:
        version = make_version()
        self._add_library(version, 'numpy')

        assert build(version, tab='libs').empty_note == ''


class TestBinariesPanel:
    def test_should_show_the_stored_path_when_the_version_is_a_module(self) -> None:
        version = make_version(prefix='/idia/software/casa/6.6.4')
        add_binary(version, 'casa')

        panel = build(version, tab='bin')

        assert panel.rows[0].path == '/idia/software/casa/6.6.4/bin/casa'

    def test_should_point_the_sif_at_the_in_image_path_when_the_version_is_a_container(
        self,
    ) -> None:
        version = make_version(
            source=SoftwareKind.CONTAINER, image_path='/idia/software/containers/carta-4.1.0.sif'
        )
        add_binary(version, 'carta', path='/opt/bin/carta')

        panel = build(version, tab='bin')

        assert panel.rows[0].path == '/idia/software/containers/carta-4.1.0.sif → /opt/bin/carta'

    def test_should_mark_a_documented_binary_when_it_has_a_man_page(self) -> None:
        version = make_version()
        add_binary(version, 'casa', has_man=True)
        add_binary(version, 'casapy', has_man=False)

        panel = build(version, tab='bin')

        assert [(row.name, row.documented, row.man_label) for row in panel.rows] == [
            ('casa', True, 'yes'),
            ('casapy', False, '—'),
        ]


# --------------------------------------------------------------------------
# environment tab
# --------------------------------------------------------------------------


class TestEnvironmentPanel:
    def test_should_chain_the_module_load_and_binary_when_the_version_is_a_module(self) -> None:
        version = make_version(name='casa', version='6.6.4')
        add_binary(version, 'casa')

        panel = build(version, tab='env')

        assert panel.interactive_command == 'module load casa/6.6.4 && casa'

    def test_should_use_singularity_exec_when_the_version_is_a_container(self) -> None:
        version = make_version(
            name='carta',
            version='4.1.0',
            source=SoftwareKind.CONTAINER,
            image_path='/idia/software/containers/carta-4.1.0.sif',
        )
        add_binary(version, 'carta', path='/opt/bin/carta')

        panel = build(version, tab='env')

        assert panel.interactive_command == (
            'singularity exec /idia/software/containers/carta-4.1.0.sif carta'
        )

    def test_should_write_a_module_load_sbatch_snippet_when_the_version_is_a_module(self) -> None:
        version = make_version(name='casa', version='6.6.4')
        add_binary(version, 'casa')

        panel = build(version, tab='env')

        assert panel.sbatch_snippet.splitlines() == [
            '#!/bin/bash',
            '#SBATCH --job-name=casa',
            '#SBATCH --cpus-per-task=8 --mem=32G --time=04:00:00',
            '',
            'module load casa/6.6.4',
            'srun casa [args]',
        ]

    def test_should_write_a_singularity_sbatch_snippet_when_the_version_is_a_container(
        self,
    ) -> None:
        version = make_version(
            name='carta',
            version='4.1.0',
            source=SoftwareKind.CONTAINER,
            image_path='/idia/software/containers/carta-4.1.0.sif',
        )
        add_binary(version, 'carta', path='/opt/bin/carta')

        panel = build(version, tab='env')

        assert panel.sbatch_snippet.splitlines()[-2:] == [
            'srun singularity exec /idia/software/containers/carta-4.1.0.sif \\',
            '  carta [args]',
        ]

    def test_should_read_the_variables_from_stored_env_rows_when_built(self) -> None:
        version = make_version()
        EnvVar.objects.create(version=version, key='PATH', value='/idia/software/casa/6.6.4/bin')
        EnvVar.objects.create(
            version=version, key='MANPATH', value='/idia/software/casa/6.6.4/share/man'
        )
        EnvVar.objects.create(version=version, key='CASA_HOME', value='/idia/software/casa/6.6.4')

        panel = build(version, tab='env')

        assert [(row.key, row.value) for row in panel.variables] == [
            ('PATH', '/idia/software/casa/6.6.4/bin'),
            ('MANPATH', '/idia/software/casa/6.6.4/share/man'),
            ('CASA_HOME', '/idia/software/casa/6.6.4'),
        ]

    def test_should_join_a_multi_valued_variable_in_stored_order_when_built(self) -> None:
        version = make_version()
        EnvVar.objects.create(version=version, key='PATH', value='/first/bin', position=0)
        EnvVar.objects.create(version=version, key='PATH', value='/second/bin', position=1)

        panel = build(version, tab='env')

        assert panel.variables[0].value == '/first/bin:/second/bin'

    def test_should_not_invent_a_variable_the_scan_never_stored_when_built(self) -> None:
        version = make_version()
        EnvVar.objects.create(version=version, key='PATH', value='/idia/software/casa/6.6.4/bin')

        panel = build(version, tab='env')

        assert [row.key for row in panel.variables] == ['PATH']

    def test_should_lead_with_the_image_path_when_the_version_is_a_container(self) -> None:
        version = make_version(
            source=SoftwareKind.CONTAINER, image_path='/idia/software/containers/carta-4.1.0.sif'
        )
        EnvVar.objects.create(version=version, key='PATH', value='/opt/bin')

        panel = build(version, tab='env')

        assert [(row.key, row.value) for row in panel.variables] == [
            ('SIF', '/idia/software/containers/carta-4.1.0.sif'),
            ('PATH (in container)', '/opt/bin'),
        ]

    def test_should_say_so_when_the_version_has_no_stored_variables(self) -> None:
        panel = build(make_version(), tab='env')

        assert panel.variables == ()
        assert panel.variables_note != ''


# --------------------------------------------------------------------------
# provenance tab — this tab's entire purpose is being true
# --------------------------------------------------------------------------


class TestProvenancePanel:
    def test_should_report_the_stored_modulefile_and_prefix_when_the_version_is_a_module(
        self,
    ) -> None:
        version = make_version(name='casa', version='6.6.4', prefix='/idia/software/casa/6.6.4')

        rows = {row.key: row.value for row in build(version, tab='prov').rows}

        assert rows['record type'] == 'lua module'
        assert rows['modulefile'] == '/idia/modules/casa/6.6.4.lua'
        assert rows['prefix'] == '/idia/software/casa/6.6.4'

    def test_should_report_the_stored_discovery_methods_when_the_version_is_a_module(self) -> None:
        version = make_version()

        rows = {row.key: row.value for row in build(version, tab='prov').rows}

        assert rows['binaries from'] == BinaryDiscoveryMethod.MODULE_PATH_WALK.label
        assert rows['man pages from'] == ManPageDiscoveryMethod.MODULE_MANPATH_WALK.label

    def test_should_report_the_stored_digest_when_the_version_is_a_container(self) -> None:
        version = make_version(
            source=SoftwareKind.CONTAINER,
            image_path='/idia/software/containers/carta-4.1.0.sif',
            digest='sha256:4f1c9ae73b',
        )

        rows = {row.key: row.value for row in build(version, tab='prov').rows}

        assert rows['record type'] == 'singularity container'
        assert rows['image'] == '/idia/software/containers/carta-4.1.0.sif'
        assert rows['digest'] == 'sha256:4f1c9ae73b'

    def test_should_report_when_the_digest_last_changed_when_it_has_ever_changed(self) -> None:
        changed = timezone.now() - timezone.timedelta(days=4)
        version = make_version(source=SoftwareKind.CONTAINER, digest_changed_at=changed)

        rows = {row.key: row.value for row in build(version, tab='prov').rows}

        assert 'digest changed' in rows['last scanned']

    def test_should_not_mention_a_digest_change_when_the_digest_has_never_changed(self) -> None:
        version = make_version(source=SoftwareKind.CONTAINER, digest_changed_at=None)

        rows = {row.key: row.value for row in build(version, tab='prov').rows}

        assert 'digest changed' not in rows['last scanned']

    def test_should_offer_a_way_to_report_the_record_when_built(self) -> None:
        panel = build(make_version(), tab='prov')

        assert panel.report_url.startswith('mailto:')
        assert 'casa' in panel.report_url

    def test_should_show_the_stored_definition_file_when_a_container_records_one(self) -> None:
        deffile = 'Bootstrap: docker\nFrom: ubuntu:22.04'
        version = make_version(source=SoftwareKind.CONTAINER, deffile=deffile)

        panel = build(version, tab='prov')

        assert panel.definition is not None
        assert panel.definition.text == deffile
        assert panel.definition.note == ''

    def test_should_say_the_image_records_none_when_the_definition_file_is_empty(self) -> None:
        version = make_version(source=SoftwareKind.CONTAINER, deffile='')

        panel = build(version, tab='prov')

        assert panel.definition is not None
        assert panel.definition.text == ''
        assert 'No definition file is recorded in this image' in panel.definition.note

    def test_should_say_it_has_not_been_collected_when_the_definition_file_is_null(self) -> None:
        version = make_version(source=SoftwareKind.CONTAINER, deffile=None)

        panel = build(version, tab='prov')

        assert panel.definition is not None
        assert panel.definition.text == ''
        assert 'not' in panel.definition.note
        assert 'No definition file is recorded' not in panel.definition.note

    def test_should_offer_no_definition_block_when_the_version_is_a_module(self) -> None:
        panel = build(make_version(), tab='prov')

        assert panel.definition is None


# --------------------------------------------------------------------------
# the dispatcher
# --------------------------------------------------------------------------


class TestDispatch:
    def test_should_cover_every_tab_the_screen_offers_when_dispatching(self) -> None:
        assert set(detail_panels.PANEL_TABS) == {key for key, _ in views_catalog.TABS}

    def test_should_refuse_an_unknown_tab_when_dispatching(self) -> None:
        with pytest.raises(ValueError, match='unknown tab'):
            build(make_version(), tab='nonsense')


# --------------------------------------------------------------------------
# query counts — the same number for a small and a large version
# --------------------------------------------------------------------------


def _populate(version: Version, *, size: int) -> None:
    for index in range(size):
        add_binary(version, f'bin{index:02d}', has_man=index % 2 == 0)
        add_manpage(version, f'page{index:02d}')
        EnvVar.objects.create(version=version, key=f'VAR{index:02d}', value=f'/value/{index}')
        Library.objects.create(
            version=version,
            ecosystem=LibraryEcosystem.PYTHON,
            name=f'lib{index:02d}',
            library_version='1.0',
        )


@pytest.mark.parametrize(
    ('tab', 'expected_queries'),
    [('man', 2), ('bin', 0), ('libs', 1), ('env', 1), ('prov', 0)],
)
def test_should_use_a_fixed_number_of_queries_per_tab_when_the_version_grows(
    django_assert_num_queries: Any, tab: str, expected_queries: int
) -> None:
    small = make_version(name='small')
    large = make_version(name='large')
    _populate(small, size=1)
    _populate(large, size=20)

    for version in (small, large):
        binaries = list(version.binaries.all())
        with django_assert_num_queries(expected_queries):
            detail_panels.build_panel(
                package=version.package,
                version=version,
                binaries=binaries,
                tab=tab,
                selected_man='page00',
                man_link=fake_link,
            )


def _detail_query_count(client: Client, slug: str, tab: str) -> int:
    with CaptureQueriesContext(connection) as captured:
        response = client.get(DETAIL_URL, {'pkg': slug, 'tab': tab, 'man': 'page00'})
    assert response.status_code == 200
    return len(captured)


@pytest.mark.parametrize('tab', ['man', 'bin', 'libs', 'env', 'prov'])
def test_should_not_add_queries_to_the_detail_endpoint_when_the_version_grows(
    client: Client, tab: str
) -> None:
    """The whole endpoint, not just the panel — this is the real N+1 guard."""
    small = make_version(name='aaa-small')
    large = make_version(name='zzz-large')
    _populate(small, size=1)
    _populate(large, size=20)
    _detail_query_count(client, 'aaa-small', tab)  # warm any per-process caches

    assert _detail_query_count(client, 'zzz-large', tab) == _detail_query_count(
        client, 'aaa-small', tab
    )


# --------------------------------------------------------------------------
# the rendered screen
# --------------------------------------------------------------------------


class TestRenderedPanels:
    def test_should_render_the_man_reader_when_the_man_tab_is_selected(
        self, client: Client
    ) -> None:
        version = make_version()
        add_manpage(version, 'casa')

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'man'}).content.decode()

        assert 'data-panel="man"' in body
        assert 'casa(1)' in body
        assert 'CASA(1) · rendered from roff · casa/6.6.4' in body

    def test_should_render_the_stored_man_html_unescaped_when_a_page_is_selected(
        self, client: Client
    ) -> None:
        version = make_version()
        add_manpage(version, 'casa')

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'man'}).content.decode()

        assert '<p><b>casa</b> [--nogui]</p>' in body

    def test_should_still_escape_text_content_when_the_man_page_mentions_markup(
        self, client: Client
    ) -> None:
        version = make_version()
        add_manpage(
            version,
            'casa',
            html='<div><h1>DESCRIPTION</h1><p>Use &lt;script&gt; carefully.</p></div>',
        )

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'man'}).content.decode()

        assert '&lt;script&gt;' in body
        assert '<script> carefully' not in body

    def test_should_render_the_binaries_table_when_the_binaries_tab_is_selected(
        self, client: Client
    ) -> None:
        version = make_version()
        add_binary(version, 'casa', has_man=True)

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'bin'}).content.decode()

        assert 'data-panel="bin"' in body
        assert '/idia/software/casa/6.6.4/bin/casa' in body
        assert 'BINARY' in body

    def test_should_render_the_environment_blocks_when_the_environment_tab_is_selected(
        self, client: Client
    ) -> None:
        version = make_version()
        add_binary(version, 'casa')
        EnvVar.objects.create(version=version, key='PATH', value='/idia/software/casa/6.6.4/bin')

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'env'}).content.decode()

        assert 'data-panel="env"' in body
        assert 'HOW TO RUN — INTERACTIVE' in body
        assert 'SBATCH SNIPPET' in body
        assert 'VARIABLES SET BY THIS VERSION' in body
        assert '#SBATCH --cpus-per-task=8 --mem=32G --time=04:00:00' in body

    def test_should_render_the_provenance_rows_when_the_provenance_tab_is_selected(
        self, client: Client
    ) -> None:
        make_version()

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'prov'}).content.decode()

        assert 'data-panel="prov"' in body
        assert '/idia/modules/casa/6.6.4.lua' in body
        assert 'report a problem with this entry' in body

    def test_should_render_the_definition_file_when_the_provenance_tab_is_selected(
        self, client: Client
    ) -> None:
        make_version(source=SoftwareKind.CONTAINER, deffile='Bootstrap: docker\nFrom: ubuntu:22.04')

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'prov'}).content.decode()

        assert 'data-prov-deffile' in body
        assert 'DEFINITION FILE' in body
        assert 'Bootstrap: docker' in body

    def test_should_escape_markup_when_a_definition_file_mentions_it(self, client: Client) -> None:
        """A def file is arbitrary text off cluster storage: `%post` lines
        full of shell and the odd `<tag>` must render as text, never parse."""
        make_version(
            source=SoftwareKind.CONTAINER, deffile='%post\n  echo "<script>alert(1)</script>"'
        )

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'prov'}).content.decode()

        assert '&lt;script&gt;' in body
        assert '<script>alert(1)</script>' not in body

    def test_should_offer_the_raw_roff_link_when_a_man_page_is_selected(
        self, client: Client
    ) -> None:
        version = make_version()
        manpage = add_manpage(version, 'casa')

        body = client.get(DETAIL_URL, {'pkg': 'casa', 'tab': 'man'}).content.decode()

        assert f'/manpage/{manpage.pk}/raw' in body


# --------------------------------------------------------------------------
# the raw roff route
# --------------------------------------------------------------------------


class TestRawRoffRoute:
    def test_should_serve_the_stored_roff_as_plain_text_when_signed_in(
        self, client: Client
    ) -> None:
        manpage = add_manpage(make_version(), 'casa')

        response = client.get(f'/manpage/{manpage.pk}/raw')

        assert response.status_code == 200
        assert response['Content-Type'] == 'text/plain; charset=utf-8'
        assert response.content.decode() == manpage.roff_source

    def test_should_redirect_to_log_in_when_anonymous(self) -> None:
        manpage = add_manpage(make_version(), 'casa')

        response = Client().get(f'/manpage/{manpage.pk}/raw')

        assert response.status_code == 302

    def test_should_return_not_found_when_the_page_does_not_exist(self, client: Client) -> None:
        # The path has to be the routed one. Against `/software/manpage/...`
        # — where this route lived before the prefix was dropped — the URL
        # resolver 404s before the view is reached, so the test passed while
        # exercising none of the branch it names.
        assert client.get('/manpage/999999/raw').status_code == 404

    def test_should_never_be_sniffed_as_html_when_served(self, client: Client) -> None:
        manpage = add_manpage(make_version(), 'casa')

        response = client.get(f'/manpage/{manpage.pk}/raw')

        assert response['X-Content-Type-Options'] == 'nosniff'

    def test_should_sanitise_the_download_filename_when_the_stored_name_is_hostile(
        self, client: Client
    ) -> None:
        manpage = add_manpage(make_version(), 'ca"sa; rm -rf /')

        response = client.get(f'/manpage/{manpage.pk}/raw')

        assert response['Content-Disposition'] == 'inline; filename="casarm-rf.1"'
