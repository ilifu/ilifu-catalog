"""Tests for the chunked ingest HTTP API.

Two layers, same as `test_collector_auth.py`: `TestSnapshotStaging` unit-tests
`snapshots.py`'s staging functions directly against an isolated in-memory
cache (fast, and lets the abandoned-snapshot expiry be asserted deterministically
via `timeout=0` rather than a real sleep); `TestIngestEndpoint*` drives the real
`POST /api/ingest/snapshots...` endpoints end to end, including — since
`CELERY_TASK_ALWAYS_EAGER` is set in test settings — all the way through the
Celery task into applied `Package`/`Version` rows.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.core.cache import cache as django_cache
from django.core.cache.backends.locmem import LocMemCache
from django.test import Client

from ilifu_catalog.software import api as ingest_api
from ilifu_catalog.software import snapshots
from ilifu_catalog.software.models import (
    ChangeEvent,
    CollectorToken,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
)
from ilifu_catalog.software.tasks import apply_pending_snapshot
from ilifu_contracts.snapshot import (
    BinaryPayload,
    ManPagePayload,
    PackagePayload,
    SnapshotOpen,
    VersionPayload,
)

pytestmark = pytest.mark.django_db

MODULE_ROOT = '/software/modules'
SCANNED_AT = datetime(2026, 7, 28, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolated_cache() -> None:
    """Never let one test's staged snapshot or id counter leak into the next."""
    django_cache.clear()


def _scan_root(path: str = MODULE_ROOT) -> ScanRoot:
    return ScanRoot.objects.create(path=path, kind=SoftwareKind.MODULE)


def _issue_token(scan_root: ScanRoot) -> str:
    token, raw_token = CollectorToken.issue(name='login-node-collector')
    token.allowed_roots.add(scan_root)
    return raw_token


def _declaration(root: str = MODULE_ROOT) -> SnapshotOpen:
    return SnapshotOpen(root=root, kind='module', scanned_at=SCANNED_AT, collector_version='1.2.3')


def _samtools_package(version: str = '1.19') -> PackagePayload:
    return PackagePayload(
        name='samtools',
        blurb='Tools for alignments',
        versions=[
            VersionPayload(
                version=version,
                prefix=f'/software/samtools/{version}',
                modulefile=f'{MODULE_ROOT}/samtools/{version}.lua',
                env={'PATH': [f'/software/samtools/{version}/bin']},
                binaries=[
                    BinaryPayload(
                        name='samtools', path=f'/software/samtools/{version}/bin/samtools'
                    )
                ],
                manpages=[
                    ManPagePayload(
                        name='samtools',
                        section=1,
                        roff='.TH SAMTOOLS 1\n.SH NAME\nsamtools \\- alignment tools\n',
                    )
                ],
            )
        ],
    )


class _ApiHelper:
    """Thin wrapper around the Django test client for the ingest endpoints."""

    def __init__(self, client: Client, raw_token: str) -> None:
        self.client = client
        self.headers = {'HTTP_AUTHORIZATION': f'Bearer {raw_token}'}

    def open_snapshot(self, declaration: SnapshotOpen | None = None) -> object:
        return self.client.post(
            '/api/ingest/snapshots',
            data=(declaration or _declaration()).model_dump(mode='json'),
            content_type='application/json',
            **self.headers,
        )

    def add_packages(self, snapshot_id: int, packages: list[PackagePayload]) -> object:
        return self.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/packages',
            data={'packages': [package.model_dump(mode='json') for package in packages]},
            content_type='application/json',
            **self.headers,
        )

    def complete(self, snapshot_id: int, package_count: int) -> object:
        return self.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/complete',
            data={'package_count': package_count},
            content_type='application/json',
            **self.headers,
        )


@pytest.fixture
def api() -> _ApiHelper:
    scan_root = _scan_root()
    raw_token = _issue_token(scan_root)
    return _ApiHelper(Client(), raw_token)


# ---------------------------------------------------------------------------
# staging module, unit-level
# ---------------------------------------------------------------------------


