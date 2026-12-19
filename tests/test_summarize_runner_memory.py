"""The runner memory summary after failed E2E tests prints fixed labels and numbers only."""

import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = "private-cluster-value"


def _module():
    spec = importlib.util.spec_from_file_location(
        "summarize_runner_memory", ROOT / "scripts" / "summarize-runner-memory.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_summary_holds_fixed_labels_and_numbers(tmp_path):
    (tmp_path / "pressure").mkdir()
    for name, text in {
        "meminfo": (
            "MemTotal:       16384000 kB\nMemFree:          204800 kB\n"
            f"MemAvailable:    1048576 kB\n{PRIVATE}:  5 kB\nSwapTotal:  0 kB\nSwapFree: {PRIVATE}\n"
        ),
        "vmstat": f"nr_free_pages 1\noom_kill 3\n{PRIVATE} 4\n",
        # A line that does not match its format in full is not printed.
        "pressure/memory": (
            "some avg10=1.25 avg60=0.50 avg300=0.10 total=123456\n"
            f"full avg10=0.00 avg60=0.00 avg300=0.00 total=789 {PRIVATE}\n"
        ),
    }.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    journals = {
        "kernel": (
            f"Out of memory: Killed process 42 ({PRIVATE}) total-vm:1kB\n"
            f"Memory cgroup out of memory: Killed process 43 ({PRIVATE})\n"
            "Memory cgroup out of memory: Killed process 44 (opcplc)\n"
            f"{PRIVATE}\n"
        ),
        "oomd": f"Killed /system.slice/{PRIVATE}.service due to memory pressure\n{PRIVATE}\n",
    }

    lines = _module().summary(tmp_path, lambda args: journals["kernel" if "-k" in args else "oomd"])

    assert lines == [
        "Runner memory: MemTotal=16000MiB, MemAvailable=1024MiB, MemFree=200MiB, "
        "SwapTotal=0MiB, SwapFree=unavailable.",
        "Memory pressure: some avg10=1.25 avg60=0.50 avg300=0.10 total=123456, full unavailable.",
        "Out of memory kills since boot: kernel=3, kernelLogGlobal=1, kernelLogCgroup=2, "
        "systemdOomd=1.",
    ]


@pytest.mark.parametrize("outcome", ["missing", "timeout", "refused"])
def test_sources_that_cannot_be_read_print_as_unavailable(tmp_path, monkeypatch, outcome):
    module = _module()

    def run(*_args, **_kwargs):
        if outcome == "missing":
            raise FileNotFoundError("sudo")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired("sudo", 20)
        return SimpleNamespace(returncode=1, stdout=PRIVATE, stderr=PRIVATE)

    monkeypatch.setattr(
        module, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    )

    lines = module.summary(tmp_path / "missing", module.journal)

    assert lines == [
        "Runner memory: MemTotal=unavailable, MemAvailable=unavailable, MemFree=unavailable, "
        "SwapTotal=unavailable, SwapFree=unavailable.",
        "Memory pressure: some unavailable, full unavailable.",
        "Out of memory kills since boot: kernel=unavailable, kernelLogGlobal=unavailable, "
        "kernelLogCgroup=unavailable, systemdOomd=unavailable.",
    ]


def test_digits_outside_ascii_are_not_numbers(tmp_path):
    """Only the digits the kernel writes count, so a look-alike digit never reaches the log."""
    digits = "\u0661\u0660\u0662\u0664"
    (tmp_path / "pressure").mkdir()
    (tmp_path / "meminfo").write_text(f"MemTotal: {digits} kB\n", encoding="utf-8")
    (tmp_path / "vmstat").write_text("oom_kill \u0663\n", encoding="utf-8")
    (tmp_path / "pressure" / "memory").write_text(
        f"some avg10=\u0661.\u0662\u0665 avg60=0.00 avg300=0.00 total={digits}\n", encoding="utf-8"
    )

    lines = _module().summary(tmp_path, lambda _args: "")

    assert lines[0].startswith("Runner memory: MemTotal=unavailable,")
    assert lines[1] == "Memory pressure: some unavailable, full unavailable."
    assert lines[2].startswith("Out of memory kills since boot: kernel=unavailable,")
