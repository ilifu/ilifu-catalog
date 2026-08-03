"""Tests for the ContainerRuntime protocol implementations.

`ApptainerRuntime` shells out to the real `apptainer` binary; its own tests
stub `subprocess.run` so they never require apptainer to be installed.
`FakeContainerRuntime` is the in-memory double that `containers.py`'s own
tests use instead.
"""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ilifu_collector.runtime import ApptainerRuntime, ContainerExecutionError, FakeContainerRuntime


class TestApptainerRuntime:
    def test_should_return_decoded_stdout_when_the_command_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        completed_process = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='/usr/bin\n', stderr=''
        )
        run_mock = Mock(return_value=completed_process)
        monkeypatch.setattr(subprocess, 'run', run_mock)

        runtime = ApptainerRuntime()
        output = runtime.exec_capture(Path('/images/blast.sif'), ('sh', '-c', 'echo $PATH'))

        assert output == '/usr/bin\n'
        run_mock.assert_called_once_with(
            ['apptainer', 'exec', '/images/blast.sif', 'sh', '-c', 'echo $PATH'],
            capture_output=True,
            text=True,
            check=False,
            timeout=60.0,
        )

    def test_should_pass_a_custom_timeout_when_one_is_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        completed_process = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        run_mock = Mock(return_value=completed_process)
        monkeypatch.setattr(subprocess, 'run', run_mock)

        ApptainerRuntime(timeout_seconds=7.5).exec_capture(Path('/images/blast.sif'), ('true',))

        assert run_mock.call_args.kwargs['timeout'] == 7.5

    def test_should_raise_container_execution_error_when_the_command_times_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hung image must cost one command's budget, not the watcher's life.

        `TimeoutExpired` is translated into the same `ContainerExecutionError`
        every caller in `containers.py` already logs and skips on, so a
        pathological image loses its own listing and the scan carries on.
        """
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(side_effect=subprocess.TimeoutExpired(cmd=['apptainer'], timeout=60.0)),
        )

        runtime = ApptainerRuntime()

        with pytest.raises(ContainerExecutionError, match='timed out after 60'):
            runtime.exec_capture(Path('/images/blast.sif'), ('sh', '-c', 'echo $PATH'))

    def test_should_raise_container_execution_error_when_the_command_exits_nonzero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        completed_process = subprocess.CompletedProcess(
            args=[], returncode=1, stdout='', stderr='no such file or directory'
        )
        monkeypatch.setattr(subprocess, 'run', Mock(return_value=completed_process))

        runtime = ApptainerRuntime()

        with pytest.raises(ContainerExecutionError, match='no such file or directory'):
            runtime.exec_capture(Path('/images/blast.sif'), ('cat', '/missing'))


class TestFakeContainerRuntime:
    def test_should_return_the_configured_response_when_the_command_matches(self) -> None:
        runtime = FakeContainerRuntime(
            {('/images/blast.sif', ('sh', '-c', 'echo $PATH')): '/opt/blast/bin\n'}
        )

        output = runtime.exec_capture(Path('/images/blast.sif'), ('sh', '-c', 'echo $PATH'))

        assert output == '/opt/blast/bin\n'

    def test_should_raise_container_execution_error_when_no_response_is_configured(self) -> None:
        runtime = FakeContainerRuntime({})

        with pytest.raises(ContainerExecutionError, match='no fake response configured'):
            runtime.exec_capture(Path('/images/blast.sif'), ('sh', '-c', 'echo $PATH'))
