"""Tests for the collector CLI: `scan` (one pass) and `watch` (debounced rescan)."""

import datetime as dt
import shutil
from pathlib import Path
from unittest.mock import ANY, Mock, call

import pytest
from typer.testing import CliRunner

from ilifu_collector.cli import _DebouncedRescanHandler, _watch_loop, app, run_scan
from ilifu_collector.containers import ContainerScanResult, UntrustworthyImageScanError
from ilifu_collector.lmod import LmodNotAvailableError
from ilifu_collector.runtime import ApptainerNotAvailableError
from ilifu_contracts.snapshot import PackagePayload, SnapshotAccepted

runner = CliRunner()


def _container_result(
    packages: list[PackagePayload] | None = None, degraded: frozenset[str] = frozenset()
) -> ContainerScanResult:
    """A scan result whose cacheable half is `packages` minus the degraded ones.

    The real scan loop builds the two lists side by side; here they are derived
    from `degraded` so a test can keep saying which image went wrong and let
    the rest follow.
    """
    scanned = packages or []
    cacheable = [
        package.model_copy(
            update={
                'versions': [
                    version for version in package.versions if version.image_path not in degraded
                ]
            }
        )
        for package in scanned
    ]
    return ContainerScanResult(
        packages=scanned,
        cacheable_packages=[package for package in cacheable if package.versions],
        degraded_image_paths=degraded,
    )


