"""Tests for the ContainerRuntime protocol implementations.

`ApptainerRuntime` shells out to the real `apptainer` binary; its own tests
stub `subprocess.run` so they never require apptainer to be installed.
`FakeContainerRuntime` is the in-memory double that `containers.py`'s own
tests use instead.
"""

import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ilifu_collector.runtime import (
    DEFFILE_COMMAND,
    ApptainerNotAvailableError,
    ApptainerRuntime,
    ContainerExecutionError,
    FakeContainerRuntime,
    require_apptainer,
)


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
            encoding='utf-8',
            errors='replace',
            check=False,
            timeout=60.0,
        )

    def test_should_replace_invalid_bytes_when_the_image_emits_non_utf8_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A latin-1 DESCRIPTION inside an image must not abort the root's scan.

        Real subprocess, fake `apptainer`: a script on PATH emitting byte 0xE9
        (a latin-1 `é`, common in CRAN Author fields). Strict decoding would
        raise `UnicodeDecodeError` — a `ValueError` no caller catches, so one
        accented author name would kill the whole container root's scan.
        """
        fake_bin = tmp_path / 'bin'
        fake_bin.mkdir()
        fake_apptainer = fake_bin / 'apptainer'
        fake_apptainer.write_text('#!/bin/sh\nprintf "Auth\\351or"\n')
        fake_apptainer.chmod(0o755)
        monkeypatch.setenv('PATH', str(fake_bin))

        output = ApptainerRuntime().exec_capture(Path('/images/rocker.sif'), ('cat', '/x'))

        assert output == 'Auth�or'

    def test_should_raise_apptainer_not_available_when_the_binary_is_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing apptainer binary is a misconfiguration, not a bad image.

        `FileNotFoundError` is an `OSError`, and `containers.py` skips images
        on `OSError` — so without this translation a collector run on a node
        without apptainer silently uploads an empty snapshot and exits 0.
        """
        monkeypatch.setattr(
            subprocess, 'run', Mock(side_effect=FileNotFoundError(2, 'No such file or directory'))
        )

        with pytest.raises(ApptainerNotAvailableError, match='cannot run apptainer'):
            ApptainerRuntime().exec_capture(Path('/images/blast.sif'), ('true',))

    def test_should_raise_apptainer_not_available_when_the_binary_is_not_executable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess, 'run', Mock(side_effect=PermissionError(13, 'Permission denied'))
        )

        with pytest.raises(ApptainerNotAvailableError, match='cannot run apptainer'):
            ApptainerRuntime().exec_capture(Path('/images/blast.sif'), ('true',))

    def test_should_not_raise_apptainer_not_available_as_a_container_execution_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The two failures must stay distinguishable: an execution error costs
        one image its listing; an unavailable runtime must abort the scan."""
        monkeypatch.setattr(subprocess, 'run', Mock(side_effect=FileNotFoundError(2, 'nope')))

        with pytest.raises(ApptainerNotAvailableError) as caught:
            ApptainerRuntime().exec_capture(Path('/images/blast.sif'), ('true',))
        assert not isinstance(caught.value, ContainerExecutionError)
        assert not isinstance(caught.value, OSError)

    def test_should_raise_container_execution_error_when_the_spawn_fails_transiently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`fork()` returning EAGAIN says nothing about apptainer's existence.

        A container scan spawns one exec per PATH directory, per prefix find
        and per metadata file — hundreds for a conda image — so a busy login
        node can refuse one of them at random. Treating that as "apptainer is
        not installed" discards an almost-complete scan and reports a
        misconfiguration that does not exist.
        """
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(side_effect=BlockingIOError(11, 'Resource temporarily unavailable')),
        )

        with pytest.raises(ContainerExecutionError) as caught:
            ApptainerRuntime().exec_capture(Path('/images/blast.sif'), ('sh', '-c', 'echo $PATH'))

        assert '/images/blast.sif' in str(caught.value)
        assert 'echo $PATH' in str(caught.value)
        assert 'Resource temporarily unavailable' in str(caught.value)
        assert not isinstance(caught.value, ApptainerNotAvailableError)

    def test_should_raise_container_execution_error_when_the_descriptor_table_is_full(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(subprocess, 'run', Mock(side_effect=OSError(24, 'Too many open files')))

        with pytest.raises(ContainerExecutionError, match='Too many open files'):
            ApptainerRuntime().exec_capture(Path('/images/blast.sif'), ('true',))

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


class TestApptainerRuntimeInspectDeffile:
    def test_should_return_the_definition_file_when_inspect_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        completed_process = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='Bootstrap: docker\nFrom: ubuntu:22.04\n', stderr=''
        )
        run_mock = Mock(return_value=completed_process)
        monkeypatch.setattr(subprocess, 'run', run_mock)

        output = ApptainerRuntime().inspect_deffile(Path('/images/blast.sif'))

        assert output == 'Bootstrap: docker\nFrom: ubuntu:22.04\n'
        run_mock.assert_called_once_with(
            ['apptainer', 'inspect', '--deffile', '/images/blast.sif'],
            capture_output=True,
            encoding='utf-8',
            errors='replace',
            check=False,
            timeout=60.0,
        )

    def test_should_return_empty_output_when_the_image_records_no_definition_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exit 0 with empty stdout is apptainer's answer, not a failure.

        `apptainer inspect --deffile` prints the def file only when it finds
        one — the SIF deffile descriptor, else `/.singularity.d/Singularity`
        inside the image, both guarded — and exits 0 either way. Absence must
        come back as '' so the catalogue can state it as a fact.
        """
        completed_process = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='', stderr='WARNING: No SIF metadata partition\n'
        )
        monkeypatch.setattr(subprocess, 'run', Mock(return_value=completed_process))

        assert ApptainerRuntime().inspect_deffile(Path('/images/blast.sif')) == ''

    def test_should_raise_container_execution_error_when_inspect_exits_nonzero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        completed_process = subprocess.CompletedProcess(
            args=[], returncode=255, stdout='', stderr='FATAL: Failed to open image'
        )
        monkeypatch.setattr(subprocess, 'run', Mock(return_value=completed_process))

        with pytest.raises(ContainerExecutionError, match='Failed to open image'):
            ApptainerRuntime().inspect_deffile(Path('/images/blast.sif'))

    def test_should_raise_container_execution_error_when_inspect_times_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(side_effect=subprocess.TimeoutExpired(cmd=['apptainer'], timeout=60.0)),
        )

        with pytest.raises(ContainerExecutionError, match='timed out after 60'):
            ApptainerRuntime().inspect_deffile(Path('/images/blast.sif'))

    def test_should_raise_apptainer_not_available_when_the_binary_is_missing_for_inspect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess, 'run', Mock(side_effect=FileNotFoundError(2, 'No such file or directory'))
        )

        with pytest.raises(ApptainerNotAvailableError, match='cannot run apptainer'):
            ApptainerRuntime().inspect_deffile(Path('/images/blast.sif'))

    def test_should_raise_container_execution_error_when_the_inspect_spawn_fails_transiently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            subprocess,
            'run',
            Mock(side_effect=BlockingIOError(11, 'Resource temporarily unavailable')),
        )

        with pytest.raises(ContainerExecutionError, match='could not be started'):
            ApptainerRuntime().inspect_deffile(Path('/images/blast.sif'))

    def test_should_pass_the_configured_timeout_when_inspecting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        completed_process = subprocess.CompletedProcess(args=[], returncode=0, stdout='', stderr='')
        run_mock = Mock(return_value=completed_process)
        monkeypatch.setattr(subprocess, 'run', run_mock)

        ApptainerRuntime(timeout_seconds=7.5).inspect_deffile(Path('/images/blast.sif'))

        assert run_mock.call_args.kwargs['timeout'] == 7.5


class TestRequireApptainer:
    def test_should_return_quietly_when_apptainer_is_on_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The check's whole answer is whether it raises. It deliberately does
        not hand back the resolved path: `exec_capture` re-resolves the bare
        name, so the binary validated here need not be the one that runs."""
        monkeypatch.setattr(shutil, 'which', lambda name: '/usr/bin/apptainer')

        assert require_apptainer() is None

    def test_should_raise_apptainer_not_available_when_nothing_is_on_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(shutil, 'which', lambda name: None)

        with pytest.raises(ApptainerNotAvailableError, match='apptainer was not found'):
            require_apptainer()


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

    def test_should_return_the_configured_definition_file_when_one_is_mapped(self) -> None:
        runtime = FakeContainerRuntime(
            {('/images/blast.sif', DEFFILE_COMMAND): 'Bootstrap: docker\n'}
        )

        assert runtime.inspect_deffile(Path('/images/blast.sif')) == 'Bootstrap: docker\n'

    def test_should_answer_no_definition_file_when_none_is_mapped(self) -> None:
        """Unlike `exec_capture`, an unmapped image answers '', not an error.

        Real apptainer answers exit 0 with empty stdout for an image built
        without a def file, so '' is a healthy image's reply — and the default
        every existing test map, written before def files were collected,
        should get without being marked degraded.
        """
        assert FakeContainerRuntime({}).inspect_deffile(Path('/images/blast.sif')) == ''
