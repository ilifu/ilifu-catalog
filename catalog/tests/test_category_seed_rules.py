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

import pytest

from ilifu_catalog.software.categories import OVERRIDE_RULE_PRIORITY, resolve_domain
from ilifu_catalog.software.models import UNCATEGORISED_DOMAIN_SLUG, CategoryRule, Domain

pytestmark = pytest.mark.django_db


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