class TestRunScan:
    def test_should_scan_a_module_root_when_kind_is_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scanned_root: list[Path] = []

        def _fake_scan_module_root(root: Path, lmod: object) -> list[PackagePayload]:
            scanned_root.append(root)
            return []

        monkeypatch.setattr('ilifu_collector.cli.scan_module_root', _fake_scan_module_root)
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        result = run_scan(
            tmp_path,
            'module',
            'https://api.test',
            'token',
            50,
            clock=lambda: dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
            client_factory=lambda: fake_client,
        )

        assert scanned_root == [tmp_path]
        assert result.snapshot_id == 7
        fake_client.close.assert_called_once()

    def test_should_scan_a_container_root_when_kind_is_container(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []

        def _fake_scan_container_root(
            root: Path, runtime: object, previous_versions: object = None
        ) -> ContainerScanResult:
            calls.append((root, runtime))
            return _container_result()

        monkeypatch.setattr('ilifu_collector.cli.scan_container_root', _fake_scan_container_root)
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        run_scan(
            tmp_path,
            'container',
            'https://api.test',
            'token',
            50,
            client_factory=lambda: fake_client,
        )

        assert len(calls) == 1
        assert calls[0][0] == tmp_path

    def test_should_build_the_runtime_with_the_exec_timeout_when_kind_is_container(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured_runtimes = []

        def _fake_scan_container_root(
            root: Path, runtime: object, previous_versions: object = None
        ) -> ContainerScanResult:
            captured_runtimes.append(runtime)
            return _container_result()

        monkeypatch.setattr('ilifu_collector.cli.scan_container_root', _fake_scan_container_root)
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        run_scan(
            tmp_path,
            'container',
            'https://api.test',
            'token',
            50,
            exec_timeout=7.5,
            client_factory=lambda: fake_client,
        )

        assert captured_runtimes[0].timeout_seconds == 7.5

    def test_should_pass_the_cached_previous_scan_when_rescanning_a_container_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The digest-skip only engages if a prior scan reaches the scanner."""
        from ilifu_collector.snapshot_cache import save_scan
        from ilifu_contracts.snapshot import VersionPayload

        cached_version = VersionPayload(
            version='2.15.0',
            image_path='/images/blast/2.15.0.sif',
            image_digest='sha256:abc',
            env={},
        )
        cache_dir = tmp_path / 'cache'
        save_scan(
            tmp_path,
            'container',
            [PackagePayload(name='blast', versions=[cached_version])],
            cache_dir=cache_dir,
        )
        captured = {}

        def _fake_scan_container_root(
            root: Path, runtime: object, previous_versions: object = None
        ) -> ContainerScanResult:
            captured['previous_versions'] = previous_versions
            return _container_result()

        monkeypatch.setattr('ilifu_collector.cli.scan_container_root', _fake_scan_container_root)
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        run_scan(
            tmp_path,
            'container',
            'https://api.test',
            'token',
            50,
            cache_dir=cache_dir,
            client_factory=lambda: fake_client,
        )

        assert captured['previous_versions'] == {'/images/blast/2.15.0.sif': cached_version}

    def test_should_cache_the_scan_only_after_the_upload_is_accepted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An upload the server refused must not poison the next scan's
        previous-versions with payloads the server never received."""
        from ilifu_collector.snapshot_cache import load_previous_versions
        from ilifu_contracts.snapshot import VersionPayload

        scanned = [
            PackagePayload(
                name='blast',
                versions=[
                    VersionPayload(
                        version='2.15.0',
                        image_path='/images/blast/2.15.0.sif',
                        image_digest='sha256:abc',
                        env={},
                    )
                ],
            )
        ]
        monkeypatch.setattr(
            'ilifu_collector.cli.scan_container_root',
            lambda root, runtime, **kwargs: _container_result(scanned),
        )
        cache_dir = tmp_path / 'cache'
        failing_client = Mock()
        failing_client.upload.side_effect = RuntimeError('server said no')

        with pytest.raises(RuntimeError, match='server said no'):
            run_scan(
                tmp_path,
                'container',
                'https://api.test',
                'token',
                50,
                cache_dir=cache_dir,
                client_factory=lambda: failing_client,
            )

        assert load_previous_versions(tmp_path, 'container', cache_dir=cache_dir) == {}

        accepting_client = Mock()
        accepting_client.upload.return_value = SnapshotAccepted(snapshot_id=7)
        run_scan(
            tmp_path,
            'container',
            'https://api.test',
            'token',
            50,
            cache_dir=cache_dir,
            client_factory=lambda: accepting_client,
        )

        cached = load_previous_versions(tmp_path, 'container', cache_dir=cache_dir)
        assert set(cached) == {'/images/blast/2.15.0.sif'}

    def test_should_cache_only_the_cleanly_scanned_payloads_when_a_container_scan_degrades(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A degraded payload uploads (absence means removal) but never caches.

        Cached, it would satisfy the digest-skip on every later scan — a
        .sif's digest never changes — so one transient probe failure would
        blank the image in the catalogue permanently.
        """
        from ilifu_collector.snapshot_cache import load_previous_versions
        from ilifu_contracts.snapshot import VersionPayload

        degraded = VersionPayload(
            version='1.0', image_path='/images/blast/1.0.sif', image_digest='sha256:aaa', env={}
        )
        clean = VersionPayload(
            version='2.15.0',
            image_path='/images/blast/2.15.0.sif',
            image_digest='sha256:bbb',
            env={},
        )
        result = _container_result(
            [PackagePayload(name='blast', versions=[degraded, clean])],
            degraded=frozenset({'/images/blast/1.0.sif'}),
        )
        monkeypatch.setattr(
            'ilifu_collector.cli.scan_container_root', lambda root, runtime, **kwargs: result
        )
        cache_dir = tmp_path / 'cache'
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        run_scan(
            tmp_path,
            'container',
            'https://api.test',
            'token',
            50,
            cache_dir=cache_dir,
            client_factory=lambda: fake_client,
        )

        assert fake_client.upload.call_args.args[1] is result.packages
        cached = load_previous_versions(tmp_path, 'container', cache_dir=cache_dir)
        assert set(cached) == {'/images/blast/2.15.0.sif'}

    def test_should_keep_the_previous_scan_cache_when_a_container_scan_finds_no_packages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The server accepts an empty upload and refuses it later, in the
        background apply — so caching it would discard every payload the
        digest-skip needs on behalf of a snapshot that is about to be thrown
        away, and the next scan would re-probe the whole root."""
        from ilifu_collector.snapshot_cache import load_previous_versions, save_scan
        from ilifu_contracts.snapshot import VersionPayload

        cached_version = VersionPayload(
            version='2.15.0',
            image_path='/images/blast/2.15.0.sif',
            image_digest='sha256:abc',
            env={},
        )
        cache_dir = tmp_path / 'cache'
        save_scan(
            tmp_path,
            'container',
            [PackagePayload(name='blast', versions=[cached_version])],
            cache_dir=cache_dir,
        )
        monkeypatch.setattr(
            'ilifu_collector.cli.scan_container_root',
            lambda root, runtime, **kwargs: _container_result(),
        )
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        with caplog.at_level('WARNING'):
            run_scan(
                tmp_path,
                'container',
                'https://api.test',
                'token',
                50,
                cache_dir=cache_dir,
                client_factory=lambda: fake_client,
            )

        assert load_previous_versions(tmp_path, 'container', cache_dir=cache_dir) == {
            '/images/blast/2.15.0.sif': cached_version
        }
        assert 'not caching the empty scan' in caplog.text

    def test_should_warn_when_a_scan_finds_no_packages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Under full-snapshot semantics an empty upload means 'remove
        everything', and the server's total-wipe refusal happens in its
        background apply — invisible from the collector, which would
        otherwise print 'accepted' and exit 0."""
        monkeypatch.setattr('ilifu_collector.cli.scan_module_root', lambda root, lmod: [])
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        with caplog.at_level('WARNING'):
            run_scan(
                tmp_path,
                'module',
                'https://api.test',
                'token',
                50,
                client_factory=lambda: fake_client,
            )

        assert 'found no packages' in caplog.text

    def test_should_not_touch_the_cache_when_scanning_a_module_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`scan_module_root` takes no previous scan, so a module scan must
        neither read nor write cache files."""
        monkeypatch.setattr('ilifu_collector.cli.scan_module_root', lambda root, lmod: [])
        cache_dir = tmp_path / 'cache'
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        run_scan(
            tmp_path,
            'module',
            'https://api.test',
            'token',
            50,
            cache_dir=cache_dir,
            client_factory=lambda: fake_client,
        )

        assert not cache_dir.exists()

    def test_should_pass_the_cache_dir_through_when_scan_is_invoked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured_kwargs = {}

        def _fake_run_scan(*args: object, **kwargs: object) -> SnapshotAccepted:
            captured_kwargs.update(kwargs)
            return SnapshotAccepted(snapshot_id=7)

        monkeypatch.setattr('ilifu_collector.cli.run_scan', _fake_run_scan)

        # A module scan checks lmod up front (`_require_tool_for`), so a
        # CLI-wiring test has to say the tool is there — this host may have
        # lmod while CI's container does not.
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
                '--cache-dir',
                str(tmp_path / 'somewhere'),
            ],
        )

        assert invocation.exit_code == 0
        assert captured_kwargs['cache_dir'] == tmp_path / 'somewhere'

    def test_should_pass_the_exec_timeout_through_when_scan_is_invoked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured_kwargs = {}

        def _fake_run_scan(*args: object, **kwargs: object) -> SnapshotAccepted:
            captured_kwargs.update(kwargs)
            return SnapshotAccepted(snapshot_id=7)

        monkeypatch.setattr('ilifu_collector.cli.run_scan', _fake_run_scan)

        # A module scan checks lmod up front (`_require_tool_for`), so a
        # CLI-wiring test has to say the tool is there — this host may have
        # lmod while CI's container does not.
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
                '--exec-timeout',
                '7.5',
            ],
        )

        assert invocation.exit_code == 0
        assert captured_kwargs['exec_timeout'] == 7.5

    def test_should_pass_the_scanned_packages_to_the_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        packages = [PackagePayload(name='blast', versions=[])]
        monkeypatch.setattr('ilifu_collector.cli.scan_module_root', lambda root, lmod: packages)
        fake_client = Mock()
        fake_client.upload.return_value = SnapshotAccepted(snapshot_id=7)

        run_scan(
            tmp_path, 'module', 'https://api.test', 'token', 50, client_factory=lambda: fake_client
        )

        uploaded_packages = fake_client.upload.call_args.args[1]
        assert uploaded_packages is packages

    def test_should_close_the_client_even_when_upload_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr('ilifu_collector.cli.scan_module_root', lambda root, lmod: [])
        fake_client = Mock()
        fake_client.upload.side_effect = RuntimeError('boom')

        with pytest.raises(RuntimeError, match='boom'):
            run_scan(
                tmp_path,
                'module',
                'https://api.test',
                'token',
                50,
                client_factory=lambda: fake_client,
            )

        fake_client.close.assert_called_once()

    def test_should_upload_nothing_when_a_container_scan_refuses_to_misreport_an_image(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refusal is only worth anything if it reaches the operator unsent.

        `scan_container_root` stops rather than build a snapshot that would
        delete an image still on disk; if `run_scan` swallowed that, or built
        the client before the scan, the half-built snapshot would go up anyway
        — so this pins that no client is even constructed.
        """
        built_clients = []

        def _refuse(root: Path, runtime: object, previous_versions: object = None) -> object:
            raise UntrustworthyImageScanError('cannot scan container image /images/blast/2.sif')

        monkeypatch.setattr('ilifu_collector.cli.scan_container_root', _refuse)

        def _build_client() -> Mock:
            client = Mock()
            built_clients.append(client)
            return client

        with pytest.raises(UntrustworthyImageScanError, match='cannot scan container image'):
            run_scan(
                tmp_path,
                'container',
                'https://api.test',
                'token',
                50,
                client_factory=_build_client,
            )

        assert built_clients == []


class TestScanCommand:
    def test_should_print_the_result_when_the_scan_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: SnapshotAccepted(snapshot_id=7),
        )

        # A module scan checks lmod up front (`_require_tool_for`), so a
        # CLI-wiring test has to say the tool is there — this host may have
        # lmod while CI's container does not.
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code == 0
        assert 'snapshot 7 accepted' in invocation.stdout

    @pytest.mark.parametrize('command', ['scan', 'watch'])
    def test_should_refuse_a_plaintext_api_base_url_before_scanning_anything(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
    ) -> None:
        """Checked with `--kind`, not after the scan, and answered in one second.

        `SnapshotClient` refuses the URL on its own, but it is built only once
        the scan has finished — so without this check the operator waits out a
        full pass over the cluster before being told the URL was wrong from
        the start. `scanned` proves nothing was read.

        The watch-path stubs are what make the test able to fail: without
        them, deleting the URL check still exits non-zero on any machine
        without lmod (`find_lmod` raises first) with `scanned` trivially
        empty — and *hangs* on a cluster node, where the observer loop is
        real. Stubbed, a deleted check runs to a clean exit 0, so both
        assertions actually pin the refusal; the message check pins that it
        was the URL that was refused, not something upstream of it.
        """
        scanned = []
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: scanned.append(args) or SnapshotAccepted(snapshot_id=1),
        )
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)
        monkeypatch.setattr('ilifu_collector.cli.Observer', lambda: Mock())
        monkeypatch.setattr(
            'ilifu_collector.cli._watch_loop', lambda handler, poll_interval, sleep: None
        )

        invocation = runner.invoke(
            app,
            [
                command,
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'http://catalog.example.ac.za',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0
        assert scanned == []
        assert 'https' in invocation.output

    def test_should_allow_a_plaintext_api_base_url_pointing_at_localhost(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The documented `docker compose up` loop is Caddy on :80."""
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: SnapshotAccepted(snapshot_id=7),
        )

        # A module scan checks lmod up front (`_require_tool_for`), so a
        # CLI-wiring test has to say the tool is there — this host may have
        # lmod while CI's container does not.
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'http://localhost',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code == 0

    def test_should_explain_itself_when_lmod_is_not_installed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Running the collector on the wrong machine is a message, not a traceback.

        A container cannot see cluster storage and has no lmod, so "I ran it
        on the server" is the most likely way this fails — and the remedy is
        one sentence, which a stack trace buries.
        """

        def _no_lmod(*args: object, **kwargs: object) -> None:
            raise LmodNotAvailableError('lmod was not found: neither LMOD_CMD is set nor ...')

        monkeypatch.setattr('ilifu_collector.cli.run_scan', _no_lmod)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0
        assert 'lmod was not found' in invocation.output

    def test_should_reject_an_invalid_kind(self, tmp_path: Path) -> None:
        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'nonsense',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0

    def test_should_explain_itself_when_apptainer_is_not_installed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The container-kind twin of the lmod message: a node that cannot
        run apptainer is a misconfiguration answered in a sentence, not a
        traceback — and, since the OSError-swallowing fix, not a silently
        empty snapshot either."""

        def _no_apptainer(*args: object, **kwargs: object) -> None:
            raise ApptainerNotAvailableError('cannot run apptainer: [Errno 2] No such file')

        monkeypatch.setattr('ilifu_collector.cli.require_apptainer', lambda: None)
        monkeypatch.setattr('ilifu_collector.cli.run_scan', _no_apptainer)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'container',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0
        assert 'cannot run apptainer' in invocation.output

    def test_should_refuse_to_scan_a_container_root_without_apptainer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Checked up front, as `watch` checks it, because a container scan
        can reach the upload without ever running an exec: every image skipped
        at discovery, or every digest matching a warm cache. Left to the first
        exec, such a scan uploads a blank snapshot from a node with no
        apptainer and exits 0 — and the server's refusal of that wipe happens
        in a background apply this collector never sees. `scanned` proves
        nothing was read and nothing was uploaded.
        """
        scanned = []
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: scanned.append(args) or SnapshotAccepted(snapshot_id=1),
        )
        monkeypatch.setattr(shutil, 'which', lambda _name: None)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'container',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0
        assert scanned == []
        assert 'apptainer was not found' in invocation.output

    def test_should_report_a_refused_container_scan_as_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A scan that refused to misreport an image is a failed run.

        Non-zero so a systemd timer marks the unit failed instead of
        reporting a successful pass that uploaded nothing, and the message
        rather than a traceback because the remedy — delete the image if it
        is gone, rebuild it if it is broken — is a sentence. Deliberately not
        a `BadParameter`: every argument was correct.
        """

        def _refuse(*args: object, **kwargs: object) -> SnapshotAccepted:
            raise UntrustworthyImageScanError(
                'cannot scan container image /images/blast/2.15.0.sif: ...; '
                'nothing was uploaded and the catalogue is unchanged'
            )

        monkeypatch.setattr('ilifu_collector.cli.require_apptainer', lambda: None)
        monkeypatch.setattr('ilifu_collector.cli.run_scan', _refuse)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'container',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0
        assert 'the catalogue is unchanged' in invocation.output
        assert 'Traceback' not in invocation.output

    def test_should_scan_a_module_root_without_apptainer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `_require_tool_for` checks each kind's own tool and only that one, so
        # a login node with lmod and no apptainer scans the module tree
        # perfectly well: `which` finds nothing (no apptainer anywhere) while
        # the lmod check is satisfied.
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: SnapshotAccepted(snapshot_id=7),
        )
        monkeypatch.setattr(shutil, 'which', lambda _name: None)
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)

        invocation = runner.invoke(
            app,
            [
                'scan',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code == 0
        assert 'snapshot 7 accepted' in invocation.stdout


class TestDebouncedRescanHandler:
    def test_should_not_be_settled_before_any_event(self) -> None:
        handler = _DebouncedRescanHandler(Mock(), debounce_seconds=5.0, clock=lambda: 0.0)

        assert handler.settled() is False

    def test_should_not_be_settled_immediately_after_an_event(self) -> None:
        current_time = [100.0]
        handler = _DebouncedRescanHandler(
            Mock(), debounce_seconds=5.0, clock=lambda: current_time[0]
        )

        handler.on_any_event(Mock())
        current_time[0] += 1.0

        assert handler.settled() is False

    def test_should_be_settled_once_the_debounce_window_elapses(self) -> None:
        current_time = [100.0]
        handler = _DebouncedRescanHandler(
            Mock(), debounce_seconds=5.0, clock=lambda: current_time[0]
        )

        handler.on_any_event(Mock())
        current_time[0] += 5.0

        assert handler.settled() is True

    def test_should_invoke_the_callback_and_reset_when_maybe_rescan_fires(self) -> None:
        on_settled = Mock()
        current_time = [0.0]
        handler = _DebouncedRescanHandler(
            on_settled, debounce_seconds=1.0, clock=lambda: current_time[0]
        )
        handler.on_any_event(Mock())
        current_time[0] += 2.0

        fired = handler.maybe_rescan()

        assert fired is True
        on_settled.assert_called_once()
        assert handler.settled() is False

    def test_should_not_invoke_the_callback_when_not_yet_settled(self) -> None:
        on_settled = Mock()
        handler = _DebouncedRescanHandler(on_settled, debounce_seconds=5.0, clock=lambda: 0.0)

        fired = handler.maybe_rescan()

        assert fired is False
        on_settled.assert_not_called()


class TestWatchLoop:
    def test_should_call_maybe_rescan_once_per_iteration(self) -> None:
        handler = Mock()
        sleep = Mock()

        _watch_loop(handler, poll_interval=0.5, sleep=sleep, iterations=3)

        assert handler.maybe_rescan.call_count == 3
        sleep.assert_has_calls([call(0.5), call(0.5), call(0.5)])

    def test_should_log_and_keep_watching_when_a_rescan_fails(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A watcher exists precisely to survive between events.

        Every failure `run_scan` can raise is transient by nature — a spider
        timeout, an upload the API refused, an EACCES directory that appears
        during a deploy. Letting one escape ends the daemon; under the
        `Restart=on-failure` unit the deployment docs recommend, that turns a
        persistent condition into a crash loop rather than a logged problem.
        """
        handler = Mock()
        handler.maybe_rescan.side_effect = [OSError('storage went away'), True, True]

        _watch_loop(handler, poll_interval=0.5, sleep=Mock(), iterations=3)

        assert handler.maybe_rescan.call_count == 3
        assert 'storage went away' in caplog.text

    def test_should_keep_watching_when_a_rescan_refuses_to_misreport_an_image(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A refused container scan stops that rescan, not the watcher.

        `scan_container_root` now raises rather than blank or drop an image
        it cannot scan truthfully, and a broken image can sit on a root for
        days. The nightly timer is the backstop that reports the failure
        visibly; the daemon logs it and stays up for the event that fixes it.
        """
        handler = Mock()
        handler.maybe_rescan.side_effect = [
            UntrustworthyImageScanError('cannot scan container image /images/blast/2.sif'),
            True,
        ]

        _watch_loop(handler, poll_interval=0.5, sleep=Mock(), iterations=2)

        assert handler.maybe_rescan.call_count == 2
        assert 'cannot scan container image' in caplog.text

    def test_should_let_a_keyboard_interrupt_stop_the_loop(self) -> None:
        # Ctrl-C is how someone stops `watch` in a terminal, and swallowing it
        # would make the daemon unkillable by the one signal everybody tries
        # first. `KeyboardInterrupt` is not an `Exception`, so the catch does
        # not reach it — this pins that rather than leaving it to inheritance.
        handler = Mock()
        handler.maybe_rescan.side_effect = KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            _watch_loop(handler, poll_interval=0.5, sleep=Mock(), iterations=3)


class TestWatchCommand:
    def test_should_reject_an_invalid_kind(self, tmp_path: Path) -> None:
        invocation = runner.invoke(
            app,
            [
                'watch',
                '--root',
                str(tmp_path),
                '--kind',
                'nonsense',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
            ],
        )

        assert invocation.exit_code != 0

    def test_should_start_and_stop_an_observer_and_run_the_watch_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Stubbed rather than left to the host: `watch` now checks for lmod up
        # front, so without this the test asserts one thing on a cluster node
        # and another in a CI container — passing locally and failing in the
        # image, which is how it was found.
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)
        fake_observer = Mock()
        monkeypatch.setattr('ilifu_collector.cli.Observer', lambda: fake_observer)
        watch_loop_calls = []
        monkeypatch.setattr(
            'ilifu_collector.cli._watch_loop',
            lambda handler, poll_interval, sleep: watch_loop_calls.append(handler),
        )

        invocation = runner.invoke(
            app,
            [
                'watch',
                '--root',
                str(tmp_path),
                '--kind',
                'module',
                '--api-base-url',
                'https://api.test',
                '--token',
                'secret',
                '--debounce-seconds',
                '2.0',
            ],
        )

        assert invocation.exit_code == 0
        # `recursive=True` is load-bearing since discovery went recursive: it
        # is what makes a .sif landing at depth four trigger a rescan at all.
        fake_observer.schedule.assert_called_once_with(ANY, str(tmp_path), recursive=True)
        fake_observer.start.assert_called_once()
        fake_observer.stop.assert_called_once()
        fake_observer.join.assert_called_once()
        assert len(watch_loop_calls) == 1

    def test_should_run_scan_and_log_the_result_when_the_watch_loop_settles(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr('ilifu_collector.cli.find_lmod', lambda: None)
        monkeypatch.setattr('ilifu_collector.cli.Observer', lambda: Mock())
        monkeypatch.setattr(_DebouncedRescanHandler, 'settled', lambda self: True)
        monkeypatch.setattr(
            'ilifu_collector.cli._watch_loop',
            lambda handler, poll_interval, sleep: handler.maybe_rescan(),
        )
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: SnapshotAccepted(snapshot_id=7),
        )

        with caplog.at_level('INFO'):
            invocation = runner.invoke(
                app,
                [
                    'watch',
                    '--root',
                    str(tmp_path),
                    '--kind',
                    'module',
                    '--api-base-url',
                    'https://api.test',
                    '--token',
                    'secret',
                ],
            )

        assert invocation.exit_code == 0
        assert f'rescanning {tmp_path}' in caplog.text
        assert 'rescan uploaded: snapshot 7 accepted' in caplog.text


def test_should_refuse_to_start_watching_a_module_root_without_lmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`watch` checks for lmod up front, as `scan` already did.

    Not a duplicate of the `scan` check. `_watch_loop` deliberately swallows
    errors from a rescan so a transient failure cannot end the daemon — which
    means that without this, a missing lmod becomes a permanently
    misconfigured watcher logging the same traceback forever and never
    scanning anything. `ANSIBLE_DEPLOY.md` also documents `watch` as a
    systemd unit, where a traceback at the first filesystem event is a long
    way from whoever ran the command.
    """
    monkeypatch.delenv('LMOD_CMD', raising=False)
    monkeypatch.delenv('LMOD_DIR', raising=False)
    monkeypatch.setattr(shutil, 'which', lambda _name: None)

    invocation = runner.invoke(
        app,
        [
            'watch',
            '--root',
            str(tmp_path),
            '--kind',
            'module',
            '--api-base-url',
            'https://api.test',
            '--token',
            'secret',
        ],
    )

    assert invocation.exit_code != 0
    assert 'lmod was not found' in invocation.output


def test_should_start_watching_a_container_root_without_lmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The lmod guard is scoped to module roots: container scanning never
    # touches lmod, and refusing there would break the one kind that works on
    # a host with only apptainer — which is exactly what `which` fakes here.
    monkeypatch.delenv('LMOD_CMD', raising=False)
    monkeypatch.delenv('LMOD_DIR', raising=False)
    monkeypatch.setattr(
        shutil, 'which', lambda name: '/usr/bin/apptainer' if name == 'apptainer' else None
    )
    monkeypatch.setattr('ilifu_collector.cli.Observer', Mock())
    monkeypatch.setattr('ilifu_collector.cli._watch_loop', Mock())

    invocation = runner.invoke(
        app,
        [
            'watch',
            '--root',
            str(tmp_path),
            '--kind',
            'container',
            '--api-base-url',
            'https://api.test',
            '--token',
            'secret',
        ],
    )

    assert invocation.exit_code == 0


def test_should_refuse_to_start_watching_a_container_root_without_apptainer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container twin of the up-front lmod check, for the same reason:
    `_watch_loop` swallows rescan errors to survive transient failures, so
    without this a missing apptainer is a watcher that logs the same failure
    forever from a systemd unit nobody is reading."""
    monkeypatch.setattr(shutil, 'which', lambda _name: None)

    invocation = runner.invoke(
        app,
        [
            'watch',
            '--root',
            str(tmp_path),
            '--kind',
            'container',
            '--api-base-url',
            'https://api.test',
            '--token',
            'secret',
        ],
    )

    assert invocation.exit_code != 0
    assert 'apptainer was not found' in invocation.output
