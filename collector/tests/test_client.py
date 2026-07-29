"""Tests for the chunked snapshot upload client, against a mocked HTTP API via respx."""

import datetime as dt
import gzip
import json

import httpx
import pytest
import respx

from ilifu_collector.client import (
    DEFAULT_BATCH_SIZE,
    SnapshotClient,
    SnapshotUploadError,
)
from ilifu_contracts.snapshot import (
    ManPagePayload,
    PackagePayload,
    SnapshotOpen,
    VersionPayload,
)

BASE_URL = 'https://catalog.example.test'


def _package(name: str) -> PackagePayload:
    return PackagePayload(
        name=name,
        versions=[VersionPayload(version='1.0', prefix='/opt/x', modulefile='/opt/x/1.0.lua')],
    )


def _snapshot_open() -> SnapshotOpen:
    return SnapshotOpen(
        root='/apps/modulefiles',
        kind='module',
        scanned_at=dt.datetime.now(tz=dt.UTC),
        collector_version='0.1.0',
    )


@pytest.fixture
def client() -> SnapshotClient:
    return SnapshotClient(BASE_URL, token='secret-token', batch_size=2, backoff_seconds=0)


class TestSnapshotClient:
    @respx.mock
    def test_should_open_batch_and_complete_in_order_when_everything_succeeds(
        self, client: SnapshotClient
    ) -> None:
        open_route = respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 42})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/42/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        complete_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/42/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1, 'status': 'accepted'})
        )

        packages = [_package('blast'), _package('samtools'), _package('bwa')]
        acceptance = client.upload(_snapshot_open(), packages)

        assert acceptance.snapshot_id == 1
        assert acceptance.status == 'accepted'
        assert open_route.called
        # NOTE: batch_size=2 over 3 packages means two batch requests.
        assert batch_route.call_count == 2
        assert complete_route.called
        complete_body = gzip.decompress(complete_route.calls.last.request.content)
        assert json.loads(complete_body)['package_count'] == 3

    @respx.mock
    def test_should_send_the_bearer_token_on_every_request(self, client: SnapshotClient) -> None:
        open_route = respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/1/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/1/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1, 'status': 'accepted'})
        )

        client.upload(_snapshot_open(), [_package('blast')])

        assert open_route.calls.last.request.headers['Authorization'] == 'Bearer secret-token'

    @respx.mock
    def test_should_retry_a_batch_that_fails_transiently_then_succeed(
        self, client: SnapshotClient
    ) -> None:
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/1/packages').mock(
            side_effect=[
                httpx.Response(503, text='service unavailable'),
                httpx.Response(200, json={}),
            ]
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/1/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1, 'status': 'accepted'})
        )

        acceptance = client.upload(_snapshot_open(), [_package('blast')])

        assert acceptance.status == 'accepted'
        assert batch_route.call_count == 2

    @respx.mock
    def test_should_raise_snapshot_upload_error_when_retries_are_exhausted(
        self, client: SnapshotClient
    ) -> None:
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/1/packages').mock(
            return_value=httpx.Response(503, text='down')
        )

        with pytest.raises(SnapshotUploadError, match='failed after'):
            client.upload(_snapshot_open(), [_package('blast')])

    @respx.mock
    def test_should_raise_snapshot_upload_error_with_body_when_the_server_rejects_the_contract(
        self, client: SnapshotClient
    ) -> None:
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(422, json={'detail': 'bad root'})
        )

        with pytest.raises(SnapshotUploadError, match='bad root'):
            client.upload(_snapshot_open(), [_package('blast')])

    @respx.mock
    def test_should_retry_when_a_network_error_is_raised_then_succeed(
        self, client: SnapshotClient
    ) -> None:
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            side_effect=[httpx.ConnectError('boom'), httpx.Response(200, json={'snapshot_id': 7})]
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/7/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/7/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1, 'status': 'accepted'})
        )

        acceptance = client.upload(_snapshot_open(), [_package('blast')])

        assert acceptance.status == 'accepted'

    @respx.mock
    def test_should_raise_snapshot_upload_error_when_the_server_rejects_auth(
        self, client: SnapshotClient
    ) -> None:
        """A 4xx is this module's error type, not a leaked `httpx` one.

        This test previously pinned `httpx.HTTPStatusError`, which was the
        behaviour but contradicted the module's own promise to raise "a clear
        `SnapshotUploadError` (rather than a bare `httpx` exception)". It
        matters most for exactly this case: 401/403 is what a misconfigured or
        unscoped collector token produces, which is the failure an operator is
        most likely to meet and most able to fix.
        """
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(401, text='unauthorized')
        )

        with pytest.raises(SnapshotUploadError, match='unauthorized'):
            client.upload(_snapshot_open(), [_package('blast')])

    @respx.mock
    def test_should_not_retry_a_request_the_server_refused(self, client: SnapshotClient) -> None:
        """403 is a decision, not a blip — retrying it only delays the error."""
        open_route = respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(403, text='token not scoped to root')
        )

        with pytest.raises(SnapshotUploadError, match='not scoped'):
            client.upload(_snapshot_open(), [_package('blast')])

        assert open_route.call_count == 1

    @respx.mock
    def test_should_number_every_batch_so_a_retry_replaces_rather_than_appends(
        self, client: SnapshotClient
    ) -> None:
        """Each chunk carries its own index, and a retry re-sends the same one.

        Without the index the server can only append, so a batch whose
        response was lost is staged twice and the `/complete` package count
        fails the whole scan. `batch_size=2` against three packages gives two
        chunks; the first is made to fail once so its retry is observable.
        """
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 5})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/5/packages').mock(
            side_effect=[
                httpx.Response(503, text='service unavailable'),
                httpx.Response(200, json={}),
                httpx.Response(200, json={}),
            ]
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/5/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 5, 'status': 'accepted'})
        )

        client.upload(_snapshot_open(), [_package('blast'), _package('samtools'), _package('bwa')])

        sent = [json.loads(gzip.decompress(call.request.content)) for call in batch_route.calls]
        assert [body['batch_index'] for body in sent] == [0, 0, 1]
        assert [len(body['packages']) for body in sent] == [2, 2, 1]

    def test_should_default_to_a_batch_size_suited_to_the_full_scan_scale(self) -> None:
        assert DEFAULT_BATCH_SIZE == 50

    @respx.mock
    def test_should_gzip_every_request_body(self, client: SnapshotClient) -> None:
        open_route = respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 7})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/7/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        complete_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/7/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 7, 'status': 'accepted'})
        )

        client.upload(_snapshot_open(), [_package('blast')])

        for route in (open_route, batch_route, complete_route):
            request = route.calls.last.request
            assert request.headers['content-encoding'] == 'gzip'
            assert request.headers['content-type'] == 'application/json'
            # Round-trips: the header is only true if the bytes are.
            assert json.loads(gzip.decompress(request.content))

    @respx.mock
    def test_should_shrink_a_man_page_heavy_batch_when_it_compresses_the_body(
        self, client: SnapshotClient
    ) -> None:
        """The point of compressing at all, asserted rather than assumed.

        Roff is highly repetitive text: a real module root measures ~29 MB
        uncompressed and ~3.4 MB gzipped. If a refactor ever sent the body
        uncompressed again, every other assertion here would still hold —
        this is the one that would not.
        """
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 8})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/8/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/8/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 8, 'status': 'accepted'})
        )
        package = PackagePayload(
            name='openmpi',
            versions=[
                VersionPayload(
                    version='5.0.3',
                    prefix='/software/common/openmpi/5.0.3',
                    modulefile='/software/modules/common/openmpi/5.0.3.lua',
                    manpages=[
                        ManPagePayload(
                            name='mpirun',
                            section=1,
                            roff='.TH MPIRUN 1\n' + '.PP\nrun a program\n' * 5000,
                        )
                    ],
                )
            ],
        )

        client.upload(_snapshot_open(), [package])

        sent = batch_route.calls.last.request.content
        assert len(sent) < len(gzip.decompress(sent)) // 10

    @respx.mock
    def test_should_upload_a_single_batch_when_there_are_no_packages(
        self, client: SnapshotClient
    ) -> None:
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1})
        )
        complete_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/1/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 1, 'status': 'accepted'})
        )

        acceptance = client.upload(_snapshot_open(), [])

        assert acceptance.status == 'accepted'
        assert complete_route.called

    def test_should_close_the_underlying_http_client(self) -> None:
        underlying = httpx.Client(base_url=BASE_URL)
        owning_client = SnapshotClient(BASE_URL, token='t', client=underlying)

        owning_client.close()

        assert underlying.is_closed
