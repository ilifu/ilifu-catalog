"""Direct tests for the shared walking primitives.

`sorted_children`/`is_readable_file`/`is_executable_file` earn their coverage
through `test_modules.py` and `test_libraries.py`, whose callers exercise every
branch. The recursive walker cannot: its own branches — the symlink skip, the
unreadable-subtree skip, a matching name that is not a readable file — are
reachable from no client incidentally, and the module sits on CI's 100% list,
so they are pinned here.

Error paths are forced by stubbing (the `_raising` idiom from
`test_libraries.py`), never by `chmod`: the documented test harness runs as
root, where a `chmod(0o000)` fixture proves nothing. The symlink tests are the
exception — `os.symlink` behaves identically as root, so they use the real
filesystem.
"""

import logging
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from ilifu_collector.walking import is_walkable_directory, sorted_descendant_files


def _raising(error: OSError) -> Callable[..., object]:
    """A stand-in method that always raises `error`, whatever it is given."""

    def _always_raises(*args: object, **kwargs: object) -> object:
        raise error

    return _always_raises


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('')


# --------------------------------------------------------------------------
# is_walkable_directory
# --------------------------------------------------------------------------


def test_should_report_walkable_when_the_path_is_a_real_directory(tmp_path: Path) -> None:
    assert is_walkable_directory(tmp_path) is True


def test_should_report_unwalkable_when_the_path_is_a_directory_symlink(tmp_path: Path) -> None:
    real_dir = tmp_path / 'real'
    real_dir.mkdir()
    link = tmp_path / 'link'
    os.symlink(real_dir, link)

    assert is_walkable_directory(link) is False


def test_should_report_unwalkable_when_the_path_is_a_plain_file(tmp_path: Path) -> None:
    _touch(tmp_path / 'plain.txt')

    assert is_walkable_directory(tmp_path / 'plain.txt') is False


def test_should_warn_and_report_unwalkable_when_the_path_cannot_be_stat_ed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, 'is_symlink', _raising(PermissionError('stat forbidden')))

    with caplog.at_level(logging.WARNING):
        assert is_walkable_directory(tmp_path) is False

    assert 'could not read' in caplog.text


# --------------------------------------------------------------------------
# sorted_descendant_files
# --------------------------------------------------------------------------


def test_should_return_files_at_every_depth_when_the_tree_is_nested(tmp_path: Path) -> None:
    _touch(tmp_path / 'top.sif')
    _touch(tmp_path / 'a' / 'mid.sif')
    _touch(tmp_path / 'a' / 'b' / 'c' / 'deep.sif')

    found = sorted_descendant_files(tmp_path, '*.sif')

    assert found == [
        tmp_path / 'a' / 'b' / 'c' / 'deep.sif',
        tmp_path / 'a' / 'mid.sif',
        tmp_path / 'top.sif',
    ]


def test_should_return_only_the_matching_files_when_a_directory_holds_others(
    tmp_path: Path,
) -> None:
    _touch(tmp_path / 'pkg' / 'image.sif')
    _touch(tmp_path / 'pkg' / 'notes.txt')

    assert sorted_descendant_files(tmp_path, '*.sif') == [tmp_path / 'pkg' / 'image.sif']


def test_should_return_files_sorted_by_path_when_several_subtrees_match(tmp_path: Path) -> None:
    # Created deliberately out of the expected order: the contract is the
    # returned sequence, not the traversal.
    for relative in ('z/late.sif', 'a/early.sif', 'm/mid.sif'):
        _touch(tmp_path / relative)

    found = sorted_descendant_files(tmp_path, '*.sif')

    assert found == [
        tmp_path / 'a' / 'early.sif',
        tmp_path / 'm' / 'mid.sif',
        tmp_path / 'z' / 'late.sif',
    ]


def test_should_not_descend_into_a_directory_symlink(tmp_path: Path) -> None:
    _touch(tmp_path / 'real' / 'image.sif')
    os.symlink(tmp_path / 'real', tmp_path / 'alias')

    found = sorted_descendant_files(tmp_path, '*.sif')

    assert found == [tmp_path / 'real' / 'image.sif']


def test_should_terminate_when_a_directory_symlink_forms_a_loop(tmp_path: Path) -> None:
    _touch(tmp_path / 'real' / 'image.sif')
    os.symlink(tmp_path, tmp_path / 'real' / 'loop')

    found = sorted_descendant_files(tmp_path, '*.sif')

    assert found == [tmp_path / 'real' / 'image.sif']


def test_should_warn_and_skip_only_the_unreadable_subtree_when_a_directory_cannot_be_listed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One EACCES costs one subtree, not the walk — the property the module
    exists for, stated directly against the recursive walker."""
    _touch(tmp_path / 'locked' / 'hidden.sif')
    _touch(tmp_path / 'open' / 'visible.sif')
    real_glob = Path.glob

    def _glob_unless_locked(self: Path, pattern: str) -> object:
        if self.name == 'locked':
            raise PermissionError(f'permission denied: {self}')
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, 'glob', _glob_unless_locked)

    with caplog.at_level(logging.WARNING):
        found = sorted_descendant_files(tmp_path, '*.sif')

    assert found == [tmp_path / 'open' / 'visible.sif']
    assert 'could not list' in caplog.text


def test_should_omit_a_matching_name_that_is_not_a_readable_file(tmp_path: Path) -> None:
    (tmp_path / 'pkg' / 'directory.sif').mkdir(parents=True)
    os.symlink(tmp_path / 'pkg' / 'gone.sif', tmp_path / 'pkg' / 'broken.sif')
    _touch(tmp_path / 'pkg' / 'real.sif')

    assert sorted_descendant_files(tmp_path, '*.sif') == [tmp_path / 'pkg' / 'real.sif']


def test_should_return_nothing_when_the_directory_does_not_exist(tmp_path: Path) -> None:
    assert sorted_descendant_files(tmp_path / 'nonexistent', '*.sif') == []
