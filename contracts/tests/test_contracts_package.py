"""Smoke tests for the ilifu_contracts distribution.

The collector and the Django app both install this package from the uv
workspace; these assert it imports standalone and advertises a version.
"""

import ilifu_contracts


def test_should_expose_a_version_when_imported() -> None:
    assert ilifu_contracts.__version__ == '0.1.0'
