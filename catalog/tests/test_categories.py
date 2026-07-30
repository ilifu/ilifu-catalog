"""Tests for `ilifu_catalog.software.categories.resolve_domain`.

`resolve_domain` never touches the database — every rule and domain below is
an unsaved, in-memory model instance — so none of these tests need
`@pytest.mark.django_db`. That is the point of the module: the category
mapper stays testable without a database at all.
"""

from __future__ import annotations

import pytest

from ilifu_catalog.software.categories import (
    OVERRIDE_RULE_PRIORITY,
    override_pattern,
    resolve_domain,
)
from ilifu_catalog.software.models import CategoryRule, CategoryRuleType, Domain

UNCATEGORISED = Domain(name='Uncategorised', slug='uncategorised', display_order=5)
BIOINFORMATICS = Domain(name='Bioinformatics', slug='bioinformatics', display_order=1)
RADIO_ASTRONOMY = Domain(name='Radio astronomy', slug='radio-astronomy', display_order=0)
LANGUAGES = Domain(name='Languages & compilers', slug='languages-compilers', display_order=2)


def _rule(
    pattern: str,
    domain: Domain,
    *,
    rule_type: str = CategoryRuleType.KEYWORD,
    priority: int = 100,
) -> CategoryRule:
    return CategoryRule(pattern=pattern, rule_type=rule_type, domain=domain, priority=priority)


