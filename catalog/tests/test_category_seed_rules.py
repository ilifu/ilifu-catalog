"""Tests for the seeded `CategoryRule` table (`0005_seed_starting_category_rules`).

`test_recategorise.py` deliberately uses synthetic `zzq-` names so it stays
about the *command*. This file is the opposite: it asserts on the *content*
of the seed rules using real package names that exist on real HPC clusters,
because the seed data's whole value is that it sorts real names correctly and
its whole risk is that a substring rule confidently sorts one wrongly.

The cases below are all resolution *order* cases — a name that a low-priority
band would classify correctly, but that a broad substring rule in an earlier
band would steal first. `resolve_domain` takes the first match in ascending
priority order, so a dependency name that routinely appears in other
packages' blurbs (`cuda`, `cmake`, `conda`) has to be anchored to the start
of `name + blurb` or it outranks every rule in a later band.
"""

from __future__ import annotations

import re

import pytest

from ilifu_catalog.software.categories import (
    HAND_TRIAGE_PRIORITY,
    OVERRIDE_RULE_PRIORITY,
    resolve_domain,
)
from ilifu_catalog.software.models import UNCATEGORISED_DOMAIN_SLUG, CategoryRule, Domain

pytestmark = pytest.mark.django_db


def _pinned_name(pattern: str) -> str:
    """The package name a `categorise as` pattern pins, recovered from it.

    The pins are `^{re.escape(name)}(?: |$)`, so undoing the escape gives
    back the name — which is what lets the test resolve the real thing
    rather than trusting the pattern to be well formed.
    """
    inner = re.fullmatch(r'\^(.*)\(\?: \|\$\)', pattern)
    assert inner is not None, f'not a categorise-as pattern: {pattern!r}'
    return re.sub(r'\\(.)', r'\1', inner.group(1))


def _resolved_slug(name: str, blurb: str = '') -> str:
    rules = list(CategoryRule.objects.select_related('domain').order_by('priority', 'pattern'))
    uncategorised = Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)
    return resolve_domain(name, blurb, rules, uncategorised).slug


@pytest.mark.parametrize(
    ('name', 'blurb'),
    [
        ('pytorch', 'Tensors and neural networks with strong GPU acceleration via CUDA.'),
        ('tensorflow', 'End-to-end machine learning platform; this is the CUDA build.'),
        ('horovod', 'Distributed deep learning, built against CUDA and NCCL.'),
        ('jax', 'Composable transformations of NumPy programs, CUDA enabled.'),
    ],
)
def test_should_categorise_a_gpu_package_as_ml_when_its_blurb_mentions_cuda(
    name: str, blurb: str
) -> None:
    assert _resolved_slug(name, blurb) == 'ml-data-science'


def test_should_still_categorise_cuda_itself_as_languages_and_compilers() -> None:
    assert _resolved_slug('cuda', 'NVIDIA CUDA toolkit and runtime.') == 'languages-compilers'


def test_should_still_categorise_cudatoolkit_as_languages_and_compilers() -> None:
    assert _resolved_slug('cudatoolkit', 'NVIDIA compiler toolchain.') == 'languages-compilers'


def test_should_categorise_a_workflow_tool_as_workflow_when_its_blurb_mentions_cmake() -> None:
    assert (
        _resolved_slug('rclone', 'Sync files to cloud storage. Built from source with cmake.')
        == 'workflow-utilities'
    )


def test_should_still_categorise_cmake_itself_as_languages_and_compilers() -> None:
    assert _resolved_slug('cmake', 'Cross-platform build system generator.') == (
        'languages-compilers'
    )


def test_should_categorise_an_ml_package_as_ml_when_its_blurb_mentions_conda() -> None:
    assert (
        _resolved_slug('optuna', 'Hyperparameter optimisation. Install from conda-forge.')
        == 'ml-data-science'
    )


def test_should_still_categorise_conda_itself_as_languages_and_compilers() -> None:
    assert _resolved_slug('conda', 'Package and environment manager.') == 'languages-compilers'


@pytest.mark.parametrize(
    ('name', 'expected_slug'),
    [
        ('casa', 'radio-astronomy'),
        ('python-casacore', 'radio-astronomy'),
        ('katdal', 'radio-astronomy'),
        ('samtools', 'bioinformatics'),
        ('nanoplot', 'bioinformatics'),
        ('python', 'languages-compilers'),
        ('xgboost', 'ml-data-science'),
        ('snakemake', 'workflow-utilities'),
        ('nano', 'workflow-utilities'),
    ],
)
def test_should_categorise_a_known_package_into_its_domain_when_the_seed_rules_apply(
    name: str, expected_slug: str
) -> None:
    assert _resolved_slug(name) == expected_slug


def test_should_outrank_every_seeded_rule_when_the_override_priority_is_compared() -> None:
    # The catalog screen's "categorise as" control writes its per-package rule
    # at OVERRIDE_RULE_PRIORITY so an admin's explicit choice cannot be undone
    # by a broader seeded rule the next time `recategorise` runs. A future seed
    # migration that reached for the same band would break that silently — one
    # package would keep flipping back — so this fails the suite instead.
    lowest_seeded = CategoryRule.objects.order_by('priority').values_list('priority', flat=True)

    assert lowest_seeded[0] > OVERRIDE_RULE_PRIORITY


class TestSeededHandTriagePins:
    """The per-package pins seeded from a real cluster's hand triage.

    These exist so a fresh database reproduces a categorisation an admin
    actually arrived at, rather than starting again from 55 packages in
    Uncategorised. Two properties make that true, and neither is obvious
    from reading the migration's rule tuples.
    """

    def test_should_place_every_pinned_package_in_the_domain_it_was_pinned_to(self) -> None:
        """The pin resolves to its own domain against the *whole* table.

        A pin is only worth seeding if it survives the banded rules around
        it. `^star(?: |$)` pointing at Bioinformatics means nothing if a
        broader radio-astronomy rule matches `star` first — and the packages
        most likely to be pinned are exactly the ambiguous names most likely
        to be stolen.
        """
        pins = CategoryRule.objects.filter(priority=HAND_TRIAGE_PRIORITY).select_related('domain')
        assert pins.count() == 55

        misplaced = [
            (pin.pattern, pin.domain.slug, _resolved_slug(_pinned_name(pin.pattern)))
            for pin in pins
            if _resolved_slug(_pinned_name(pin.pattern)) != pin.domain.slug
        ]
        assert misplaced == []

    def test_should_sit_between_the_override_band_and_every_domain_band(self) -> None:
        """Both boundaries, because each protects a different thing.

        Below the domain bands, a pin beats the broad rule it was written to
        correct — the entire reason it exists. Above the override band, an
        admin clicking `categorise as` today still overrules a decision
        shipped in the migration: a pin is a default, not a verdict.
        """
        banded = CategoryRule.objects.exclude(priority=HAND_TRIAGE_PRIORITY)

        assert OVERRIDE_RULE_PRIORITY < HAND_TRIAGE_PRIORITY
        assert banded.order_by('priority').first().priority > HAND_TRIAGE_PRIORITY

    def test_should_leave_the_pinned_domain_reachable_by_slug(self) -> None:
        # `system` is seeded by `0003` only because these pins point at it.
        # If it stopped being seeded, every pin naming it would fail the
        # migration rather than quietly landing in Uncategorised — but this
        # says so at the level someone reads first.
        assert Domain.objects.filter(slug='system').exists()
