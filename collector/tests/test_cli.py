"""Tests for the collector CLI: `scan` (one pass) and `watch` (debounced rescan)."""

import datetime as dt
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from typer.testing import CliRunner

from ilifu_collector.cli import _DebouncedRescanHandler, _watch_loop, app, run_scan
from ilifu_collector.lmod import LmodNotAvailableError
from ilifu_contracts.snapshot import PackagePayload, SnapshotAccepted

runner = CliRunner()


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

        def _fake_scan_container_root(root: Path, runtime: object) -> list[PackagePayload]:
            calls.append((root, runtime))
            return []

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


class TestScanCommand:
    def test_should_print_the_result_when_the_scan_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            'ilifu_collector.cli.run_scan',
            lambda *args, **kwargs: SnapshotAccepted(snapshot_id=7),
        )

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
        fake_observer.schedule.assert_called_once()
        fake_observer.start.assert_called_once()
        fake_observer.stop.assert_called_once()
        fake_observer.join.assert_called_once()
        assert len(watch_loop_calls) == 1

    def test_should_run_scan_and_log_the_result_when_the_watch_loop_settles(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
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
