# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Check that every unit test the Linux job skips runs in the Windows job.

A test that Linux skips runs only where its platform or fixtures exist, and
the Windows job runs a selection of the suite rather than all of it. This
reads the JUnit results of both jobs, whatever the reason for each skip, and
fails for each test that Linux skipped and Windows did not run, unless
`ALLOWED` names it with the reason no CI job runs it. It also fails for an
`ALLOWED` entry that Linux no longer skips or that Windows runs, so the list
stays exact.

Usage: check-skipped-tests.py --linux LINUX.xml... --windows WINDOWS.xml...
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ALLOWED = {
    "tests.test_bootstrap_scripts::test_linux_local_discovery_uses_real_file_and_directory_admission"
    "[foreign-owner-True-False]": "Giving a file another owner needs root, which hosted Linux runners do not grant.",
    "tests.test_bootstrap_scripts::test_linux_local_discovery_uses_real_file_and_directory_admission"
    "[foreign-owner-True-True]": "Giving a file another owner needs root, which hosted Linux runners do not grant.",
    "tests.test_copilot_plugin::"
    "test_upgrade_skill_offers_its_saved_site_route_only_for_the_release_it_was_checked_against":
        "It reads the v1.0.0b6 tag, which no CI job fetches.",
}


def _cases(paths: list[Path]) -> list[ET.Element]:
    cases = []
    for path in paths:
        cases.extend(ET.parse(path).getroot().iter("testcase"))
    return cases


def _identity(case: ET.Element) -> str:
    classname = case.get("classname") or ""
    return f"{classname}::{case.get('name')}" if classname else case.get("name") or ""


def _skipped(case: ET.Element) -> bool:
    # pytest records an expected failure as skipped, but the test ran.
    skipped = case.find("skipped")
    return skipped is not None and skipped.get("type") != "pytest.xfail"


def uncovered(linux: list[ET.Element], windows: list[ET.Element]) -> tuple[list[str], list[str]]:
    """Return the skipped tests Windows did not run, and the stale `ALLOWED` entries."""
    skipped = {_identity(case) for case in linux if _skipped(case)}
    ran = {_identity(case) for case in windows if not _skipped(case)}

    def covered(test: str) -> bool:
        if test in ran:
            return True
        # A whole module skipped at collection is recorded under its dotted name alone.
        return "::" not in test and any(name.startswith(test + ".") or name.startswith(test + "::") for name in ran)

    missing = sorted(test for test in skipped if not covered(test) and test not in ALLOWED)
    stale = sorted(test for test in ALLOWED if test not in skipped or covered(test))
    return missing, stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--linux", type=Path, nargs="+", required=True)
    parser.add_argument("--windows", type=Path, nargs="+", required=True)
    arguments = parser.parse_args(argv)
    try:
        linux, windows = _cases(arguments.linux), _cases(arguments.windows)
    except (OSError, ET.ParseError):
        print("::error::The JUnit results of the Linux and Windows unit tests could not be read.")
        return 1
    if not linux or not windows:
        print("::error::The JUnit results of the Linux or Windows unit tests hold no tests.")
        return 1
    missing, stale = uncovered(linux, windows)
    lines = []
    if missing:
        lines.append(
            "::error::Each test below is skipped by the Linux unit tests and did not run on Windows. "
            "Add it to a Windows test step in .github/workflows/ci.yaml, or add it to ALLOWED in "
            "scripts/check-skipped-tests.py with the reason no CI job runs it."
        )
        lines.extend(f"  - {test}" for test in missing)
    if stale:
        lines.append(
            "::error::Remove each entry below from ALLOWED in scripts/check-skipped-tests.py, because "
            "Linux no longer skips it or Windows now runs it."
        )
        lines.extend(f"  - {test}" for test in stale)
    if not lines:
        lines.append("Every test that the Linux unit tests skip ran on Windows, except these that no CI job runs:")
        lines.extend(f"  - {test}: {reason}" for test, reason in sorted(ALLOWED.items()))
    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as output:
            output.write("## Linux skips run on Windows\n\n```text\n" + "\n".join(lines) + "\n```\n")
    return 1 if missing or stale else 0


if __name__ == "__main__":
    sys.exit(main())
