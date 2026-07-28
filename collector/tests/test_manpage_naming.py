"""Tests for shared man page filename parsing, used by modules.py and containers.py."""

import pytest

from ilifu_collector.manpage_naming import parse_manpage_filename


@pytest.mark.parametrize(
    ('filename', 'expected_name', 'expected_section'),
    [
        ('grep.1', 'grep', 1),
        ('printf.3', 'printf', 3),
        ('crontab.5', 'crontab', 5),
        ('blast.1.gz', 'blast', 1),
        ('perlfunc.3pm', 'perlfunc', 3),
        ('perlfunc.3pm.gz', 'perlfunc', 3),
        ('foo.9', 'foo', 9),
    ],
)
def test_should_split_name_and_section_when_filename_is_a_recognised_manpage(
    filename: str, expected_name: str, expected_section: int
) -> None:
    assert parse_manpage_filename(filename) == (expected_name, expected_section)


@pytest.mark.parametrize(
    'filename',
    [
        'README',
        'foo.0',
        'foo',
        'foo.bar',
        '',
        'foo.gz',
    ],
)
def test_should_return_none_when_filename_is_not_a_recognised_manpage(filename: str) -> None:
    assert parse_manpage_filename(filename) is None
