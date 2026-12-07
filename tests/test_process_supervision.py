"""Every Azure CLI call stops its whole process tree at its deadline, limit or interrupt."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from siteops import arm_resources_azure_cli, process_supervision
from siteops.arm_resources import ArmResourceError
from siteops.compilation import TemplateCompilationSession
from siteops.diagnostics import OTHER_FAILURE, ProviderFailure
from siteops.executor import ENGINE_TIMEOUT_SENTINEL, AzCliExecutor, _run_local_az
from siteops.runtime import RuntimePaths

# The base interpreter, because a virtual environment's launcher on Windows
# would add a process between the test and the launcher.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable
# Long enough for the child to start on a busy runner before the deadline.
TIMEOUT = 3

# Starts a child that beats into a file, then lives for argv[3] seconds. The
# child keeps the launcher's output pipes unless argv[4] is "detached", as the
# Python that `az.cmd` starts keeps the pipes of `cmd.exe`.
LAUNCHER = r"""
import subprocess, sys, time
streams = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if sys.argv[4] == "detached" else {}
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], stdin=subprocess.DEVNULL, **streams)
print("launched", flush=True)
time.sleep(float(sys.argv[3]))
"""
CHILD = r"""
import os, sys, time
beat, deadline = sys.argv[1], time.monotonic() + 60
while time.monotonic() < deadline and not os.path.exists(beat + ".stop"):
    with open(beat, "a") as stream:
        stream.write(".")
    time.sleep(0.05)
