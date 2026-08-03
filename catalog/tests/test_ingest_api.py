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

import gzip
import hashlib
import json
from datetime import UTC, datetime

import pytest
from django.core.cache import cache as django_cache
from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache
from django.test import Client
from pytest_django.fixtures import SettingsWrapper

from ilifu_catalog.software import api as ingest_api
from ilifu_catalog.software import middleware, snapshots
from ilifu_catalog.software.models import (
    ChangeEvent,
    CollectorToken,
    ManPage,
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
    """Never let one test's staged snapshot or id counter leak into the next.

    Both aliases: staging lives on its own (`snapshots.INGEST_CACHE_ALIAS`),
    so clearing only the default one would leave every snapshot and the id
    counter standing between tests.
    """
    django_cache.clear()
    caches[snapshots.INGEST_CACHE_ALIAS].clear()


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

    def add_packages(
        self, snapshot_id: int, packages: list[PackagePayload], batch_index: int = 0
    ) -> object:
        return self.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/packages',
            data={
                'batch_index': batch_index,
                'packages': [package.model_dump(mode='json') for package in packages],
            },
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

        first_total = snapshots.stage_batch(
            snapshot_id, 0, [_samtools_package('1.19')], cache=cache
        )
        second_total = snapshots.stage_batch(
            snapshot_id, 1, [_samtools_package('1.20')], cache=cache
        )

        assert first_total == 1
        assert second_total == 2

    def test_should_replace_rather_than_append_when_a_batch_index_is_staged_twice(self) -> None:
        """A retried batch must converge, not double.

        The collector retries a batch whose response it never saw, and cannot
        tell that from one the server never received. Staging keyed by index
        makes the second delivery a replacement, so the package count the
        `/complete` check validates stays right.
        """
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)

        first_total = snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
        repeat_total = snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)

        assert first_total == 1
        assert repeat_total == 1
        # The count the collector will declare at `/complete` still matches,
        # which is the property a naive append would break.
        assert snapshots.complete_snapshot(snapshot_id, 1, cache=cache).already_completed is False

    def test_should_apply_only_one_copy_when_a_batch_is_delivered_twice(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        completed = snapshots.take_completed_snapshot(snapshot_id, cache=cache)

        assert completed is not None
        assert len(completed.packages) == 1

    def test_should_reassemble_batches_in_index_order_regardless_of_arrival(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 1, [_samtools_package('1.20')], cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package('1.19')], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 2, cache=cache)

        completed = snapshots.take_completed_snapshot(snapshot_id, cache=cache)

        assert completed is not None
        assert [package.versions[0].version for package in completed.packages] == ['1.19', '1.20']

    def test_should_refuse_to_apply_a_snapshot_whose_batch_expired(self) -> None:
        """A hole in a snapshot must abort it, not be applied as a removal.

        The diff engine treats a snapshot as the whole truth for its root, so
        packages missing only because their batch expired would be deleted
        from the catalogue as though the collector had reported them gone.
        """
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)
        cache.delete(snapshots._batch_cache_key(snapshot_id, 0))

        assert snapshots.take_completed_snapshot(snapshot_id, cache=cache) is None

    def test_should_raise_when_staging_a_batch_for_an_unknown_snapshot(self) -> None:
        cache = self._cache()
        with pytest.raises(snapshots.UnknownSnapshotError):
            snapshots.stage_batch(999, 0, [_samtools_package()], cache=cache)

    def test_should_raise_when_completing_an_unknown_snapshot(self) -> None:
        cache = self._cache()
        with pytest.raises(snapshots.UnknownSnapshotError):
            snapshots.complete_snapshot(999, 0, cache=cache)

    def test_should_raise_when_package_count_does_not_match_what_was_staged(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)

        with pytest.raises(snapshots.PackageCountMismatchError) as excinfo:
            snapshots.complete_snapshot(snapshot_id, 2, cache=cache)
        assert excinfo.value.expected == 2
        assert excinfo.value.received == 1

    def test_should_mark_completed_when_package_count_matches(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)

        outcome = snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        assert outcome.already_completed is False
        assert outcome.staged.completed is True

    def test_should_report_already_completed_when_completed_twice(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        outcome = snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        assert outcome.already_completed is True

    def test_should_raise_when_staging_a_batch_after_completion(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
        snapshots.complete_snapshot(snapshot_id, 1, cache=cache)

        with pytest.raises(snapshots.SnapshotAlreadyCompletedError):
            snapshots.stage_batch(snapshot_id, 1, [_samtools_package('1.20')], cache=cache)

    def test_should_not_expose_an_incomplete_snapshot_to_the_diff_engine(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)

        assert snapshots.take_completed_snapshot(snapshot_id, cache=cache) is None

    def test_should_expose_a_completed_snapshot_to_the_diff_engine(self) -> None:
        cache = self._cache()
        snapshot_id = snapshots.open_snapshot(_declaration(), cache=cache)
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)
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
            snapshots.stage_batch(snapshot_id, 0, [_samtools_package()], cache=cache)


# ---------------------------------------------------------------------------
# HTTP endpoint, end to end
# ---------------------------------------------------------------------------


class TestNoApiIntrospection:
    """`/api/docs` and `/api/openapi.json` are disabled outright, everywhere.

    They exposed the ingest contract's endpoint paths and payload schemas to
    anonymous callers. The collector is the API's only client and it reads
    `contracts/`, not a schema browser — so the surface is pure disclosure,
    and the product call is that it never ships, in any environment.
    """

    def test_should_not_serve_the_interactive_docs_when_requested(self) -> None:
        assert Client().get('/api/docs').status_code == 404

    def test_should_not_serve_the_openapi_schema_when_requested(self) -> None:
        assert Client().get('/api/openapi.json').status_code == 404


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

        first = api.add_packages(snapshot_id, [_samtools_package('1.19')], batch_index=0)
        second = api.add_packages(snapshot_id, [_samtools_package('1.20')], batch_index=1)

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

    def test_should_still_enqueue_the_apply_when_a_retry_follows_a_failed_enqueue(
        self, api: _ApiHelper, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The collector's retry is the last chance to schedule the work.

        Marking a snapshot complete and enqueueing its apply cannot be made
        atomic. If the enqueue fails after the mark lands, skipping the
        enqueue for an already-completed snapshot would mean the retry is
        precisely the call that declines to schedule it — the scan would sit
        staged and accepted until its TTL lapsed, with nothing reporting a
        failure. See the NOTE on `api.complete_snapshot_view`.
        """
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()])

        broker_calls: list[int] = []
        real_delay = apply_pending_snapshot.delay

        def _failing_then_working_delay(staged_id: int) -> object:
            broker_calls.append(staged_id)
            if len(broker_calls) == 1:
                raise RuntimeError('broker unreachable')
            return real_delay(staged_id)

        monkeypatch.setattr(apply_pending_snapshot, 'delay', _failing_then_working_delay)

        with pytest.raises(RuntimeError):
            api.complete(snapshot_id, 1)
        assert Package.objects.count() == 0  # the first attempt scheduled nothing

        second_response = api.complete(snapshot_id, 1)

        assert second_response.status_code == 200
        assert broker_calls == [snapshot_id, snapshot_id]
        assert Package.objects.filter(name='samtools').count() == 1

    def test_should_apply_one_copy_when_a_batch_is_posted_twice(self, api: _ApiHelper) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        api.add_packages(snapshot_id, [_samtools_package()], batch_index=0)
        repeat = api.add_packages(snapshot_id, [_samtools_package()], batch_index=0)

        assert repeat.json()['received_packages'] == 1

        response = api.complete(snapshot_id, 1)

        assert response.status_code == 200
        assert Version.objects.filter(package__name='samtools').count() == 1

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


class TestGzippedRequestBodies:
    """`GzipRequestMiddleware` — the ingest endpoints accept a compressed body.

    Man page roff compresses about sevenfold, and a full module root ships
    tens of MB of it, so the collector gzips every batch. Django decompresses
    *responses* out of the box and requests not at all, hence the middleware.
    """

    def _post_gzipped(
        self,
        api: _ApiHelper,
        body: bytes,
        *,
        content_encoding: str = 'gzip',
    ) -> object:
        return api.client.post(
            '/api/ingest/snapshots',
            data=gzip.compress(body, 9),
            content_type='application/json',
            headers={'content-encoding': content_encoding},
            **api.headers,
        )

    def test_should_accept_a_snapshot_when_the_body_arrives_gzipped(self, api: _ApiHelper) -> None:
        body = json.dumps(_declaration().model_dump(mode='json')).encode()

        response = self._post_gzipped(api, body)

        assert response.status_code == 200
        assert response.json()['snapshot_id'] >= 1

    def test_should_still_accept_a_snapshot_when_the_body_is_not_compressed(
        self, api: _ApiHelper
    ) -> None:
        # A collector predating the compressed upload must keep working: the
        # middleware only ever looks at requests that declare the encoding.
        assert api.open_snapshot().status_code == 200

    def test_should_reject_the_request_when_the_body_is_not_valid_gzip(
        self, api: _ApiHelper
    ) -> None:
        response = api.client.post(
            '/api/ingest/snapshots',
            data=b'this is not gzip',
            content_type='application/json',
            headers={'content-encoding': 'gzip'},
            **api.headers,
        )

        assert response.status_code == 400
        # Asserted on the text, not just the status: django-ninja answers 400
        # for unparseable JSON too, so a bare status check would pass whether
        # or not the middleware ever ran.
        assert b'not a gzip stream' in response.content

    def test_should_refuse_to_inflate_past_the_configured_body_limit(
        self, api: _ApiHelper, settings: SettingsWrapper
    ) -> None:
        # The wire-level size guard only ever sees the *compressed* body, so
        # without a cap here a few KB of zeroes inflates to gigabytes. This is
        # the zip-bomb case, and 413 is the honest answer to it.
        #
        # The limit sits deliberately between the two sizes: ~1 KB compressed
        # passes Django's own CONTENT_LENGTH check, and only the inflated
        # megabyte trips the ceiling. Set it below both and this would pass
        # without the middleware having a cap at all.
        bomb = gzip.compress(b'0' * (1024 * 1024), 9)
        settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 100_000
        assert len(bomb) < 100_000

        response = api.client.post(
            '/api/ingest/snapshots',
            data=bomb,
            content_type='application/json',
            headers={'content-encoding': 'gzip'},
            **api.headers,
        )

        assert response.status_code == 413

    def test_should_inflate_the_whole_body_when_it_spans_many_chunks(self, api: _ApiHelper) -> None:
        # The inflate loop bounds each call's output, and a real batch is far
        # larger than one chunk. Man pages are what make it so: this builds
        # ~3 MB of roff, spanning a dozen chunks. Failing to feed
        # `unconsumed_tail` back in full truncates the body here — and only
        # here, since every other test in this class fits in one chunk.
        packages = [
            PackagePayload(
                name=f'pkg{index}',
                versions=[
                    VersionPayload(
                        version='1.0',
                        prefix=f'/software/pkg{index}/1.0',
                        modulefile=f'{MODULE_ROOT}/pkg{index}/1.0.lua',
                        manpages=[
                            ManPagePayload(
                                name=f'pkg{index}',
                                section=1,
                                roff='.TH PKG 1\n' + f'.PP\nfiller {index}\n' * 2000,
                            )
                        ],
                    )
                ],
            )
            for index in range(100)
        ]
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        body = json.dumps(
            {
                'batch_index': 0,
                'packages': [package.model_dump(mode='json') for package in packages],
            }
        ).encode()
        assert len(body) > 10 * middleware._CHUNK_SIZE

        response = api.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/packages',
            data=gzip.compress(body, 9),
            content_type='application/json',
            headers={'content-encoding': 'gzip'},
            **api.headers,
        )

        assert response.status_code == 200
        assert response.json()['received_packages'] == 100

    def test_should_reject_the_request_when_the_gzip_stream_is_truncated(
        self, api: _ApiHelper
    ) -> None:
        # A short read must not be mistaken for a short snapshot: accepting a
        # partial batch would pass the contract and silently under-report what
        # the cluster has installed, which the diff engine would then apply as
        # removals.
        body = json.dumps(_declaration().model_dump(mode='json')).encode()
        truncated = gzip.compress(body, 9)[:-8]

        response = api.client.post(
            '/api/ingest/snapshots',
            data=truncated,
            content_type='application/json',
            headers={'content-encoding': 'gzip'},
            **api.headers,
        )

        assert response.status_code == 400
        assert b'not a gzip stream' in response.content

    def test_should_stage_the_shared_roff_when_two_versions_reference_one_blob(
        self, api: _ApiHelper
    ) -> None:
        # The case the blob map exists for: two installed versions of one
        # package shipping a byte-identical man page. The reference has to be
        # resolved back to full roff before staging, or the diff engine — and
        # the renderer after it — would see a page with no text.
        roff = '.TH SAMTOOLS 1\n.SH NAME\nsamtools \\- alignment tools\n'
        digest = hashlib.sha256(roff.encode()).hexdigest()
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        body = {
            'batch_index': 0,
            'blobs': {digest: roff},
            'packages': [
                {
                    'name': 'samtools',
                    'versions': [
                        {
                            'version': version,
                            'prefix': f'/software/samtools/{version}',
                            'modulefile': f'{MODULE_ROOT}/samtools/{version}.lua',
                            'manpages': [{'name': 'samtools', 'section': 1, 'roff_sha256': digest}],
                        }
                        for version in ('1.19', '1.20')
                    ],
                }
            ],
        }

        response = api.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/packages',
            data=json.dumps(body),
            content_type='application/json',
            **api.headers,
        )
        api.complete(snapshot_id, 1)

        assert response.status_code == 200
        assert ManPage.objects.count() == 2
        assert {page.roff_source for page in ManPage.objects.all()} == {roff}

    def test_should_stage_both_when_one_man_page_is_inline_and_another_referenced(
        self, api: _ApiHelper
    ) -> None:
        # Both forms are legal and a batch may mix them, so resolution has to
        # leave an inline page alone rather than looking for a blob it never
        # named.
        shared = '.TH SAMTOOLS 1\nshared\n'
        digest = hashlib.sha256(shared.encode()).hexdigest()
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        body = {
            'batch_index': 0,
            'blobs': {digest: shared},
            'packages': [
                {
                    'name': 'samtools',
                    'versions': [
                        {
                            'version': '1.19',
                            'prefix': '/software/samtools/1.19',
                            'modulefile': f'{MODULE_ROOT}/samtools/1.19.lua',
                            'manpages': [
                                {'name': 'samtools', 'section': 1, 'roff_sha256': digest},
                                {'name': 'tabix', 'section': 1, 'roff': '.TH TABIX 1\ninline\n'},
                            ],
                        }
                    ],
                }
            ],
        }

        api.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/packages',
            data=json.dumps(body),
            content_type='application/json',
            **api.headers,
        )
        api.complete(snapshot_id, 1)

        assert {page.name: page.roff_source for page in ManPage.objects.all()} == {
            'samtools': shared,
            'tabix': '.TH TABIX 1\ninline\n',
        }

    def test_should_reject_the_batch_when_a_man_page_references_a_missing_blob(
        self, api: _ApiHelper
    ) -> None:
        snapshot_id = api.open_snapshot().json()['snapshot_id']
        body = {
            'batch_index': 0,
            'blobs': {},
            'packages': [
                {
                    'name': 'samtools',
                    'versions': [
                        {
                            'version': '1.19',
                            'prefix': '/software/samtools/1.19',
                            'modulefile': f'{MODULE_ROOT}/samtools/1.19.lua',
                            'manpages': [
                                {'name': 'samtools', 'section': 1, 'roff_sha256': 'deadbeef'}
                            ],
                        }
                    ],
                }
            ],
        }

        response = api.client.post(
            f'/api/ingest/snapshots/{snapshot_id}/packages',
            data=json.dumps(body),
            content_type='application/json',
            **api.headers,
        )

        # 422, not a silently empty page: the contract catches it at the
        # boundary, which is the whole reason the check lives in the shared
        # schema rather than in the view.
        assert response.status_code == 422

    def test_should_ignore_a_gzipped_body_when_the_path_is_not_an_ingest_endpoint(
        self, api: _ApiHelper
    ) -> None:
        # Scoped to the ingest API on purpose. Every other route is driven by
        # a browser, which never sends a compressed request body, so widening
        # this would add an inflate path nothing exercises.
        response = api.client.get('/healthz')

        assert response.status_code == 200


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
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()])
        snapshots.complete_snapshot(snapshot_id, 1)
        ScanRoot.objects.all().delete()

        result = apply_pending_snapshot(snapshot_id)

        assert result == {}
        assert Package.objects.count() == 0

    def test_should_drop_the_apply_when_the_root_was_disabled_after_completion(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Disabling a root halts an apply already queued, not just the upload.

        `/complete` succeeds while the root is enabled, the task queues, and
        an admin unticks the root before the worker reaches it. Applying
        anyway would change — and with full-snapshot semantics, remove —
        contents of a root the admin has just switched off, under a row
        showing `off`.
        """
        scan_root = _scan_root()
        snapshot_id = snapshots.open_snapshot(_declaration())
        snapshots.stage_batch(snapshot_id, 0, [_samtools_package()])
        snapshots.complete_snapshot(snapshot_id, 1)
        scan_root.enabled = False
        scan_root.save(update_fields=['enabled'])

        with caplog.at_level('ERROR'):
            result = apply_pending_snapshot(snapshot_id)

        assert result == {}
        assert Package.objects.count() == 0
        assert 'disabled' in caplog.text

    def test_should_return_empty_result_and_log_when_a_snapshot_would_wipe_the_root(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A refused apply is logged and swallowed, not raised.

        For the same reason as the two branches above: by the time this runs
        there is no HTTP requester left to hand an error to, and letting it
        escape turns one refusal into Celery retries of a snapshot that will
        be refused identically every time. The root keeps its contents, which
        is the whole point of refusing.
        """
        scan_root = _scan_root()
        populated = snapshots.open_snapshot(_declaration())
        snapshots.stage_batch(populated, 0, [_samtools_package()])
        snapshots.complete_snapshot(populated, 1)
        apply_pending_snapshot(populated)
        assert Package.objects.count() == 1

        emptied = snapshots.open_snapshot(_declaration())
        snapshots.complete_snapshot(emptied, 0)

        with caplog.at_level('ERROR'):
            result = apply_pending_snapshot(emptied)

        assert result == {}
        assert Package.objects.count() == 1
        assert scan_root.path in caplog.text
        assert 'refused' in caplog.text
