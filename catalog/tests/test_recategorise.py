"""Tests for the `recategorise` management command.

`recategorise` re-applies the current `CategoryRule` table to every existing
`Package`, which is the thing ingest deliberately never does after a
package's first sighting (see the `# NOTE:` in `ingest.py`). These tests
exercise the command end to end against real `Package`/`CategoryRule`/
`Domain` rows rather than mocking `resolve_domain`, so a mismatch between
what the command queries and what `categories.py` actually matches on would
show up here.

Package and pattern names are synthetic (`zzq-...`) rather than real software
names on purpose: the `0005_seed_starting_category_rules` migration already
seeds ~200 real rules into every test database (migrations run for the test
DB like any other), so a fixture using a real name like `samtools` would be
coupled to — and broken by — future edits to that seed data. `zzq-` is
guaranteed not to match any seeded pattern, keeping these tests about the
command's behaviour, not the content of the seed rules.

`Domain` rows themselves are *not* created here for the same reason: the six
domains already exist once migrations have run (`0003_seed_default_domains`),
and `Domain.name`/`slug` are both unique — creating a second `Uncategorised`
row would violate that constraint. Fetch the seeded ones instead.
"""

from __future__ import annotations

import io

import pytest
from django.core.management import call_command

from ilifu_catalog.software.models import (
    CategoryRule,
    CategoryRuleType,
    Domain,
    Package,
    SoftwareKind,
)

pytestmark = pytest.mark.django_db


def _domain(slug: str) -> Domain:
    return Domain.objects.get(slug=slug)


def _rule(
    pattern: str,
    domain: Domain,
    *,
    rule_type: str = CategoryRuleType.KEYWORD,
    priority: int = 1,
) -> CategoryRule:
    return CategoryRule.objects.create(
        pattern=pattern, rule_type=rule_type, domain=domain, priority=priority
    )


def _package(
    name: str,
    domain: Domain,
    *,
    blurb: str = '',
    source: str = SoftwareKind.MODULE,
) -> Package:
    return Package.objects.create(
        slug=f'{name}-{source}',
        name=name,
        domain=domain,
        source=source,
        blurb=blurb,
    )


def _run(*, dry_run: bool = False) -> str:
    out = io.StringIO()
    args = ['recategorise']
    if dry_run:
        args.append('--dry-run')
    call_command(*args, stdout=out)
    return out.getvalue()


def test_should_recategorise_a_package_when_a_new_rule_now_matches_its_name() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    package = _package('zzq-widget', uncategorised)
    _rule('zzq-widget', bioinformatics)

    output = _run()

    package.refresh_from_db()
    assert package.domain == bioinformatics
    assert 'zzq-widget: Uncategorised -> Bioinformatics' in output
    assert 'recategorised 1 of 1 packages' in output


def test_should_leave_a_packages_domain_unchanged_when_the_current_rules_still_agree() -> None:
    bioinformatics = _domain('bioinformatics')
    package = _package('zzq-widget', bioinformatics)
    _rule('zzq-widget', bioinformatics)

    output = _run()

    package.refresh_from_db()
    assert package.domain == bioinformatics
    assert 'zzq-widget' not in output
    assert 'recategorised 0 of 1 packages' in output


def test_should_leave_a_package_uncategorised_when_no_rule_matches() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    package = _package('zzq-unrelated', uncategorised)
    _rule('zzq-widget', bioinformatics)

    output = _run()

    package.refresh_from_db()
    assert package.domain == uncategorised
    assert 'recategorised 0 of 1 packages' in output


def test_should_move_a_package_between_two_non_uncategorised_domains_when_rules_change() -> None:
    languages = _domain('languages-compilers')
    ml = _domain('ml-data-science')
    package = _package('zzq-lib', languages)
    # The rule that originally placed it in Languages has since been replaced.
    _rule('zzq-lib', ml)

    output = _run()

    package.refresh_from_db()
    assert package.domain == ml
    assert 'zzq-lib: Languages & compilers -> ML & data science' in output


def test_should_report_zero_changes_when_run_again_immediately_after() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    _package('zzq-widget', uncategorised)
    _rule('zzq-widget', bioinformatics)

    _run()
    second_output = _run()

    assert 'recategorised 0 of 1 packages' in second_output


def test_should_not_write_any_changes_when_dry_run_is_passed() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    package = _package('zzq-widget', uncategorised)
    _rule('zzq-widget', bioinformatics)

    _run(dry_run=True)

    package.refresh_from_db()
    assert package.domain == uncategorised


def test_should_still_report_what_would_change_in_dry_run_mode() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    _package('zzq-widget', uncategorised)
    _rule('zzq-widget', bioinformatics)

    output = _run(dry_run=True)

    assert 'zzq-widget: Uncategorised -> Bioinformatics' in output
    assert 'would recategorise 1 of 1 packages' in output


def test_should_report_the_total_number_of_packages_checked_alongside_moved() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    _package('zzq-widget', uncategorised)
    _package('zzq-other', uncategorised)
    _rule('zzq-widget', bioinformatics)

    output = _run()

    assert 'recategorised 1 of 2 packages' in output


def test_should_respect_rule_priority_when_two_rules_could_both_match() -> None:
    uncategorised = _domain('uncategorised')
    bioinformatics = _domain('bioinformatics')
    languages = _domain('languages-compilers')
    package = _package('zzq-alpha-beta', uncategorised)
    _rule('zzq-alpha', bioinformatics, priority=1)
    _rule('zzq-alpha-beta', languages, priority=2)

    _run()

    package.refresh_from_db()
    assert package.domain == bioinformatics