"""


def _beats(path: Path, *, within: float) -> bool:
    """Whether the heartbeat file grows within the given seconds."""

    def size():
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    deadline, first = time.monotonic() + within, size()
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if size() > first:
            return True
    return False


@pytest.fixture
def heartbeat(tmp_path):
    beat = tmp_path / "child.beat"
    yield beat
    # Releases any child a failed test left running.
    beat.with_name(beat.name + ".stop").write_text("")


def _launcher_arguments(beat: Path, lifetime: float, streams: str = "held") -> list[str]:
    return ["-c", LAUNCHER, CHILD, str(beat), str(lifetime), streams]


def _call_site(site: str, argv: list[str], timeout: int, tmp_path: Path):
    """Run `argv` through one production Azure CLI call site and return its outcome."""
    if site == "deployment":
        executor = AzCliExecutor(tmp_path, runtime_paths=RuntimePaths(temp_root=tmp_path / "scratch"))
        executor._az_path = argv[0]
        try:
            return executor._run_az(argv[1:], timeout=timeout)
        finally:
            executor.close()
    if site == "extension-probe":
        return _run_local_az(argv[0], argv[1:], timeout)
    if site == "compiler":
        try:
            return TemplateCompilationSession(timeout_seconds=timeout)._run(tuple(argv))
        except subprocess.TimeoutExpired as error:
            return error
    try:
        return arm_resources_azure_cli._run_az(argv, timeout=timeout)
    except ArmResourceError as error:
        return error


def _timed_out(site: str, outcome) -> bool:
    if site == "deployment":
        return (
            not outcome.success
            and outcome.stderr == ENGINE_TIMEOUT_SENTINEL.format(timeout=TIMEOUT)
            and outcome.diagnostic == ProviderFailure("timeout")
        )
    if site == "extension-probe":
        return outcome is None
    if site == "compiler":
        return isinstance(outcome, subprocess.TimeoutExpired)
    return isinstance(outcome, ArmResourceError) and outcome.code == "TIMEOUT"


SITES = ["deployment", "extension-probe", "compiler", "resource-read"]


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("lifetime", [30, 0], ids=["running-launcher", "exited-launcher"])
def test_a_timeout_returns_at_its_deadline_and_ends_the_child_holding_the_pipes(
    site, lifetime, heartbeat, tmp_path,
):
    started = time.monotonic()
    outcome = _call_site(site, [PYTHON, *_launcher_arguments(heartbeat, lifetime)], TIMEOUT, tmp_path)
    elapsed = time.monotonic() - started

    assert _timed_out(site, outcome)
    assert TIMEOUT - 0.1 <= elapsed < TIMEOUT + process_supervision.STOP_SECONDS + 3
    assert heartbeat.exists(), "the launcher's child never started"
    assert not _beats(heartbeat, within=1.5), "the child outlived the call"


@pytest.mark.parametrize("site", SITES)
def test_a_completed_call_ends_a_child_that_released_the_pipes(site, heartbeat, tmp_path):
    started = time.monotonic()
    outcome = _call_site(site, [PYTHON, *_launcher_arguments(heartbeat, 0.5, "detached")], 20, tmp_path)
    elapsed = time.monotonic() - started

    assert not _timed_out(site, outcome)
    if site == "deployment":
        assert outcome.success and outcome.stdout.strip() == "launched"
    elif site in {"extension-probe", "compiler"}:
        assert outcome.returncode == 0 and outcome.stdout.strip() == "launched"
    else:
        assert outcome == (0, b"launched" + os.linesep.encode(), b"")
    assert elapsed < 10
    assert not _beats(heartbeat, within=1.5), "the child outlived the call"


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launchers")
@pytest.mark.parametrize("site", ["deployment", "compiler"])
def test_a_batch_launcher_timeout_ends_the_program_it_started(site, heartbeat, tmp_path):
    # The shape of `az.cmd`: the command interpreter waits for the Python it starts.
    child = tmp_path / "child.py"
    child.write_text(CHILD, encoding="utf-8")
    launcher = tmp_path / "az.cmd"
    launcher.write_text(f'@echo off\n"{PYTHON}" "{child}" "{heartbeat}"\n', encoding="utf-8")

    started = time.monotonic()
    outcome = _call_site(site, [str(launcher), "deployment", "group", "show"], TIMEOUT, tmp_path)
    elapsed = time.monotonic() - started

    assert _timed_out(site, outcome)
    assert TIMEOUT - 0.1 <= elapsed < TIMEOUT + process_supervision.STOP_SECONDS + 3
    assert heartbeat.exists(), "the batch launcher's program never started"
    assert not _beats(heartbeat, within=1.5), "the program outlived the call"


def test_output_past_its_limit_stops_the_tree_and_names_the_stream(heartbeat):
    script = "import sys; sys.stderr.write('e' * 4096); sys.stderr.flush()\n" + LAUNCHER
    with pytest.raises(process_supervision.OutputLimitError) as error:
        process_supervision.run(
            [PYTHON, "-c", script, CHILD, str(heartbeat), "30", "held"],
            timeout=20, env=None, stdout_limit=1024 * 1024, stderr_limit=1024, tool="Azure CLI",
        )
    assert error.value.stream == "standard error" and error.value.limit == 1024
    assert str(error.value) == (
        "Site Ops stopped Azure CLI and every process it started because it wrote more than "
        "1024 bytes to standard error."
    )
    assert not _beats(heartbeat, within=1.5)


def test_azure_cli_output_past_its_limit_fails_the_call_without_partial_output(tmp_path, monkeypatch):
    monkeypatch.setattr(process_supervision, "TEXT_OUTPUT_LIMIT_BYTES", 4096)
    executor = AzCliExecutor(tmp_path, runtime_paths=RuntimePaths(temp_root=tmp_path / "scratch"))
    executor._az_path = PYTHON
    try:
        call = executor._run_az(["-c", "print('{' + ' ' * 8192 + '}')"], timeout=20)
    finally:
        executor.close()
    assert not call.success and call.stdout == ""
    assert call.stderr == (
        "Site Ops stopped Azure CLI and every process it started because it wrote more than "
        "4096 bytes to standard output."
    )
    assert call.diagnostic == OTHER_FAILURE


@pytest.mark.parametrize("site", SITES)
def test_an_interrupt_ends_the_tree_and_still_propagates(site, heartbeat, tmp_path, monkeypatch):
    real_sleep = time.sleep

    class InterruptOnce:
        interrupted = False

        @staticmethod
        def monotonic():
            return time.monotonic()

        def sleep(self, seconds):
            if not self.interrupted and heartbeat.exists():
                self.interrupted = True
                raise KeyboardInterrupt
            real_sleep(seconds)

    clock = InterruptOnce()
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(KeyboardInterrupt):
        _call_site(site, [PYTHON, *_launcher_arguments(heartbeat, 30)], 30, tmp_path)
    assert clock.interrupted
    assert not _beats(heartbeat, within=1.5), "the child outlived the interrupted call"


class _HeldPipe:
    """A pipe that stays open until it is closed, like one a running child holds."""

    def __init__(self):
        self.released = threading.Event()

    def read(self, _size):
        self.released.wait()
        return b""

    def close(self):
        self.released.set()


class _Launcher:
    pid = 2**22 + 11

    def __init__(self):
        self.stdout, self.stderr = _HeldPipe(), _HeldPipe()
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class _Tree:
    def __init__(self, process, *, fails=False):
        self.process, self.fails, self.stopped = process, fails, False

    @staticmethod
    def popen_options():
        return {}

    def assign_and_resume(self, _process):
        pass

    def stop(self, process):
        self.stopped = True
        if self.fails:
            raise process_supervision.ProcessSupervisionError("The tree did not stop.")
        process.returncode = -9
        process.stdout.close()
        process.stderr.close()

    def close(self):
        pass


def test_an_interrupt_survives_a_tree_stop_that_fails(monkeypatch):
    launcher = _Launcher()
    tree = _Tree(launcher, fails=True)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.1)

    class Interrupting:
        @staticmethod
        def monotonic():
            return 0.0

        @staticmethod
        def sleep(_seconds):
            raise KeyboardInterrupt

    monkeypatch.setattr(process_supervision, "time", Interrupting)
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert tree.stopped
    launcher.stdout.close()
    launcher.stderr.close()


class _RecordingClock:
    """A clock that moves only when the code under test sleeps or starts a process."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append((self.now, seconds))
        self.now += seconds