def test_should_return_uncategorised_when_no_rules_are_given() -> None:
    domain = resolve_domain('bwa-meth', None, [], UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_return_uncategorised_when_no_rule_matches() -> None:
    rules = [_rule('samtools', BIOINFORMATICS)]

    domain = resolve_domain('gcc', 'GNU Compiler Collection', rules, UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_match_a_keyword_rule_against_the_package_name() -> None:
    rules = [_rule('bwa', BIOINFORMATICS)]

    domain = resolve_domain('bwa-meth', None, rules, UNCATEGORISED)

    assert domain is BIOINFORMATICS


def test_should_match_a_keyword_rule_case_insensitively() -> None:
    rules = [_rule('SAMTOOLS', BIOINFORMATICS)]

    domain = resolve_domain('samtools', None, rules, UNCATEGORISED)

    assert domain is BIOINFORMATICS


def test_should_match_a_keyword_rule_against_the_blurb_when_the_name_does_not_match() -> None:
    rules = [_rule('sequence alignment', BIOINFORMATICS)]

    domain = resolve_domain('mytool', 'A sequence alignment utility', rules, UNCATEGORISED)

    assert domain is BIOINFORMATICS


def test_should_not_crash_when_blurb_is_none() -> None:
    rules = [_rule('gcc', LANGUAGES)]

    domain = resolve_domain('gcc', None, rules, UNCATEGORISED)

    assert domain is LANGUAGES


def test_should_not_match_a_keyword_rule_against_a_blurb_shaped_like_none() -> None:
    # Regression guard: a naive f'{name} {blurb}' with blurb=None would embed
    # the literal text "None" in the haystack and could spuriously match a
    # rule whose pattern happens to be "none".
    rules = [_rule('none', BIOINFORMATICS)]

    domain = resolve_domain('mytool', None, rules, UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_match_a_regex_rule() -> None:
    rules = [_rule(r'^py(3|thon)', LANGUAGES, rule_type=CategoryRuleType.REGEX)]

    domain = resolve_domain('py3.11-numpy', None, rules, UNCATEGORISED)

    assert domain is LANGUAGES


def test_should_match_a_regex_rule_case_insensitively() -> None:
    rules = [_rule(r'^GCC', LANGUAGES, rule_type=CategoryRuleType.REGEX)]

    domain = resolve_domain('gcc-toolchain', None, rules, UNCATEGORISED)

    assert domain is LANGUAGES


def test_should_not_treat_a_keyword_pattern_as_a_regular_expression() -> None:
    # "c++" would be an invalid/differently-meaning regex (unescaped `+`);
    # as a keyword it must match literally.
    rules = [_rule('c++', LANGUAGES)]

    domain = resolve_domain('gcc-c++', None, rules, UNCATEGORISED)

    assert domain is LANGUAGES


def test_should_return_the_first_matching_rule_in_priority_order() -> None:
    rules = [
        _rule('bwa', BIOINFORMATICS, priority=1),
        _rule('bwa', LANGUAGES, priority=2),
    ]

    domain = resolve_domain('bwa-meth', None, rules, UNCATEGORISED)

    assert domain is BIOINFORMATICS


def test_should_fall_through_to_a_later_rule_when_an_earlier_one_does_not_match() -> None:
    rules = [
        _rule('samtools', BIOINFORMATICS, priority=1),
        _rule('gcc', LANGUAGES, priority=2),
    ]

    domain = resolve_domain('gcc', None, rules, UNCATEGORISED)

    assert domain is LANGUAGES


@pytest.mark.parametrize('blurb', [None, '', '   '])
def test_should_fall_back_to_the_package_name_when_blurb_is_empty_or_blank(
    blurb: str | None,
) -> None:
    rules = [_rule('radio', RADIO_ASTRONOMY)]

    domain = resolve_domain('radio-tool', blurb, rules, UNCATEGORISED)

    assert domain is RADIO_ASTRONOMY


# --------------------------------------------------------------------------
# override_pattern — the per-package rule the catalog screen's "categorise
# as" control writes.
#
# Asserted through `resolve_domain` rather than against the pattern string,
# because what matters is which packages the rule claims, not how it spells
# itself. The two hazards these tests pin are both silent: a KEYWORD rule
# would over-match (substring), and the `^name\b` shape the seed migration
# uses matches a longer name across a `-` (a non-word character).
# --------------------------------------------------------------------------


def _override_rule(package_name: str, domain: Domain) -> CategoryRule:
    return _rule(
        override_pattern(package_name),
        domain,
        rule_type=CategoryRuleType.REGEX,
        priority=OVERRIDE_RULE_PRIORITY,
    )


def test_should_match_the_named_package_when_an_override_pattern_is_built() -> None:
    rules = [_override_rule('bamtools', BIOINFORMATICS)]

    domain = resolve_domain('bamtools', 'C++ API and toolkit for BAM files', rules, UNCATEGORISED)

    assert domain is BIOINFORMATICS


def test_should_match_a_package_with_no_blurb_when_an_override_pattern_is_built() -> None:
    rules = [_override_rule('bamtools', BIOINFORMATICS)]

    domain = resolve_domain('bamtools', None, rules, UNCATEGORISED)

    assert domain is BIOINFORMATICS


def test_should_not_match_a_longer_name_sharing_the_prefix_when_an_override_pattern_is_built() -> (
    None
):
    # `^python\b`, the shape migration 0005 uses, WOULD claim `python-ml`:
    # `-` is a non-word character, so a word boundary sits right after
    # `python`. The override anchors on the one separator `_searchable_text`
    # inserts instead, so it cannot reach across the hyphen.
    rules = [_override_rule('python', LANGUAGES)]

    domain = resolve_domain('python-ml', 'Python with ML libraries', rules, UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_not_match_a_passing_blurb_mention_when_an_override_pattern_is_built() -> None:
    rules = [_override_rule('R', LANGUAGES)]

    domain = resolve_domain('mytool', 'Plotting helpers that require R 4.4', rules, UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_not_match_every_package_when_the_overridden_name_is_a_single_letter() -> None:
    # The KEYWORD hazard, proven absent: `'r' in haystack` claims almost
    # everything, which is why an override is always a REGEX rule.
    rules = [_override_rule('R', LANGUAGES)]

    domain = resolve_domain('rust', None, rules, UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_match_case_insensitively_when_the_overridden_name_is_capitalised() -> None:
    rules = [_override_rule('LAPACK', LANGUAGES)]

    domain = resolve_domain('LAPACK', 'Linear algebra package', rules, UNCATEGORISED)

    assert domain is LANGUAGES


@pytest.mark.parametrize('package_name', ['g++', 'py3.11-numpy', 'gcc-c++'])
def test_should_escape_regex_metacharacters_when_the_package_name_contains_them(
    package_name: str,
) -> None:
    rules = [_override_rule(package_name, LANGUAGES)]

    domain = resolve_domain(package_name, None, rules, UNCATEGORISED)

    assert domain is LANGUAGES


def test_should_not_match_a_name_differing_only_where_a_metacharacter_was_escaped() -> None:
    # Unescaped, `^py3.11-numpy` would match `py3x11-numpy` too, because `.`
    # is any character. `re.escape` is what makes the override exact.
    rules = [_override_rule('py3.11-numpy', LANGUAGES)]

    domain = resolve_domain('py3x11-numpy', None, rules, UNCATEGORISED)

    assert domain is UNCATEGORISED


def test_should_take_the_override_rule_when_a_seed_style_rule_matches_the_same_package() -> None:
    # Rules arrive in ascending-priority order, so this is the ordering the
    # admin screen's "re-apply rules to every package" will see: the override
    # at OVERRIDE_RULE_PRIORITY sorts ahead of the seeded band at 100.
    rules = [
        _override_rule('casa', RADIO_ASTRONOMY),
        _rule(r'^casa\b', BIOINFORMATICS, rule_type=CategoryRuleType.REGEX, priority=100),
    ]

    domain = resolve_domain('casa', 'Common Astronomy Software Applications', rules, UNCATEGORISED)

    assert domain is RADIO_ASTRONOMY
