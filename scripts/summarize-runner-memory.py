# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Print the runner's memory state and out of memory kill counts after failed E2E tests.

The E2E workflow runs it when the tests fail, so a workload that the kernel or
systemd-oomd stopped can be told apart from one that failed by itself. It prints
fixed labels and numbers only: values from `/proc/meminfo`, `/proc/vmstat` and
`/proc/pressure/memory`, and counts of the kernel log and systemd-oomd lines
that report a kill, which it reads through `sudo -n journalctl`. A value that
cannot be read prints as `unavailable`. It always exits 0.
"""

import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

MEMINFO_FIELDS = ("MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree")
JOURNAL_SECONDS = 20
_KIB = re.compile(r"(\d+) kB", re.ASCII)
_PRESSURE = re.compile(
    r"(some|full) (avg10=\d+\.\d\d avg60=\d+\.\d\d avg300=\d+\.\d\d total=\d+)", re.ASCII
)
_COUNT = re.compile(r"\d+", re.ASCII)
# The kernel writes these when its out of memory killer stops a process, for the whole host and for
# one memory cgroup, such as a container that reached its limit.
_KERNEL_GLOBAL = "Out of memory: Killed process"
_KERNEL_CGROUP = "Memory cgroup out of memory: Killed process"
_OOMD_KILL = "Killed "


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def journal(args: list[str]) -> str | None:
    """The journal lines that `journalctl` prints for `args` in this boot, or None when unread."""
    try:
        result = subprocess.run(
            ["sudo", "-n", "journalctl", *args, "-b", "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=JOURNAL_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _count(text: str | None, matches: Callable[[str], bool]) -> str:
    return "unavailable" if text is None else str(sum(matches(line) for line in text.splitlines()))


def summary(proc: Path, read_journal: Callable[[list[str]], str | None]) -> list[str]:
    """The summary lines, from the `/proc` tree at `proc` and the journal `read_journal` returns."""
    memory = {}
    for line in _read(proc / "meminfo").splitlines():
        name, _, value = line.partition(":")
        match = _KIB.fullmatch(value.strip())
        if name in MEMINFO_FIELDS and match:
            memory[name] = f"{int(match[1]) // 1024}MiB"
    pressure = {}
    for line in _read(proc / "pressure" / "memory").splitlines():
        if match := _PRESSURE.fullmatch(line.strip()):
            pressure[match[1]] = match[2]
    vmstat = dict(line.split(" ", 1) for line in _read(proc / "vmstat").splitlines() if " " in line)
    kills = vmstat.get("oom_kill", "").strip()
    kernel = read_journal(["-k"])
    oomd = read_journal(["-u", "systemd-oomd"])
    return [
        "Runner memory: "
        + ", ".join(f"{name}={memory.get(name, 'unavailable')}" for name in MEMINFO_FIELDS)
        + ".",
        "Memory pressure: "
        + ", ".join(f"{kind} {pressure.get(kind, 'unavailable')}" for kind in ("some", "full"))
        + ".",
        "Out of memory kills since boot: "
        f"kernel={kills if _COUNT.fullmatch(kills) else 'unavailable'}, "
        f"kernelLogGlobal={_count(kernel, lambda line: _KERNEL_GLOBAL in line)}, "
        f"kernelLogCgroup={_count(kernel, lambda line: _KERNEL_CGROUP in line)}, "
        f"systemdOomd={_count(oomd, lambda line: line.startswith(_OOMD_KILL))}.",
    ]


def main() -> int:
    for line in summary(Path("/proc"), journal):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
