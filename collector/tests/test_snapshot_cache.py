"""Tests for the collector's last-scan cache — what makes the digest-skip engage.

Failure posture throughout: the cache is an optimisation, never a
correctness input. A missing, corrupt, or unwritable cache must cost one
full rescan (or one unsaved scan) and a log line — never the scan itself.
Error paths are forced by stubbing, not `chmod` (the documented harness
runs as root, where permission fixtures prove nothing).
"""

import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from ilifu_collector.snapshot_cache import (
    CACHE_FORMAT,
    cache_file_for,
    load_previous_versions,
    save_scan,
)
from ilifu_contracts.snapshot import PackagePayload, VersionPayload


def _raising(error: OSError) -> Callable[..., object]:
    def _always_raises(*args: object, **kwargs: object) -> object:
        raise error

    return _always_raises


def _package(name: str = 'blast', image_path: str = '/images/blast/2.15.0.sif') -> PackagePayload:
    return PackagePayload(
        name=name,
        versions=[
            VersionPayload(
                version='2.15.0',
                image_path=image_path,
                image_digest='sha256:abc',
                env={'PATH': ['/usr/bin']},
            )
        ],
    )


def test_should_round_trip_a_scan_keyed_by_image_path(tmp_path: Path) -> None:
    packages = [_package()]

    save_scan(Path('/software/containers'), 'container', packages, cache_dir=tmp_path)
    previous = load_previous_versions(Path('/software/containers'), 'container', cache_dir=tmp_path)

    assert set(previous) == {'/images/blast/2.15.0.sif'}
    assert previous['/images/blast/2.15.0.sif'] == packages[0].versions[0]


def test_should_return_nothing_when_no_scan_has_been_cached(tmp_path: Path) -> None:
    assert (
        load_previous_versions(Path('/software/containers'), 'container', cache_dir=tmp_path) == {}
    )


def test_should_keep_roots_and_kinds_in_separate_files(tmp_path: Path) -> None:
    save_scan(Path('/roots/a'), 'container', [_package('a')], cache_dir=tmp_path)
    save_scan(Path('/roots/b'), 'container', [_package('b')], cache_dir=tmp_path)

    assert cache_file_for(Path('/roots/a'), 'container', tmp_path) != cache_file_for(
        Path('/roots/b'), 'container', tmp_path
    )
    loaded_a = load_previous_versions(Path('/roots/a'), 'container', cache_dir=tmp_path)
    assert len(loaded_a) == 1


def test_should_warn_and_return_nothing_when_the_cache_is_not_json(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache_file = cache_file_for(Path('/software/containers'), 'container', tmp_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text('not json at all {')

    with caplog.at_level(logging.WARNING):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'ignoring unreadable scan cache' in caplog.text


def test_should_warn_and_return_nothing_when_the_cache_has_the_wrong_shape(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache_file = cache_file_for(Path('/software/containers'), 'container', tmp_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(f'{{"format": {CACHE_FORMAT}, "packages": [{{"unexpected": true}}]}}')

    with caplog.at_level(logging.WARNING):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'ignoring unreadable scan cache' in caplog.text


def test_should_warn_and_return_nothing_when_the_cache_cannot_be_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_scan(Path('/software/containers'), 'container', [_package()], cache_dir=tmp_path)
    monkeypatch.setattr(Path, 'read_text', _raising(PermissionError('no read for you')))

    with caplog.at_level(logging.WARNING):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'ignoring unreadable scan cache' in caplog.text


def test_should_warn_and_carry_on_when_the_cache_cannot_be_written(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, 'mkdir', _raising(PermissionError('read-only filesystem')))

    with caplog.at_level(logging.WARNING):
        save_scan(Path('/software/containers'), 'container', [_package()], cache_dir=tmp_path)

    assert 'could not write scan cache' in caplog.text


def test_should_replace_the_previous_cache_when_a_new_scan_is_saved(tmp_path: Path) -> None:
    save_scan(Path('/software/containers'), 'container', [_package()], cache_dir=tmp_path)
    replacement = _package('samtools', image_path='/images/samtools/1.19.sif')

    save_scan(Path('/software/containers'), 'container', [replacement], cache_dir=tmp_path)
    previous = load_previous_versions(Path('/software/containers'), 'container', cache_dir=tmp_path)

    assert set(previous) == {'/images/samtools/1.19.sif'}


def test_should_record_the_current_format_when_a_scan_is_saved(tmp_path: Path) -> None:
    import json

    from ilifu_collector.snapshot_cache import CACHE_FORMAT

    save_scan(Path('/software/containers'), 'container', [_package()], cache_dir=tmp_path)

    raw = json.loads(
        cache_file_for(Path('/software/containers'), 'container', tmp_path).read_text()
    )
    assert raw['format'] == CACHE_FORMAT


def test_should_ignore_the_cache_when_it_carries_no_format_marker(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A pre-marker cache holds payloads scanned by an older collector —
    valid-looking, but missing whatever the newer scanner now records (the
    motivating case: pre-library payloads, which the digest-skip would
    otherwise reuse forever). Expected once per upgrade, hence INFO."""
    cache_file = cache_file_for(Path('/software/containers'), 'container', tmp_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text('{"root": "/software/containers", "kind": "container", "packages": []}')

    with caplog.at_level(logging.INFO):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'cache format' in caplog.text


def test_should_ignore_a_cache_written_before_definition_files_were_recorded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A format-3 payload validates perfectly and carries `deffile=None` —
    which the digest-skip would replay forever, leaving the provenance tab
    saying "not collected yet" about images scanned nightly."""
    cache_file = cache_file_for(Path('/software/containers'), 'container', tmp_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        '{"format": 3, "root": "/software/containers", "kind": "container", "packages": []}'
    )

    with caplog.at_level(logging.INFO):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'cache format' in caplog.text


def test_should_ignore_the_cache_when_it_was_written_by_a_newer_format(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache_file = cache_file_for(Path('/software/containers'), 'container', tmp_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text('{"format": 99, "packages": []}')

    with caplog.at_level(logging.INFO):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'cache format' in caplog.text


def test_should_warn_and_return_nothing_when_the_cache_is_not_an_object(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A JSON array is corrupt, not merely outdated — the WARNING arm."""
    cache_file = cache_file_for(Path('/software/containers'), 'container', tmp_path)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text('[]')

    with caplog.at_level(logging.WARNING):
        previous = load_previous_versions(
            Path('/software/containers'), 'container', cache_dir=tmp_path
        )

    assert previous == {}
    assert 'ignoring unreadable scan cache' in caplog.text


def test_should_let_a_code_bug_escape_rather_than_masking_it_as_an_unreadable_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The except tuple guards against cache *content*, not collector bugs.

    `AttributeError` was in the tuple only to stand in for a type check on
    the parsed JSON — which also silenced any future `AttributeError` from
    payload construction as 'ignoring unreadable scan cache', answered with
    a full rescan on every scan, forever, with nothing to debug from. On a
    module whose coverage gate exists because its bugs are silent, a code
    bug must stay a traceback.
    """
    save_scan(Path('/software/containers'), 'container', [_package()], cache_dir=tmp_path)

    def _renamed_field_bug(entry: object) -> None:
        raise AttributeError("'PackagePayload' object has no attribute 'versions'")

    monkeypatch.setattr(
        'ilifu_collector.snapshot_cache.PackagePayload.model_validate', _renamed_field_bug
    )

    with pytest.raises(AttributeError, match='has no attribute'):
        load_previous_versions(Path('/software/containers'), 'container', cache_dir=tmp_path)
