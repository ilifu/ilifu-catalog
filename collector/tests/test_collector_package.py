"""Smoke tests for the ilifu_collector distribution.

The collector installs on an ilifu cluster login node, where Django is
deliberately absent — that separation is the whole reason the workspace is
split into three members. The dependency-closure test below is the regression
guard for it: it fails the moment anything Django-shaped enters the
collector's transitive requirements.
"""

from importlib.metadata import PackageNotFoundError, distribution
from importlib.metadata import requires as distribution_requires

from packaging.requirements import Requirement

import ilifu_collector


def _transitive_requirement_names(distribution_name: str) -> set[str]:
    """Collect the canonical names of every distribution `distribution_name` requires."""
    collected: set[str] = set()
    pending = [distribution_name]

    while pending:
        current = pending.pop()
        try:
            declared = distribution_requires(current) or []
        except PackageNotFoundError:
            continue

        for raw_requirement in declared:
            requirement = Requirement(raw_requirement)
            if requirement.marker is not None and not requirement.marker.evaluate():
                continue
            canonical_name = requirement.name.lower().replace('_', '-')
            if canonical_name not in collected:
                collected.add(canonical_name)
                pending.append(canonical_name)

    return collected


def test_should_expose_a_version_when_imported() -> None:
    assert ilifu_collector.__version__ == '0.1.0'


def test_should_declare_its_contracts_and_cluster_dependencies() -> None:
    requirement_names = _transitive_requirement_names('ilifu-catalog-collector')

    assert {'ilifu-catalog-contracts', 'httpx', 'watchdog', 'typer'} <= requirement_names


def test_should_not_depend_on_django_when_the_dependency_closure_is_resolved() -> None:
    requirement_names = _transitive_requirement_names('ilifu-catalog-collector')

    django_requirements = {name for name in requirement_names if name.startswith('django')}

    assert django_requirements == set(), (
        f'the collector must install without Django, but requires: {sorted(django_requirements)}'
    )


def test_should_be_installed_as_the_expected_distribution() -> None:
    assert distribution('ilifu-catalog-collector').metadata['Name'] == 'ilifu-catalog-collector'