class TestSnapshotStaging:
    @staticmethod
    def _cache() -> LocMemCache:
        # A unique LOCATION per instance keeps this fully isolated from both
        # the real Django cache and every other test's LocMemCache.
        return LocMemCache(str(id(object())), {})

    def test_should_start_at_a_positive_snapshot_id(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        assert snapshot_id >= 1

    def test_should_issue_distinct_ids_for_successive_snapshots(self) -> None:
        cache = self._cache()
        first_id = snapshots.open_snapshot(_declaration(), cache=cache)
        second_id = snapshots.open_snapshot(_declaration(), cache=cache)
        assert first_id != second_id

    def test_should_accumulate_packages_across_batches(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)

        first_total = snapshots.stage_batch(snapshot_id, [_samtools_package('1.19')], cache=cache)
        second_total = snapshots.stage_batch(snapshot_id, [_samtools_package('1.20')], cache=cache)

        assert first_total == 1
        assert second_total == 2

    def test_should_raise_when_staging_a_batch_for_an_unknown_snapshot(self) -> None:
        cache = self._cache()
        with pytest.raises(snapshots.UnknownSnapshotError):
            snapshots.stage_batch(999, [_samtools_package()], cache=cache)

    def test_should_raise_when_completing_an_unknown_snapshot(self) -> None:
        cache = self._cache()
        with pytest.raises(snapshots.UnknownSnapshotError):
            snapshots.complete_snapshot(999, 0, cache=cache)

    def test_should_raise_when_package_count_does_not_match_what_was_staged(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)

        with pytest.raises(snapshots.PackageCountMismatchError) as excinfo:
            snapshots.complete_snapshot(snapshot_id, 2, cache=cache)
        assert excinfo.value.expected == 2
        assert excinfo.value.received == 1

    def test_should_mark_completed_when_package_count_matches(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)

        outcome = snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        assert outcome.already_completed is False
        assert outcome.staged.completed is True

    def test_should_report_already_completed_when_completed_twice(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        outcome = snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        assert outcome.already_completed is True

    def test_should_raise_when_staging_a_batch_after_completion(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        with pytest.raises(snapshots.SnapshotAlreadyCompletedError):
            snapshots.stage_batch(snapshot_id, [_samtools_package('1.20')], cache=cache)

    def test_should_not_expose_an_incomplete_snapshot_to_the_diff_engine(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)

        assert snapshots.take_completed_snapshot(snapshot_id, cache=cache) is None

    def test_should_expose_a_completed_snapshot_to_the_diff_engine(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        staged = snapshots.take_completed_snapshot(snapshot_id, cache=cache)

        assert staged is not None
        assert len(staged.packages) == 1

    def test_should_expire_an_abandoned_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cache = self._cache()
        monkeypatch.setattr(snapshots, 'OPEN_SNAPSHOT_TTL_SECONDS', 0)

        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)

        assert snapshots.peek_snapshot(snapshot_id, cache=cache) is None
        with pytest.raises(snapshots.UnknownSnapshotError):
            snapshots.stage_batch(snapshot_id, [_samtools_package()], cache=cache)


# ---------------------------------------------------------------------------
# HTTP endpoint, end to end
# ---------------------------------------------------------------------------


class TestOpenSnapshotEndpoint:
    def test_should_return_a_positive_snapshot_id(self, api: _ApiHelper) -> None:
        response = api.open_snapshot()
        assert response.status_code == 200
        assert response.json()['snapshot_id'] >= 1

    def test_should_return_distinct_ids_for_two_opens(self, api: _ApiHelper) -> None:
        first = api.open_snapshot().json()['snapshot_id']
        second = api.open_snapshot().json()['snapshot_id']
        assert first != second


class TestAddPackagesEndpoint:
    def test_should_report_cumulative_received_count(self, api: _ApiHelper) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']

        first = api.add_packages(snapshot_id, [_samtools_package('1.19')])
        second = api.add_packages(snapshot_id, [_samtools_package('1.20')])

        assert first.json()['received_packages'] == 1
        assert second.json()['received_packages'] == 2

    def test_should_return_404_for_an_unknown_snapshot(self, api: _ApiHelper) -> None:
        response = api.add_packages(999_999, [_samtools_package()])
        assert response.status_code == 404

    def test_should_return_409_when_snapshot_already_completed(self, api: _ApiHelper) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])
        api.complete(snapshot_id, 1)

        response = api.add_packages(snapshot_id, [_samtools_package('1.20')])

        assert response.status_code == 409


class TestCompleteSnapshotEndpoint:
    def test_should_return_404_for_an_unknown_snapshot(self, api: _ApiHelper) -> None:
        response = api.complete(999_999, 0)
        assert response.status_code == 404

    def test_should_return_409_when_package_count_mismatches(self, api: _ApiHelper) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])

        response = api.complete(snapshot_id, 2)

        assert response.status_code == 409

    def test_should_return_accepted_when_count_matches(self, api: _ApiHelper) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])

        response = api.complete(snapshot_id, 1)

        assert response.status_code == 200
        assert response.json() == {'snapshot_id': snapshot_id, 'status': 'accepted'}

    def test_should_be_safe_to_complete_twice(self, api: _ApiHelper) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])
        api.complete(snapshot_id, 1)

        second_response = api.complete(snapshot_id, 1)

        assert second_response.status_code == 200
        assert Package.objects.filter(name='samtools').count() == 1
        assert ChangeEvent.objects.count() == 2  # package added + version added, exactly once

    def test_should_apply_the_snapshot_via_the_celery_task_end_to_end(
        self, api: _ApiHelper
    ) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])

        api.complete(snapshot_id, 1)

        package = Package.objects.get(name='samtools', source=SoftwareKind.MODULE)
        assert package.blurb == 'Tools for alignments'
        version = Version.objects.get(package=package, version='1.19')
        assert version.binaries.filter(name='samtools').exists()
        assert version.manpages.filter(name='samtools', section=1).exists()

    def test_should_leave_no_rows_when_a_batch_never_arrives_before_completing(
        self, api: _ApiHelper
    ) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']

        response = api.complete(snapshot_id, 0)

        assert response.status_code == 200
        assert Package.objects.count() == 0


