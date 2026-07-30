"""The one test that drives the real collector client against the real API.

Every other test on either side of the ingest boundary stops at that
boundary: `collector/tests/test_client.py` mocks the HTTP responses it
expects the server to send, and `catalog/tests/test_ingest_api.py` asserts
what the endpoints return using Django's test client. Both can be green
while disagreeing about the wire format — which is exactly what happened:
`/complete` returned an acknowledgement (`snapshot_id` + `status`) while the
collector parsed the reply as a `SnapshotResult` of add/update/remove counts,
so every real scan applied its snapshot and *then* died parsing the response.

This test closes that gap by routing `httpx` — the transport
`SnapshotClient` actually uses — into Django's test client, so one
`SnapshotClient.upload()` call walks all three real endpoints, through real
authentication, into real `Package`/`Version` rows.

# NOTE: this is the one place a `catalog` test imports `ilifu_collector`.
# The architectural rule is one-directional (the collector must never import
# Django, enforced by `collector/tests/test_collector_package.py`); exercising
# the collector's client against the server is not a violation of it, and
# there is no other way to test the seam without a live socket.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from django.test import Client as DjangoTestClient

from ilifu_catalog.software.models import (
    Binary,
    CollectorToken,
    ManPage,
    Package,
    ScanRoot,
    SoftwareKind,
    Version,
)
from ilifu_collector.client import SnapshotClient
from ilifu_contracts.snapshot import (
    BinaryPayload,
    ManPagePayload,
    PackagePayload,
    SnapshotAccepted,
    SnapshotOpen,
    VersionPayload,
)

pytestmark = pytest.mark.django_db

MODULE_ROOT = '/software/modules'
SCANNED_AT = datetime(2026, 7, 28, 9, 0, tzinfo=UTC)


class _DjangoTestClientTransport(httpx.BaseTransport):
    """Routes `httpx` requests into Django's test client instead of a socket."""

    def __init__(self) -> None:
        self._django_client = DjangoTestClient()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # Content-Encoding is forwarded, not just Authorization: the collector
        # gzips every body and the server only inflates one that says so, so a
        # shim that dropped the header would test an uncompressed wire format
        # neither side actually uses — and would have kept passing when the
        # real transport started compressing.
        headers = {}
        if 'content-encoding' in request.headers:
            headers['content-encoding'] = request.headers['content-encoding']

        django_response = self._django_client.post(
            request.url.path,
            data=request.content,
            content_type=request.headers.get('content-type', 'application/json'),
            headers=headers,
            HTTP_AUTHORIZATION=request.headers.get('authorization', ''),
        )
        return httpx.Response(django_response.status_code, content=django_response.content)


@pytest.fixture
def collector_client() -> SnapshotClient:
    scan_root = ScanRoot.objects.create(path=MODULE_ROOT, kind=SoftwareKind.MODULE)
    token, raw_token = CollectorToken.issue(name='login-node-collector')
    token.allowed_roots.add(scan_root)
    return SnapshotClient(
        'http://testserver',
        client=httpx.Client(
            base_url='http://testserver',
            transport=_DjangoTestClientTransport(),
            headers={'Authorization': f'Bearer {raw_token}'},
        ),
        batch_size=1,
    )


def _declaration() -> SnapshotOpen:
    return SnapshotOpen(
        root=MODULE_ROOT, kind='module', scanned_at=SCANNED_AT, collector_version='1.2.3'
    )


def _package(name: str, version: str) -> PackagePayload:
    return PackagePayload(
        name=name,
        blurb=f'{name} does things',
        versions=[
            VersionPayload(
                version=version,
                prefix=f'/software/{name}/{version}',
                modulefile=f'{MODULE_ROOT}/{name}/{version}.lua',
                env={'PATH': [f'/software/{name}/{version}/bin']},
                binaries=[BinaryPayload(name=name, path=f'/software/{name}/{version}/bin/{name}')],
                manpages=[
                    ManPagePayload(name=name, section=1, roff=f'.TH {name.upper()} 1\n.SH NAME\n')
                ],
            )
        ],
    )


def test_should_apply_the_snapshot_when_the_real_client_uploads_to_the_real_api(
    collector_client: SnapshotClient,
) -> None:
    packages = [_package('samtools', '1.19'), _package('bcftools', '1.20')]

    acceptance = collector_client.upload(_declaration(), packages)

    assert isinstance(acceptance, SnapshotAccepted)
    assert acceptance.status == 'accepted'
    assert acceptance.snapshot_id >= 1
    assert set(Package.objects.values_list('name', flat=True)) == {'samtools', 'bcftools'}
    assert Version.objects.count() == 2
    assert Binary.objects.count() == 2
    assert ManPage.objects.count() == 2


def test_should_report_no_further_changes_when_the_real_client_uploads_twice(
    collector_client: SnapshotClient,
) -> None:
    packages = [_package('samtools', '1.19')]
    collector_client.upload(_declaration(), packages)

    collector_client.upload(_declaration(), packages)

    assert Package.objects.count() == 1
    assert Version.objects.count() == 1