def test_the_deadline_counts_startup_and_no_pause_passes_it(monkeypatch):
    clock = _RecordingClock()
    launcher = _Launcher()
    tree = _Tree(launcher)

    def start(*_args, **_kwargs):
        # Starting the process takes a little over half a second.
        clock.now += 0.505
        return launcher

    monkeypatch.setattr(process_supervision.subprocess, "Popen", start)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(["az"], timeout=2.0, env=None, stdout_limit=64, stderr_limit=64)

    assert clock.sleeps, "the call never waited"
    assert all(start < 2.0 for start, _ in clock.sleeps)
    assert all(start + seconds <= 2.0 + 1e-9 for start, seconds in clock.sleeps)
    assert clock.now == pytest.approx(2.0)
    assert tree.stopped


def test_a_deadline_already_passed_starts_nothing_it_waits_for(monkeypatch):
    clock = _RecordingClock()
    launcher = _Launcher()
    tree = _Tree(launcher)

    def start(*_args, **_kwargs):
        clock.now += 3.0
        return launcher

    monkeypatch.setattr(process_supervision.subprocess, "Popen", start)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(["az"], timeout=2.0, env=None, stdout_limit=64, stderr_limit=64)
    assert clock.sleeps == []
    assert tree.stopped


def test_a_process_the_system_cannot_start_is_a_start_failure(tmp_path):
    missing = tmp_path / "missing-az"
    with pytest.raises(process_supervision.ProcessStartError) as error:
        process_supervision.run([str(missing)], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert isinstance(error.value, OSError)


def test_every_azure_cli_call_site_uses_the_supervised_runner(tmp_path, monkeypatch):
    calls = []

    def record(argv, **options):
        calls.append((list(argv), options))
        return process_supervision.Completed(0, b'{"azure-cli": "2.87.0"}', b"")

    monkeypatch.setattr(process_supervision, "run", record)
    _call_site("deployment", ["az", "group", "show"], 60, tmp_path)
    _call_site("extension-probe", ["az", "extension", "show"], 20, tmp_path)
    _call_site("compiler", ["az", "version"], 300, tmp_path)
    _call_site("resource-read", ["az", "resource", "show"], 60, tmp_path)

    assert [argv for argv, _ in calls] == [
        ["az", "group", "show"], ["az", "extension", "show"], ["az", "version"], ["az", "resource", "show"],
    ]
    for _, options in calls:
        assert options["tool"] == "Azure CLI"
        assert "AZURE_HTTP_USER_AGENT" in options["env"]
    text = process_supervision.TEXT_OUTPUT_LIMIT_BYTES
    assert [(options["timeout"], options["stdout_limit"], options["stderr_limit"]) for _, options in calls] == [
        (60, text, text), (20, text, text), (300, text, text), (60, 2 * 1024 * 1024, 32 * 1024),
    ]


def test_tool_output_decodes_as_utf8_with_universal_newlines():
    assert process_supervision.decode_text(b"caf\xc3\xa9\r\nline\rend\xff") == "caf\u00e9\nline\nend\ufffd"


def test_a_timeout_carries_the_decoded_output_read_before_it(heartbeat):
    script = "print('partial\\r', flush=True)\n" + LAUNCHER
    with pytest.raises(subprocess.TimeoutExpired) as error:
        process_supervision.run_text(
            [PYTHON, "-c", script, CHILD, str(heartbeat), "30", "held"],
            timeout=TIMEOUT, env=None, tool="Azure CLI",
        )
    assert error.value.output.startswith("partial\n")
    assert not _beats(heartbeat, within=1.5)


def test_a_posix_tree_stop_signals_the_session_and_confirms_the_launcher(monkeypatch):
    launcher = _Launcher()
    signals = []

    def killpg(group, signum):
        signals.append((group, signum))
        launcher.returncode = -9

    # Replaces only the supervisor's `os` name, never the shared module.
    namespace = SimpleNamespace(**{**vars(os), "name": "posix", "killpg": killpg})
    monkeypatch.setattr(process_supervision, "os", namespace)
    monkeypatch.setattr(process_supervision.signal, "SIGKILL", 9, raising=False)
    group = process_supervision.process_tree()
    assert isinstance(group, process_supervision.PosixProcessGroup)
    assert group.popen_options() == {"start_new_session": True}
    group.stop(launcher)
    assert signals == [(launcher.pid, 9)]

    def refused(_group, _signum):
        raise PermissionError(1, "Operation not permitted")

    namespace.killpg = refused
    with pytest.raises(process_supervision.ProcessSupervisionError):
        group.stop(_Launcher())

    # A process ID that a started process cannot have signals nothing.
    namespace.killpg = killpg
    signals.clear()
    for pid in (0, 1, -5, MagicMock().pid):
        stranger = _Launcher()
        stranger.pid = pid
        with pytest.raises(process_supervision.ProcessSupervisionError):
            group.stop(stranger)
    assert signals == []


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_windows_job_starts_suspended_in_its_own_process_group():
    job = process_supervision.process_tree()
    try:
        assert isinstance(job, process_supervision.WindowsJob)
        assert job.popen_options() == {"creationflags": 0x00000004 | subprocess.CREATE_NEW_PROCESS_GROUP}
    finally:
        job.close()