class TestApiRaceDefenseAgainstExpiryBetweenChecks:
    """`_require_declaration` peeks before `stage_batch`/`complete_snapshot` mutate.

    A snapshot expiring in the gap between those two calls is exceptionally
    unlikely in practice, but `api.py` still maps it to a clean 404 rather
    than a 500 — these tests force that gap open with monkeypatching, since
    there is no reliable way to hit it via real timing.
    """

    def test_should_return_404_when_snapshot_expires_between_check_and_stage(
        self, api: _ApiHelper, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']

        def _expired_stage_batch(*_args: object, **_kwargs: object) -> int:
            raise snapshots.UnknownSnapshotError(snapshot_id)

        monkeypatch.setattr(ingest_api, 'stage_batch', _expired_stage_batch)

        response = api.add_packages(snapshot_id, [_samtools_package()])

        assert response.status_code == 404

    def test_should_return_404_when_snapshot_expires_between_check_and_complete(
        self, api: _ApiHelper, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])

        def _expired_complete(*_args: object, **_kwargs: object) -> snapshots.CompletionOutcome:
            raise snapshots.UnknownSnapshotError(snapshot_id)

        monkeypatch.setattr(ingest_api, 'complete_snapshot', _expired_complete)

        response = api.complete(snapshot_id, 1)

        assert response.status_code == 404


class TestApplyPendingSnapshotTaskDirectly:
    """`tasks.py`'s defensive branches, called without going through the API.

    These cover cases the HTTP-level tests can't reach deterministically: the
    task being invoked (e.g. by a retry) after its snapshot has already been
    consumed or expired, and a scan root being deleted out from under a
    snapshot that is mid-flight.
    """

    def test_should_return_empty_result_when_nothing_is_staged(self) -> None:
        result = apply_pending_snapshot(999_999)
        assert result == {}

    def test_should_return_empty_result_when_scan_root_no_longer_exists(self) -> None:
        _scan_root()
        snapshot_id = snapshots.open_snapshot(_declaration())
        snapshots.stage_batch(snapshot_id, [_samtools_package()])
        snapshots.complete_snapshot(snapshot_id, 1)
        ScanRoot.objects.all().delete()

        result = apply_pending_snapshot(snapshot_id)

        assert result == {}
        assert Package.objects.count() == 0
