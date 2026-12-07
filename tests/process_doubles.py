"""A child process stand-in for code that stops a process and waits for it."""

import signal
import subprocess

import pytest

from siteops import process_supervision

_POPEN = subprocess.Popen


class StubbornProcess:
    """A process that never finishes on its own and exits only on the stop requests it honors.

    `terminate` and a graceful signal record "stop", and `kill` or SIGKILL
    records "kill". A wait on the live process raises `TimeoutExpired` at once,
    as if its bound elapsed, and counts each wait without a bound, which a real
    process that ignores every request would never return from.
    """

    def __init__(self, honors, *, pid=None, stdout=None, stderr=None):
        self.honors, self.pid, self.stdout, self.stderr = honors, pid, stdout, stderr
        self.requests, self.unbounded_waits, self.returncode = [], 0, None

    def poll(self):
        return self.returncode

    def request(self, kind):
        self.requests.append(kind)
        if kind in self.honors:
            self.returncode = -9

    def terminate(self):
        self.request("stop")

    def kill(self):
        self.request("kill")

    def send_signal(self, signum):
        self.request("kill" if signum == getattr(signal, "SIGKILL", None) else "stop")

    def wait(self, timeout=None):
        if self.returncode is None:
            self.unbounded_waits += timeout is None
            raise subprocess.TimeoutExpired("stubborn process", timeout)
        return self.returncode


class _SupervisedDoubles:
    """Supervise a real process as production does, and a process double by its own kill and wait.

    A double has no operating system handle to place in a job or session, so
    stopping its tree ends the double alone, which is all a double can record.
    """

    def __init__(self, tree):
        self._tree = tree

    def popen_options(self):
        return self._tree.popen_options()

    def assign_and_resume(self, process):
        if isinstance(process, _POPEN):
            self._tree.assign_and_resume(process)

    def is_done(self, process):
        return self._tree.is_done(process) if isinstance(process, _POPEN) else process.poll() is not None

    def stop(self, process):
        if isinstance(process, _POPEN):
            self._tree.stop(process)
            return
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=process_supervision.STOP_SECONDS)
        except subprocess.TimeoutExpired:
            raise process_supervision.ProcessSupervisionError("The process double did not stop.") from None

    def close(self):
        self._tree.close()


@pytest.fixture(autouse=True)
def supervised_process_doubles(monkeypatch):
    """Let a process double stand in wherever production supervises a process tree."""
    create = process_supervision.process_tree
    monkeypatch.setattr(process_supervision, "process_tree", lambda: _SupervisedDoubles(create()))
