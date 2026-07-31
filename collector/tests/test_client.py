"""Tests for the chunked snapshot upload client, against a mocked HTTP API via respx."""

import datetime as dt
import gzip
import hashlib
import json

import httpx
import pytest
import respx

from ilifu_collector.client import (
    DEFAULT_BATCH_SIZE,
    SnapshotClient,
    SnapshotUploadError,
    _deduplicate_manpage_roff,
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

    def test_should_leave_a_man_page_alone_when_it_already_carries_a_digest(self) -> None:
        """Deduplication is a no-op on input that is already deduplicated.

        Tested directly rather than through `upload()` because it cannot be
        reached from there: `SnapshotBatch` refuses a reference the batch
        carries no blob for, so the request is rejected before it is sent.
        The branch still has to exist — both payload forms are legal, and a
        `roff` of None must not reach `.encode()`.
        """
        digest = hashlib.sha256(b'.TH SAMTOOLS 1\n').hexdigest()
        package = PackagePayload(
            name='samtools',
            versions=[
                VersionPayload(
                    version='1.19',
                    prefix='/software/samtools/1.19',
                    modulefile='/modules/samtools/1.19.lua',
                    manpages=[ManPagePayload(name='samtools', section=1, roff_sha256=digest)],
                )
            ],
        )

        deduplicated, blobs = _deduplicate_manpage_roff([package])

        assert blobs == {}
        assert deduplicated[0].versions[0].manpages[0].roff_sha256 == digest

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
    def test_should_send_a_shared_man_page_once_when_two_versions_carry_it(
        self, client: SnapshotClient
    ) -> None:
        """The saving compression cannot reach.

        Adjacent versions of a package ship near-identical man pages, and
        gzip's 32 KB window does not span the megabytes between two copies —
        so the deduplication has to happen in the payload. On the real cluster
        this is 37% of the raw roff.
        """
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 9})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/9/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/9/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 9, 'status': 'accepted'})
        )
        roff = '.TH SAMTOOLS 1\n.SH NAME\nsamtools \\- alignment tools\n'
        package = PackagePayload(
            name='samtools',
            versions=[
                VersionPayload(
                    version=version,
                    prefix=f'/software/samtools/{version}',
                    modulefile=f'/modules/samtools/{version}.lua',
                    manpages=[ManPagePayload(name='samtools', section=1, roff=roff)],
                )
                for version in ('1.19', '1.20', '1.21')
            ],
        )

        client.upload(_snapshot_open(), [package])

        body = json.loads(gzip.decompress(batch_route.calls.last.request.content))
        assert list(body['blobs'].values()) == [roff]
        digest = hashlib.sha256(roff.encode()).hexdigest()
        pages = [
            page for version in body['packages'][0]['versions'] for page in version['manpages']
        ]
        assert [page['roff_sha256'] for page in pages] == [digest] * 3
        assert [page['roff'] for page in pages] == [None] * 3

    @respx.mock
    def test_should_keep_distinct_man_pages_distinct_when_they_share_a_name(
        self, client: SnapshotClient
    ) -> None:
        # Deduplication is by content, never by name: two versions whose
        # `samtools.1` genuinely differs must both survive the round trip.
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 10})
        )
        batch_route = respx.post(f'{BASE_URL}/api/ingest/snapshots/10/packages').mock(
            return_value=httpx.Response(200, json={})
        )
        respx.post(f'{BASE_URL}/api/ingest/snapshots/10/complete').mock(
            return_value=httpx.Response(200, json={'snapshot_id': 10, 'status': 'accepted'})
        )
        package = PackagePayload(
            name='samtools',
            versions=[
                VersionPayload(
                    version=version,
                    prefix=f'/software/samtools/{version}',
                    modulefile=f'/modules/samtools/{version}.lua',
                    manpages=[
                        ManPagePayload(
                            name='samtools', section=1, roff=f'.TH SAMTOOLS 1\n{version}'
                        )
                    ],
                )
                for version in ('1.19', '1.20')
            ],
        )

        client.upload(_snapshot_open(), [package])

        body = json.loads(gzip.decompress(batch_route.calls.last.request.content))
        assert len(body['blobs']) == 2
        assert sorted(body['blobs'].values()) == [
            '.TH SAMTOOLS 1\n1.19',
            '.TH SAMTOOLS 1\n1.20',
        ]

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


class TestTransportRefusesUnsafeConfiguration:
    """Two failures a misconfigured `--api-base-url` produces, both quiet.

    The collector sends a bearer token and the whole catalogue of a cluster.
    Over `http://` both go in cleartext, and nothing said so.
    """

    def test_should_refuse_a_plaintext_base_url(self) -> None:
        with pytest.raises(SnapshotUploadError, match='https'):
            SnapshotClient('http://catalog.example.test', token='secret-token')

    def test_should_name_the_offending_url_when_it_refuses(self) -> None:
        with pytest.raises(SnapshotUploadError, match='catalog.example.test'):
            SnapshotClient('http://catalog.example.test', token='secret-token')

    def test_should_refuse_a_base_url_with_no_scheme_at_all(self) -> None:
        with pytest.raises(SnapshotUploadError, match='https'):
            SnapshotClient('catalog.example.test', token='secret-token')

    def test_should_allow_plaintext_to_localhost_for_development(self) -> None:
        """The dev stack is Caddy on :80, and it never leaves the machine."""
        SnapshotClient('http://localhost:8000', token='secret-token').close()
        SnapshotClient('http://127.0.0.1', token='secret-token').close()

    @pytest.mark.parametrize(
        'url',
        [
            'http://localhost:8000',
            'http://127.0.0.1',
            'http://[::1]:8000',
            'https://catalog.example.test',
        ],
    )
    def test_should_accept_each_form_the_docs_and_dev_stack_use(self, url: str) -> None:
        SnapshotClient(url, token='secret-token').close()

    @pytest.mark.parametrize(
        'url',
        [
            # Near-miss hostnames: every one of these is a remote host that a
            # substring or prefix match on "localhost" would wave through with
            # the bearer token attached.
            'http://localhost.evil.example',
            'http://127.0.0.1.evil.example',
            'http://localhost@evil.example/',
            # No host at all: httpx would refuse these later, after the scan.
            'https://',
            'https:///api',
        ],
    )
    def test_should_refuse_a_near_miss_or_hostless_url(self, url: str) -> None:
        with pytest.raises(SnapshotUploadError, match='refusing to upload'):
            SnapshotClient(url, token='secret-token')

    @pytest.mark.parametrize(
        'url',
        [
            # `urlsplit` itself raises `ValueError` on these — an unclosed
            # IPv6 bracket, and a netloc failing the NFKC safety check. The
            # guard must turn that into its own one-sentence refusal, not let
            # a `urllib.parse` traceback through (`cli.py` catches only
            # `SnapshotUploadError`, and `client.py` promises every failure
            # leaves the module as one).
            'https://[2001:db8::1:8000',
            'https://exa℀mple.com',
        ],
    )
    def test_should_refuse_a_url_urlsplit_cannot_parse(self, url: str) -> None:
        with pytest.raises(SnapshotUploadError, match='refusing to upload'):
            SnapshotClient(url, token='secret-token')

    def test_should_not_second_guess_an_injected_client(self) -> None:
        """A caller passing its own transport has already made the decision.

        This is the seam the whole test suite uses, so refusing here would
        make the guard untestable rather than safe.
        """
        SnapshotClient('http://anything', token='t', client=httpx.Client()).close()

    @respx.mock
    def test_should_treat_a_redirect_as_a_failure_rather_than_success(
        self, client: SnapshotClient
    ) -> None:
        """The bug this closes is silent data loss, not a rejected upload.

        `response.is_error` is false for 3xx, so a redirect used to fall
        through as success. `_post_batch` discards its response, so an
        `http://` base URL against a server that 301s to `https://` uploaded
        *nothing* for every batch and only surfaced at `/complete`, as a
        package-count mismatch that names neither redirects nor the scheme.
        """
        respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(301, headers={'Location': f'{BASE_URL}/elsewhere'})
        )

        with pytest.raises(SnapshotUploadError, match='redirect'):
            client.upload(_snapshot_open(), [])

    @respx.mock
    def test_should_not_retry_a_redirect(self, client: SnapshotClient) -> None:
        """A redirect is a configuration answer, not a blip."""
        route = respx.post(f'{BASE_URL}/api/ingest/snapshots').mock(
            return_value=httpx.Response(308, headers={'Location': f'{BASE_URL}/elsewhere'})
        )

        with pytest.raises(SnapshotUploadError):
            client.upload(_snapshot_open(), [])

        assert route.call_count == 1
