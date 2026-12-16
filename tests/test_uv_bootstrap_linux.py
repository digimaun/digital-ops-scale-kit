"""Linux bootstrap coverage through native uv, managed CPython and the shipped helper."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from tests import native_bundle
from tests.install_skill import REFUSAL, path_advice
from tests.native_bundle import SUPPORTED_PYTHONS, publish_assets
from tests.native_bundle import bundle_factory as bundle_factory
from tests.native_uv_consumers import (
    LINUX_END_OF_LIFE_PYTHON_SHA256,
    LINUX_MOVED_PYTHON_SHA256,
    LINUX_PREVIOUS_PYTHON_SHA256,
    LINUX_PREVIOUS_UV_ARCHIVE_SHA256,
    LINUX_PYTHON_SHA256,
    LINUX_UV_ARCHIVE_SHA256,
    MANAGED_PYTHON,
    MOVED_PYTHON,
    PREVIOUS_PYTHON,
    _unavailable,
    native_uv,
)
from tests.shell_helpers import bash_path, required_bash

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bootstrap" / "siteops-bootstrap.sh"
HARNESS = ROOT / "tests" / "fixtures" / "bootstrap-harness.sh"
HELPER = ROOT / "scripts" / "siteops_distribution.py"
# The helper that v1.0.0b7 published, which takes only three installation values and checks only tools that uv
# 0.12.20 built, and the CPython releases that its bundles carried wheels for.
EARLIER_HELPER = ROOT / "tests" / "fixtures" / "compatibility" / "v1.0.0b7" / "siteops-install.py"
EARLIER_PYTHONS = ("3.10", "3.11", "3.12", "3.13", "3.14")
# The bootstrap that v1.0.0b7 published, unchanged.
EARLIER_BOOTSTRAP = ROOT / "tests" / "fixtures" / "compatibility" / "v1.0.0b7" / "siteops-bootstrap.sh"
linux_only = pytest.mark.skipif(
    sys.platform != "linux",
    reason="Requires native Linux ownership and executables.",
)
# The fixture command records its arguments, visible Python settings and PATH.
RECORDING_CLI = """import json
import os
import sys

from siteops import __version__


def main():
    arguments = sys.argv[1:]
    logs = os.environ.get("TEST_LOGS")
    if logs and os.path.isdir("/proc/self/fd"):
        # The installed command runs without the installation lock.
        for descriptor in os.listdir("/proc/self/fd"):
            try:
                held = os.readlink("/proc/self/fd/" + descriptor).endswith("/install.lock")
            except OSError:
                continue
            if held:
                with open(os.path.join(logs, "rejected"), "a", encoding="utf-8") as stream:
                    stream.write("siteops holds the installation lock\\n")
    record = os.environ.get("TEST_SITEOPS_LOG")
    if record:
        policy = None
        if arguments[:1] == ["--trust-policy"]:
            with open(arguments[1], encoding="utf-8") as stream:
                policy = json.load(stream)
        with open(record, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "arguments": arguments,
                "policy": policy,
                "python": sorted(name for name in os.environ if name.startswith("PYTHON")),
                "path": os.environ.get("PATH"),
            }) + "\\n")
    if arguments[:2] == ["source", "enroll"] and os.environ.get("TEST_ENROLL_FAIL"):
        sys.exit(3)
    if arguments == ["--version"]:
        print("siteops " + __version__)
"""


@pytest.fixture(scope="module")
def native_inputs(tmp_path_factory) -> dict[str, Path]:
    """Return the pinned uv archive and the exact managed CPython archive."""
    selected = {}
    for name, digest in (
        ("SITEOPS_TEST_UV_ARCHIVE", LINUX_UV_ARCHIVE_SHA256),
        ("SITEOPS_TEST_UV_PYTHON_ARCHIVE", LINUX_PYTHON_SHA256),
    ):
        value = os.environ.get(name)
        path = Path(value) if value else None
        if path is None or not path.is_file():
            _unavailable(f"{name} must name the pinned Linux archive.")
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            _unavailable(f"{name} differs from the pinned Linux archive.")
        selected[name] = path
    for tool in ("openssl", "python3", "tar"):
        if shutil.which(tool) is None:
            _unavailable(f"The Linux bootstrap harness needs {tool}.")
    # uv verifies a downloaded runtime against the digest it records for the build its download list
    # names, so the fixture archive must be that build.
    url = _pinned_python_url(selected["SITEOPS_TEST_UV_ARCHIVE"], tmp_path_factory.mktemp("pinned-uv"))
    build = f"/cpython-{MANAGED_PYTHON}%2B{PYTHON_BUILD}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
    if url is None or not url.endswith(build):
        pytest.fail(
            f"The pinned uv downloads CPython {MANAGED_PYTHON} from {url}, not the fixture build. "
            "Update the runtime fixture pins with the uv pin.",
        )
    return selected


# The python-build-standalone release of the pinned runtime fixtures.
PYTHON_BUILD = "20261201"


def _pinned_python_url(uv_archive: Path, directory: Path) -> str | None:
    """Return the download that the pinned uv's built-in list names for the pinned runtime."""
    executable = directory / "uv"
    with tarfile.open(uv_archive, "r:gz") as archive:
        executable.write_bytes(archive.extractfile("uv-x86_64-unknown-linux-gnu/uv").read())
    executable.chmod(0o700)
    result = subprocess.run(
        [str(executable), "python", "list", f"cpython-{MANAGED_PYTHON}-linux-x86_64-gnu", "--all-platforms",
         "--only-downloads", "--output-format", "json", "--no-config", "--offline"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(directory), "UV_CACHE_DIR": str(directory / "cache")},
        capture_output=True, text=True, timeout=60, check=False,
    )
    try:
        entries = json.loads(result.stdout) if result.returncode == 0 else []
    except ValueError:
        return None
    return entries[0].get("url") if len(entries) == 1 and isinstance(entries[0], dict) else None


@pytest.fixture
def published(bundle_factory, tmp_path, monkeypatch) -> tuple[Path, Path, Path, Path]:
    """Publish combined and independently versioned bundles with recording commands.

    The fourth is an earlier release that still carried wheels for CPython 3.10.
    """
    original = native_bundle.write_wheel

    def recording(path, **options):
        if options["name"] == "siteops":
            options["cli_source"] = RECORDING_CLI
        original(path, **options)

    monkeypatch.setattr(native_bundle, "write_wheel", recording)
    archives = []
    for number, source in ((1, "a"), (2, "b")):
        root, manifest = bundle_factory(number, source_sha=source * 40)
        archive, _ = publish_assets(root, manifest, tmp_path / f"release-{number}")
        archives.append(archive)
    root, manifest = bundle_factory(3, source_sha="d" * 40, version="1.2.3")
    archive, _ = publish_assets(root, manifest, tmp_path / "release-3")
    root, manifest = bundle_factory(
        4, source_sha="c" * 40, pythons=("3.10", *SUPPORTED_PYTHONS), requires_python=">=3.10",
    )
    legacy, _ = publish_assets(root, manifest, tmp_path / "release-4")
    return archives[0], archives[1], archive, legacy


def _harness(tmp_path, scenario, script, published, native_inputs, **extra):
    result = subprocess.run(
        [str(required_bash()), bash_path(HARNESS), bash_path(script), bash_path(HELPER)],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path / "runner"),
            "TMPDIR": str(tmp_path),
            "LC_ALL": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TEST_SCENARIO": scenario,
            "TEST_BUNDLE_ARCHIVE": str(published[0]),
            "TEST_REPLACEMENT_ARCHIVE": str(published[1]),
            "TEST_REFERENCED_ARCHIVE": str(published[2]),
            "TEST_LEGACY_ARCHIVE": str(published[3]),
            "TEST_UV_ARCHIVE": str(native_inputs["SITEOPS_TEST_UV_ARCHIVE"]),
            "TEST_PYTHON_ARCHIVE": str(native_inputs["SITEOPS_TEST_UV_PYTHON_ARCHIVE"]),
            **extra,
        },
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-8000:]
    assert f"Scenario {scenario} passed" in result.stdout


@linux_only
@pytest.mark.parametrize(
    "scenario",
    ["journey", "root", "storage", "policy", "tools", "runtime", "prerequisites", "content", "concurrent",
     "interrupt", "legacy-partial", "path", "enrollment"],
)
def test_linux_bootstrap_installs_through_native_uv_and_the_shipped_helper(
    tmp_path,
    published,
    native_inputs,
    scenario,
):
    _harness(tmp_path, scenario, SCRIPT, published, native_inputs)


@pytest.fixture(scope="module")
def previous_archives() -> dict[str, str]:
    """Return the uv and CPython archives that v1.0.0b7 bootstraps installed."""
    selected = {}
    for name, digest, setting in (
        ("SITEOPS_TEST_UV_PREVIOUS_ARCHIVE", LINUX_PREVIOUS_UV_ARCHIVE_SHA256, "TEST_PREVIOUS_UV_ARCHIVE"),
        ("SITEOPS_TEST_UV_PREVIOUS_PYTHON_ARCHIVE", LINUX_PREVIOUS_PYTHON_SHA256, "TEST_PREVIOUS_PYTHON_ARCHIVE"),
        ("SITEOPS_TEST_UV_MOVED_PYTHON_ARCHIVE", LINUX_MOVED_PYTHON_SHA256, "TEST_MOVED_PYTHON_ARCHIVE"),
    ):
        value = os.environ.get(name)
        path = Path(value) if value else None
        if path is None or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            _unavailable(f"{name} must name the previous pinned Linux archive.")
        selected[setting] = str(path)
    return selected


@pytest.fixture(scope="module")
def end_of_life_archives() -> dict[str, str]:
    """Return uv 0.12.20 and the CPython 3.10 release that it installs."""
    selected = {}
    for name, digest, setting in (
        ("SITEOPS_TEST_UV_PREVIOUS_ARCHIVE", LINUX_PREVIOUS_UV_ARCHIVE_SHA256, "TEST_PREVIOUS_UV_ARCHIVE"),
        ("SITEOPS_TEST_UV_END_OF_LIFE_PYTHON_ARCHIVE", LINUX_END_OF_LIFE_PYTHON_SHA256,
         "TEST_END_OF_LIFE_PYTHON_ARCHIVE"),
    ):
        value = os.environ.get(name)
        path = Path(value) if value else None
        if path is None or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            _unavailable(f"{name} must name the pinned Linux archive.")
        selected[setting] = str(path)
    return selected


@linux_only
def test_linux_end_of_life_installation_moves_to_the_pinned_runtime(
    tmp_path,
    published,
    native_inputs,
    end_of_life_archives,
):
    _harness(tmp_path, "end-of-life", SCRIPT, published, native_inputs, **end_of_life_archives)


@linux_only
def test_linux_existing_installation_moves_to_the_newest_patch_release(
    tmp_path,
    published,
    native_inputs,
    previous_archives,
):
    _harness(tmp_path, "previous", SCRIPT, published, native_inputs, **previous_archives)


@linux_only
def test_linux_engine_published_before_the_helper_interface_is_refused_before_the_installation_changes(
    tmp_path,
    published,
    native_inputs,
    bundle_factory,
):
    root, manifest = bundle_factory(
        5, source_sha="e" * 40, pythons=EARLIER_PYTHONS, requires_python=">=3.10",
        helper=EARLIER_HELPER.read_bytes().replace(b"\r\n", b"\n"),
    )
    earlier, _ = publish_assets(root, manifest, tmp_path / "release-5")
    _harness(tmp_path, "earlier-engine", SCRIPT, published, native_inputs, TEST_EARLIER_ARCHIVE=str(earlier))


@linux_only
def test_linux_bootstrap_names_why_a_mirrored_runtime_was_refused(
    tmp_path,
    published,
    native_inputs,
):
    _harness(tmp_path, "digest", SCRIPT, published, native_inputs)


def _fake_runtime(parent: Path, version: str, root: Path) -> None:
    """Write a concrete runtime whose interpreter records its use and reports its identity."""
    minor = version.rpartition(".")[0]
    concrete = parent / f"cpython-{version}-linux-x86_64-gnu"
    (concrete / "bin").mkdir(parents=True)
    for directory in (parent, concrete, concrete / "bin"):
        directory.chmod(0o755)
    executable = concrete / "bin" / f"python{minor}"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        f': > "{root}/ran-{version}"\n'
        f"printf 'cpython {version.replace('.', ' ')} True %s\\n' \"$0\"\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)


def _select_runtime(tmp_path: Path, run_uv: str) -> subprocess.CompletedProcess[str]:
    """Run the production runtime selection with a uv double and the fixture storage."""
    text = SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("writers_trusted", "trusted_parent", "admit_directory", "admit_file",
                 "admit_runtime_tree", "admit_tool_tree", "install_runtime", "runtime_command", "runtime_failure",
                 "provision_runtime", "admit_runtime", "admit_bound_runtime", "select_runtime",
                 "quoted", "removal_command", "incomplete_tool", "tool_review"):
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text)
        assert found, f"The production {name} function is missing."
        functions.append(found.group(0))
    script = tmp_path / "select.sh"
    script.write_text(
        'set -euo pipefail\numask 077\nuid="$(id -u)"\nprivate_gid=""\nuv="$TEST_ROOT/uv"\n'
        + "\n".join(functions)
        + r"""
fail() { printf 'FAIL: %s\n' "$1"; exit 1; }
stage() { printf 'STAGE: %s\n' "$1"; }
"""
        + run_uv
        + r"""
tools="$TEST_ROOT/tools"
bin="$TEST_ROOT/bin"
pydir="$TEST_ROOT/python"
staging="$TEST_ROOT/staging"
mkdir -p "$pydir"
mkdir -m 0700 "$staging"
select_runtime
printf 'SELECTED %s\n' "$python"
""",
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)], cwd=tmp_path, env={**os.environ, "TEST_ROOT": str(tmp_path)},
        capture_output=True, text=True, timeout=30,
    )


@linux_only
@pytest.mark.parametrize(("present", "bound", "expected"), [
    pytest.param(("3.10.20", PREVIOUS_PYTHON), None, MANAGED_PYTHON, id="new-beside-older"),
    pytest.param((PREVIOUS_PYTHON, MANAGED_PYTHON), None, MANAGED_PYTHON, id="new-beside-pinned"),
    pytest.param((PREVIOUS_PYTHON, MANAGED_PYTHON), PREVIOUS_PYTHON, PREVIOUS_PYTHON, id="bound-previous"),
    pytest.param(("3.10.20",), "3.10.20", "3.10.20", id="bound-end-of-life"),
])
def test_linux_new_installation_uses_only_the_pinned_runtime(tmp_path, present, bound, expected):
    tmp_path.chmod(0o700)
    pydir = tmp_path / "python"
    tools = tmp_path / "tools"
    source = tmp_path / "source"
    for version in present:
        _fake_runtime(pydir, version, tmp_path)
    _fake_runtime(source, MANAGED_PYTHON, tmp_path)
    tools.mkdir(mode=0o700)
    if bound:
        # Each directory is created with its mode, which a 0002 login umask would otherwise widen.
        tool = tools / "siteops"
        tool.mkdir(mode=0o700)
        (tool / "bin").mkdir(mode=0o700)
        configuration = tool / "pyvenv.cfg"
        configuration.write_text(
            f"home = {pydir}/cpython-{bound}-linux-x86_64-gnu/bin\nversion_info = {bound}\n",
            encoding="utf-8",
        )
        configuration.chmod(0o600)
        (tool / "bin" / "python").symlink_to(
            pydir / f"cpython-{bound}-linux-x86_64-gnu" / "bin" / f"python{bound.rpartition('.')[0]}",
        )
    # The download source holds only the pinned runtime.
    result = _select_runtime(tmp_path, r"""
run_uv() {
  printf '%s\n' "$*" >> "$TEST_ROOT/uv.log"
  cp -R -- "$TEST_ROOT/source/cpython-$3-linux-x86_64-gnu" "$pydir/"
}
""")
    assert result.returncode == 0, result.stdout + result.stderr
    minor = expected.rpartition(".")[0]
    assert f"SELECTED {pydir}/cpython-{expected}-linux-x86_64-gnu/bin/python{minor}" in result.stdout
    provisioned = MANAGED_PYTHON not in present and not bound
    log = tmp_path / "uv.log"
    assert log.exists() is provisioned
    if provisioned:
        assert log.read_text(encoding="utf-8") == f"python install {MANAGED_PYTHON} --no-bin --no-registry\n"
    assert {path.name for path in tmp_path.glob("ran-*")} == {f"ran-{expected}"}


@linux_only
@pytest.mark.parametrize(("report", "code"), [
    pytest.param(
        f"Downloading cpython-{MANAGED_PYTHON}-linux-x86_64-gnu (download) (24.1MiB)\n"
        f"error: Failed to install cpython-{MANAGED_PYTHON}-linux-x86_64-gnu\n"
        "  cause: Failed to extract archive: private-source-detail.tar.gz\n"
        "  cause: No space left on device (os error 28)",
        2,
        id="extraction",
    ),
    pytest.param("", 124, id="silent-timeout"),
    # Only a bounded part of uv's report is read.
    pytest.param(
        "x" * 70000 + "\n  cause: Failed to download https://private-source-detail.invalid/cpython.tar.gz\n",
        1,
        id="beyond-bound",
    ),
])
def test_linux_other_runtime_provisioning_failures_keep_the_runtime_remedies(tmp_path, report, code):
    tmp_path.chmod(0o700)
    (tmp_path / "tools").mkdir(mode=0o700)
    # An older managed runtime must not replace the refused download.
    _fake_runtime(tmp_path / "python", PREVIOUS_PYTHON, tmp_path)
    (tmp_path / "report").write_text(report, encoding="utf-8")
    result = _select_runtime(tmp_path, f'run_uv() {{ cat -- "$TEST_ROOT/report" >&2; return {code}; }}\n')
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == (
        f"FAIL: CPython {MANAGED_PYTHON} could not be provisioned through uv. Allow uv's runtime source, "
        "set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, or prepare the runtime yourself, then retry. To prepare "
        f"it, run: UV_PYTHON_INSTALL_DIR='{tmp_path}/python' '{tmp_path}/uv' python install {MANAGED_PYTHON} "
        "--no-bin --no-registry --no-config --system-certs"
    )
    assert "private-source-detail" not in result.stdout + result.stderr
    assert "SELECTED" not in result.stdout
    assert not list(tmp_path.glob("ran-*"))


def _guard(tmp_path: Path, body: str, *, private_group: bool) -> subprocess.CompletedProcess[str]:
    source = SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("writers_trusted", "trusted_parent", "admit_directory", "admit_file"):
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", source)
        assert found, f"The production {name} guard is missing."
        functions.append(found.group(0))
    script = tmp_path / "guard.sh"
    script.write_text(
        'set -euo pipefail\numask 077\nuid="$(id -u)"\n'
        + ('private_gid="$(id -g)"\n' if private_group else 'private_gid=""\n')
        + "\n".join(functions) + "\n" + body,
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )


@linux_only
@pytest.mark.parametrize(
    ("setup", "check", "accepted", "private_group"),
    [
        (
            "mkdir -m 0750 home; mkdir -m 0755 home/.local home/.local/share",
            'admit_directory "$PWD/home/.local/share/siteops" private',
            True,
            False,
        ),
        ("mkdir -m 1777 sticky", 'admit_directory "$PWD/sticky/siteops" private', True, False),
        ("mkdir -m 0755 existing", 'admit_directory "$PWD/existing" shared', True, False),
        ("mkdir -m 0755 existing", 'admit_directory "$PWD/existing" private', False, False),
        ("mkdir -m 0777 open", 'admit_directory "$PWD/open/siteops" private', False, False),
        ("mkdir -m 0770 group", 'admit_directory "$PWD/group/siteops" shared', False, False),
        # The user's private group adds no other writer; other write never passes.
        ("mkdir -m 0775 group", 'admit_directory "$PWD/group/siteops" private', True, True),
        ("mkdir -m 0775 group", 'admit_directory "$PWD/group" shared', True, True),
        ("mkdir -m 0757 open", 'admit_directory "$PWD/open/siteops" private', False, True),
        ("printf x > tool; chmod 0775 tool", 'admit_file "$PWD/tool"', True, True),
        ("printf x > tool; chmod 0775 tool", 'admit_file "$PWD/tool"', False, False),
        ("mkdir real; ln -s real alias", 'admit_directory "$PWD/alias/siteops" private', False, False),
        ("mkdir a", 'admit_directory "$PWD/a/../b" shared && [[ "$admitted" == "$PWD/b" ]]', True, False),
        ("", "admit_directory relative/siteops shared", False, False),
        ("", 'admit_directory "$PWD/line"$\'\\n\'"break" shared', False, False),
        ("", 'admit_file "$(readlink -e /usr/bin/env)"', True, False),
        ("printf x > tool; chmod 0755 tool", 'admit_file "$PWD/tool"', True, False),
        ("printf x > tool; chmod 0777 tool", 'admit_file "$PWD/tool"', False, True),
        ("printf x > tool; ln -s tool linked", 'admit_file "$PWD/linked"', False, False),
    ],
)
def test_linux_storage_guard_distinguishes_trusted_neighbors(
    tmp_path, setup, check, accepted, private_group,
):
    # Fix modes so a login umask such as 0002 cannot change the expected result.
    tmp_path.chmod(0o700)
    work = tmp_path / "work"
    work.mkdir()
    work.chmod(0o755)
    result = _guard(work, f"cd {bash_path(work)}\n{setup}\n{check}\necho ADMITTED\n", private_group=private_group)
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
    assert ("ADMITTED" in result.stdout) is accepted
    if not accepted:
        assert not (work / "open" / "siteops").exists()
        assert not (work / "real" / "siteops").exists()


def test_linux_bootstrap_admits_uv_storage_and_runtime_before_execution():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "python list" not in source
    runtime = re.search(r"(?ms)^prepare_runtime\(\) \{.*?^\}", source).group()
    assert runtime.index('admit_directory "${!name}" shared') < runtime.index("\n  select_uv\n")
    assert runtime.index("\n  select_uv\n") < runtime.index("\n  select_runtime\n")
    assert source.index("\nprepare_runtime\n") < source.index(
        'installer_helper="$(extract_installer_helper)"',
    )
    admission = source.split("admit_runtime() {", 1)[1].split("\n}\n", 1)[0]
    assert admission.index('admit_runtime_tree "$pydir/cpython-$version') < admission.index(
        'identity="$("$admitted_python" -I -S -B',
    )
    # Every managed interpreter runs first through that admission, and only there.
    assert source.count('-c \'import sys; print(sys.implementation.name') == 1
    selection = source.split("select_runtime() {", 1)[1].split("\n}\n", 1)[0]
    # The whole existing tool is admitted before the helper reads it.
    steps = ['"home = "*)', "admit_bound_runtime\n", 'admit_runtime "$bound_version"',
             'admit_tool_tree "$pydir/cpython-$bound_version-linux-x86_64-gnu"']
    assert [selection.index(step) for step in steps] == sorted(selection.index(step) for step in steps)
    main = source.split('installer_helper="$(extract_installer_helper)"', 1)[1]
    assert main.index('admit_file "$installer_helper" private') < main.index("\nselect_move\n") < main.index(
        "\ncheck_payload ",
    )
    # The installed tool is admitted again before its command runs.
    assert main.index("\ncheck_payload ") < main.index('admit_tool_tree "${python%/bin/*}"') < main.index(
        '"$siteops" --version',
    )
    # A rebuild that uv did not finish stops with the uninstall remedy, as the gate does.
    outcomes = main.split('case "$helper_status" in', 1)[1].split("\nesac\n", 1)[0]
    assert "5) incomplete_tool ;;" in outcomes and '*) fail "$(helper_failure)" ;;' in outcomes
    move = source.split("select_move() {", 1)[1].split("\n}\n", 1)[0]
    steps = ["selection", 'readlink -- "$bin/siteops"', "install_runtime", 'admit_runtime "$target"', "Moving"]
    assert [move.index(step) for step in steps] == sorted(move.index(step) for step in steps)


def _select_move(tmp_path: Path, bound: str, *, status: int = 0, replace: bool = False, install: str = "ok",
                 present: bool = False, exposed: str = "own", refusal: str = "",
                 command: bool = True) -> subprocess.CompletedProcess[str]:
    """Run the production move with a helper double, a uv double and fixture runtimes."""
    tmp_path.chmod(0o700)
    pydir = tmp_path / "python"
    tools = tmp_path / "tools"
    target = {"3.10": MANAGED_PYTHON, "3.11": MOVED_PYTHON, "3.12": "3.12.16", "3.13": "3.13.18",
              "3.14": MANAGED_PYTHON, "3.15": "3.15.2"}[
        bound.rpartition(".")[0]
    ]
    _fake_runtime(pydir, bound, tmp_path)
    if target:
        _fake_runtime(tmp_path / "source", target, tmp_path)
        if present:
            _fake_runtime(pydir, target, tmp_path)
    (tools / "siteops" / "bin").mkdir(parents=True, mode=0o700)
    if command:
        (tools / "siteops" / "bin" / "siteops").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "bin").mkdir(mode=0o700)
    if exposed == "own":
        (tmp_path / "bin" / "siteops").symlink_to(tools / "siteops" / "bin" / "siteops")
    elif exposed == "other":
        (tmp_path / "bin" / "siteops").symlink_to(tmp_path / "elsewhere" / "siteops")
    helper = tmp_path / "selection"
    helper.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{tmp_path}/selection.args"\n'
        f"printf '{refusal}' >&2\nexit {status}\n",
        encoding="utf-8",
    )
    helper.chmod(0o755)
    (tmp_path / "report").write_text(
        f"error: Failed to install cpython-{target}-linux-x86_64-gnu\n"
        "  cause: Failed to download https://private-source-detail.invalid/cpython.tar.gz\n",
        encoding="utf-8",
    )
    source = SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("writers_trusted", "trusted_parent", "admit_directory", "admit_file", "admit_runtime_tree",
                 "runtime_patch", "install_runtime", "runtime_command", "runtime_failure", "admit_runtime",
                 "select_move",
                 "check_payload", "helper_failure", "quoted", "removal_command", "incomplete_tool", "tool_review",
                 "unrecognized_tool"):
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", source)
        assert found, f"The production {name} function is missing."
        functions.append(found.group(0))
    script = tmp_path / "move.sh"
    script.write_text(
        'set -euo pipefail\numask 077\nuid="$(id -u)"\nprivate_gid=""\n'
        + "\n".join(functions)
        + r"""
fail() { printf 'FAIL: %s\n' "$1"; exit 1; }
stage() { printf 'STAGE: %s\n' "$1"; }
run_uv() {
  printf '%s\n' "$*" >> "$TEST_ROOT/uv.log"
  if [[ "$TEST_INSTALL" == ok ]]; then cp -R -- "$TEST_ROOT/source/cpython-$3-linux-x86_64-gnu" "$pydir/"
  else cat -- "$TEST_ROOT/report" >&2; return 2; fi
}
pydir="$TEST_ROOT/python"
tools="$TEST_ROOT/tools"
bin="$TEST_ROOT/bin"
uv="$TEST_ROOT/uv"
staging="$TEST_ROOT/staging"
mkdir -m 0700 "$staging"
bound_version="$TEST_BOUND"
bound_home="$pydir/cpython-$TEST_BOUND-linux-x86_64-gnu/bin"
python="$bound_home/python${TEST_BOUND%.*}"
installer_helper=helper.py
archive="$TEST_ROOT/siteops-install.zip"
bundle="$TEST_ROOT/bundle"
repository=example/publisher
engine_commit=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
engine_ref=refs/heads/main
replace="$TEST_REPLACE"
# The helper runs on the bound runtime, here a double that reports the selection status.
python="$TEST_ROOT/selection"
select_move
printf 'EARLIER %s\nPYTHON %s\n' "$earlier" "$python"
""",
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "TEST_ROOT": str(tmp_path), "TEST_BOUND": bound, "TEST_INSTALL": install,
             "TEST_REPLACE": "true" if replace else "false"},
    )


@linux_only
@pytest.mark.parametrize(("bound", "moved"), [
    pytest.param(PREVIOUS_PYTHON, MOVED_PYTHON, id="previous"),
    # Patch releases compare as numbers, so 9 is older than 18.
    pytest.param("3.11.9", MOVED_PYTHON, id="numeric"),
    pytest.param(MOVED_PYTHON, None, id="current"),
    pytest.param("3.14.11", None, id="newer"),
    # Site Ops needs Python 3.11 or newer, so 3.10 moves across minor versions to the pinned runtime.
    pytest.param("3.10.20", MANAGED_PYTHON, id="end-of-life"),
    pytest.param("3.15.0", "3.15.2", id="newest-minor"),
])
def test_linux_move_is_upward_to_the_table_patch_only(tmp_path, bound, moved):
    result = _select_move(tmp_path, bound)
    assert result.returncode == 0, result.stdout + result.stderr
    if moved is None:
        assert result.stdout.splitlines() == ["EARLIER -", f"PYTHON {tmp_path}/selection"]
        assert not (tmp_path / "selection.args").exists() and not (tmp_path / "uv.log").exists()
        return
    minor = moved.rpartition(".")[0]
    assert result.stdout.splitlines() == [
        f"STAGE: Provisioning uv-managed CPython {moved} without command aliases.",
        f"STAGE: Moving the existing Site Ops installation from CPython {bound} to {moved}.",
        f"EARLIER {tmp_path}/python/cpython-{bound}-linux-x86_64-gnu/bin",
        f"PYTHON {tmp_path}/python/cpython-{moved}-linux-x86_64-gnu/bin/python{minor}",
    ]
    assert (tmp_path / "selection.args").read_text(encoding="utf-8").splitlines() == [
        "-I", "-S", "-B", "-X", f"pycache_prefix={tmp_path}/staging/pycache", "helper.py", "selection",
        f"{tmp_path}/siteops-install.zip", f"{tmp_path}/bundle",
        "example/publisher", "a" * 40, "refs/heads/main", f"{tmp_path}/tools",
    ]
    assert (tmp_path / "uv.log").read_text(encoding="utf-8") == f"python install {moved} --no-bin --no-registry\n"
    assert {path.name for path in tmp_path.glob("ran-*")} == {f"ran-{moved}"}


def _removal(root: Path) -> str:
    """The removal command that a run prints, naming the tool and command directories that it resolved."""
    return f"UV_TOOL_DIR='{root}/tools' UV_TOOL_BIN_DIR='{root}/bin' '{root}/uv' tool uninstall siteops"


@linux_only
@pytest.mark.parametrize(("status", "replace", "expected"), [
    pytest.param(2, False, "FAIL: Another Site Ops selection is installed. Use --replace after review.", id="other"),
    pytest.param(2, True, None, id="other-replace"),
    pytest.param(4, True, "FAIL: The Site Ops tool in {root}/tools/siteops has Python startup files that its uv "
                 "release does not write. Review it, then run UV_TOOL_DIR='{root}/tools' UV_TOOL_BIN_DIR='{root}/bin' '{root}/uv' tool uninstall siteops and run this command again.", id="startup-replace"),
    pytest.param(5, True, "FAIL: The Site Ops tool in {root}/tools/siteops is incomplete. Close every running "
                 "siteops command, run UV_TOOL_DIR='{root}/tools' UV_TOOL_BIN_DIR='{root}/bin' '{root}/uv' tool uninstall siteops, then run this command again.", id="incomplete-replace"),
    # Only a tool that a qualified uv built can be checked, so --replace does not rebuild another.
    pytest.param(7, True, "FAIL: The Site Ops tool in {root}/tools/siteops was built by a uv release that this "
                 "installer does not recognize. Run UV_TOOL_DIR='{root}/tools' UV_TOOL_BIN_DIR='{root}/bin' '{root}/uv' tool uninstall siteops, then run this command again.", id="unrecognized-replace"),
    # An older helper refuses the selection operation, so it never reaches uv.
    pytest.param(1, True, "FAIL: The bundle or installed payload failed validation.", id="older-helper-replace"),
    # The helper's own refusal shows on one line, without its control characters.
    pytest.param(1, True, "FAIL: Refused by the helper. See the tool.", id="helper-refusal"),
])
def test_linux_move_waits_for_the_selection_before_any_download(tmp_path, status, replace, expected):
    refusal = "Refused by the helper.\\a\\r\\n  See the tool.\\n" if "Refused" in (expected or "") else ""
    result = _select_move(tmp_path, PREVIOUS_PYTHON, status=status, replace=replace, refusal=refusal)
    if expected is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"STAGE: Moving the existing Site Ops installation from CPython {PREVIOUS_PYTHON} to {MOVED_PYTHON}." in (
            result.stdout
        )
        return
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith(expected.format(root=tmp_path))
    assert "Provisioning" not in result.stdout and "Moving" not in result.stdout
    assert not (tmp_path / "uv.log").exists() and not list(tmp_path.glob("ran-*"))


@linux_only
@pytest.mark.parametrize("missing", ["own", "exposed"])
def test_linux_move_refuses_a_tool_without_its_command_before_any_download(tmp_path, missing):
    # A rebuild that did not finish can leave the tool without its own command, or without the command that uv
    # exposes for it, which the move would not restore.
    if missing == "own":
        result = _select_move(tmp_path, PREVIOUS_PYTHON, command=False)
    else:
        result = _select_move(tmp_path, PREVIOUS_PYTHON, exposed="missing")
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == (
        f"FAIL: The Site Ops tool in {tmp_path}/tools/siteops is incomplete. Close every running siteops command, "
        f"run {_removal(tmp_path)}, then run this command again."
    )
    assert not (tmp_path / "selection.args").exists() and not (tmp_path / "uv.log").exists()


@pytest.mark.parametrize(("declaration", "expected"), [
    pytest.param(None, 2, id="current"),
    pytest.param("current-crlf", 2, id="current-crlf"),
    pytest.param("earlier", 1, id="earlier"),
    pytest.param("INSTALLER_INTERFACE = 3\n", 2, id="later"),
    pytest.param("INSTALLER_INTERFACE = 1\n", 1, id="first"),
    pytest.param("    INSTALLER_INTERFACE = 2\n", 1, id="indented"),
])
def test_linux_helper_interface_is_read_from_its_declaration(tmp_path, declaration, expected):
    helper = tmp_path / "siteops-install.py"
    current = HELPER.read_bytes().replace(b"\r\n", b"\n")
    if declaration is None:
        helper.write_bytes(current)
    elif declaration == "current-crlf":
        helper.write_bytes(current.replace(b"\n", b"\r\n"))
    elif declaration == "earlier":
        helper.write_bytes(EARLIER_HELPER.read_bytes())
    else:
        helper.write_bytes(b"import sys\n" + declaration.encode())
    found = re.search(r"(?ms)^read_helper_interface\(\) \{.*?^\}", SCRIPT.read_text(encoding="utf-8"))
    assert found, "The production read_helper_interface function is missing."
    script = tmp_path / "interface.sh"
    script.write_text(
        "set -euo pipefail\n" + found.group(0)
        + '\ninstaller_helper="$1"\nread_helper_interface\nprintf "INTERFACE=%s\\n" "$helper_interface"\n',
        encoding="utf-8", newline="\n",
    )
    result = subprocess.run(
        [str(required_bash()), bash_path(script), bash_path(helper)], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [f"INTERFACE={expected}"]


@linux_only
def test_linux_move_refuses_another_exposed_command_before_any_download(tmp_path):
    result = _select_move(tmp_path, PREVIOUS_PYTHON, exposed="other")
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == (
        "FAIL: The exposed command belongs to another installation. Remove it with its original manager."
    )
    assert not (tmp_path / "uv.log").exists()


@linux_only
@pytest.mark.parametrize("on_path", [False, True], ids=["off-path", "on-path"])
def test_linux_earlier_bootstrap_after_removal_needs_the_maintenance_directory_on_path(tmp_path, on_path):
    # The removal command leaves the maintenance uv 0.13.14 in uv's command directory. The v1.0.0b7 bootstrap stops
    # at it when no uv is on PATH, and leaves it as it is, without running it, when PATH finds it there, which the
    # guide's rollback row arranges.
    current, previous = native_uv(), native_uv(previous=True)
    tmp_path.chmod(0o700)
    data, commands = tmp_path / "data", tmp_path / "bin"
    cache = data / "tools" / "uv" / "0.12.20"
    cache.mkdir(parents=True, mode=0o700)
    for directory in (data, data / "tools", data / "tools" / "uv"):
        directory.chmod(0o700)
    shutil.copy2(previous, cache / "uv")
    (cache / "uv").chmod(0o700)
    commands.mkdir(mode=0o755)
    shutil.copy2(current, commands / "uv")
    (commands / "uv").chmod(0o755)
    maintenance = (commands / "uv").read_bytes()
    source = EARLIER_BOOTSTRAP.read_text(encoding="utf-8")
    functions = [
        re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", source).group(0)
        for name in ("writers_trusted", "trusted_parent", "admit_directory", "admit_file", "pinned_uv", "select_uv",
                     "expose_uv")
    ]
    script = tmp_path / "earlier.sh"
    script.write_text(
        'set -euo pipefail\nuid="$(id -u)"\nprivate_gid=""\n'
        "fail() { printf 'FAIL: %s\\n' \"$1\"; exit 1; }\nstage() { printf 'STAGE: %s\\n' \"$1\"; }\n"
        + "\n".join(functions)
        + '\ndata="$TEST_DATA"\nbin="$TEST_BIN"\nstaging="$TEST_DATA"\nselect_uv\nexpose_uv\n'
        'printf "SELECTED %s\\n" "$uv"\n',
        encoding="utf-8",
    )
    # Only the commands those functions use, so no other uv on this host is found.
    utilities = tmp_path / "utilities"
    utilities.mkdir()
    for name in ("id", "stat", "sha256sum", "cut", "find", "wc", "readlink", "mkdir", "cat", "chmod"):
        (utilities / name).symlink_to(shutil.which(name))
    path = f"{commands}:{utilities}" if on_path else str(utilities)
    result = subprocess.run(
        [shutil.which("bash"), str(script)], env={"PATH": path, "TEST_DATA": str(data), "TEST_BIN": str(commands)},
        capture_output=True, text=True, timeout=60,
    )
    lines = result.stdout.splitlines()
    if on_path:
        assert result.returncode == 0, result.stdout + result.stderr
        assert lines == [
            "STAGE: Keep: the other uv installation unchanged. Use a pinned Site Ops tooling copy.",
            f"SELECTED {cache / 'uv'}",
        ]
    else:
        assert result.returncode == 1
        assert lines[-1] == (
            "FAIL: An unrelated uv command occupies the native maintenance location. Inspect it before installation."
        )
    assert (commands / "uv").read_bytes() == maintenance
    rollback = next(line for line in (ROOT / "docs" / "install-siteops.md").read_text(encoding="utf-8").splitlines()
                    if line.startswith("| Return to a release before v1.0.0b8 |"))
    assert "with `export PATH='<command directory>':\"$PATH\"` in Bash" in rollback


@linux_only
@pytest.mark.parametrize(
    "case", ["missing", "present", "explicit", "colon", "refused", "collision-offer", "collision-refusal"],
)
def test_linux_command_directory_steps_name_the_admitted_uv(tmp_path, case):
    # Without the command directory on the caller's PATH, the bootstrap prints the commands that add it, as the
    # Windows bootstrap does: one for this shell, and one with the uv it admitted for new shells. The install skill
    # reads each line by its opening words, so a directory named for another line's words changes no advice.
    source = SCRIPT.read_text(encoding="utf-8")
    functions = [re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", source).group(0) for name in ("quoted", "path_steps")]
    directory = tmp_path / {
        "colon": "it's:bin",
        "collision-offer": REFUSAL,
        "collision-refusal": "For new shells, add the directory to your PATH",
    }.get(case, "it's bin")
    script = tmp_path / "steps.sh"
    script.write_text(
        "set -euo pipefail\n" + "\n".join(functions) + r"""
stage() { printf 'STAGE: %s\n' "$1"; }
bin="$TEST_BIN"
uv="$TEST_ROOT/uv"
user_path="$TEST_USER_PATH"
refused_uv="$TEST_REFUSED"
path_steps
""",
        encoding="utf-8",
    )
    environment = {key: value for key, value in os.environ.items() if key != "UV_TOOL_BIN_DIR"}
    if case == "explicit":
        environment["UV_TOOL_BIN_DIR"] = str(directory)
    environment.update(
        TEST_ROOT=str(tmp_path), TEST_BIN=str(directory),
        TEST_REFUSED="1" if case in {"refused", "collision-refusal"} else "",
        TEST_USER_PATH=f"/usr/bin:{directory}" if case == "present" else "/usr/bin",
    )
    result = subprocess.run(["bash", str(script)], env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    if case == "present":
        assert result.stdout == ""
        return
    quoted = "'" + str(directory).replace("'", "'\\''") + "'"
    messages = [line.removeprefix("STAGE: ") for line in result.stdout.splitlines()]
    full_path = f"{REFUSAL}, for example: " + "'" + str(directory / "siteops").replace("'", "'\\''") + "' --version"
    if case in {"refused", "collision-refusal"}:
        # A shell with the directory on PATH would run the uv that this run refused, so no PATH change is offered.
        assert messages == [
            f"Adding the command directory to PATH would make {directory}/uv, which this installation did not run, "
            "the uv in that shell. Inspect or remove that file before you add the directory.",
            full_path,
        ]
        assert path_advice(messages) == [REFUSAL]
        return
    if case == "colon":
        # No PATH edit can name this directory, so the only step runs siteops by its full path.
        assert messages == ["The command directory contains :, which separates PATH entries.", full_path]
        assert path_advice(messages) == [REFUSAL]
        return
    # uv saves the directory that UV_TOOL_BIN_DIR names, so the command saves this one in any shell.
    prefix = f"UV_TOOL_BIN_DIR={quoted} "
    assert result.stdout.splitlines() == [
        f'STAGE: To use siteops in this shell, run: export PATH={quoted}:"$PATH"',
        f"STAGE: For new shells, add the directory to your PATH, for example with: {prefix}'{tmp_path}/uv' "
        "tool update-shell",
    ]
    assert path_advice(messages) == ["For new shells, add the directory to your PATH"]
    # The printed line runs as shown and puts the directory first.
    command = result.stdout.splitlines()[0].split("run: ", 1)[1]
    shown = subprocess.run(
        ["bash", "-c", command + '; printf "%s" "${PATH%%:*}"'], env={"PATH": "/usr/bin"},
        capture_output=True, text=True, timeout=30,
    )
    assert shown.stdout == str(directory)


@linux_only
def test_linux_move_keeps_the_bound_runtime_when_provisioning_fails(tmp_path):
    # The remedy runs the admitted uv with the runtime directory that this run resolved, also when no setting chose it.
    result = _select_move(tmp_path, PREVIOUS_PYTHON, install="fail")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [
        f"STAGE: Provisioning uv-managed CPython {MOVED_PYTHON} without command aliases.",
        f"STAGE: Keep: CPython {PREVIOUS_PYTHON} for the existing Site Ops installation.",
        f"STAGE: CPython {MOVED_PYTHON} could not be downloaded. Its runtime source, mirror or proxy could not be "
        "reached or refused the request. Allow uv's runtime source, set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, "
        "or prepare the runtime yourself, then retry. To prepare it, run: "
        f"UV_PYTHON_INSTALL_DIR='{tmp_path}/python' '{tmp_path}/uv' python install {MOVED_PYTHON} "
        "--no-bin --no-registry --no-config --system-certs",
        "EARLIER -",
        f"PYTHON {tmp_path}/selection",
    ]
    # The printed command runs as shown in a shell without the setting, with this run's directory and policy.
    command = result.stdout.splitlines()[2].split("To prepare it, run: ", 1)[1]
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "ARGS=%s\\nDIR=%s\\n" "$*" "$UV_PYTHON_INSTALL_DIR" > "$0.record"\n',
                  encoding="utf-8")
    uv.chmod(0o755)
    replayed = subprocess.run(["bash", "-c", command], env={"PATH": "/usr/bin:/bin"}, capture_output=True,
                              text=True, timeout=30)
    assert replayed.returncode == 0, replayed.stdout + replayed.stderr
    assert (tmp_path / "uv.record").read_text(encoding="utf-8").splitlines() == [
        f"ARGS=python install {MOVED_PYTHON} --no-bin --no-registry --no-config --system-certs", f"DIR={tmp_path}/python",
    ]
    assert "private-source-detail" not in result.stdout + result.stderr
    assert not list(tmp_path.glob("ran-*"))


@linux_only
def test_linux_end_of_life_runtime_stops_with_the_remedy_when_its_move_fails(tmp_path):
    result = _select_move(tmp_path, "3.10.20", install="fail")
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith(
        f"FAIL: Site Ops needs Python 3.11 or newer, so the existing Site Ops installation must move to CPython "
        f"{MANAGED_PYTHON}. It stays unchanged until then. CPython {MANAGED_PYTHON} could not be downloaded.",
    )
    assert "Keep:" not in result.stdout and "private-source-detail" not in result.stdout + result.stderr


@linux_only
def test_linux_move_reuses_a_present_target_after_admission(tmp_path):
    result = _select_move(tmp_path, PREVIOUS_PYTHON, present=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == (
        f"STAGE: Moving the existing Site Ops installation from CPython {PREVIOUS_PYTHON} to {MOVED_PYTHON}."
    )
    assert not (tmp_path / "uv.log").exists()


BASE_TOOLS = (
    "cat", "chmod", "curl", "cut", "env", "find", "flock", "getconf", "getent", "gzip", "head", "id", "ln",
    "mkdir", "mktemp", "mv", "readlink", "rm", "sha256sum", "stat", "tar", "timeout", "uname", "wc",
)


def _base_tools(tmp_path: Path, entries: list[Path], *, skip: tuple[str, ...] = (),
                replace: dict[str, Path] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the production PATH admission and base tool checks against a fixture tool directory."""
    tmp_path.chmod(0o700)
    tools = tmp_path / "tools"
    tools.mkdir(mode=0o755)
    for tool in BASE_TOOLS:
        if tool in skip:
            continue
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"This host has no {tool}.")
        (tools / tool).symlink_to((replace or {}).get(tool, Path(found)))
    text = SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("writers_trusted", "trusted_parent", "admit_directory", "admit_file", "trust_path",
                 "admit_base_tools", "user_command"):
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text)
        assert found, f"The production {name} function is missing."
        functions.append(found.group(0))
    script = tmp_path / "tools.sh"
    script.write_text(
        'set -euo pipefail\nuid="$(id -u)"\nprivate_gid=""\nuser_path="$TEST_PATH"\n'
        "fail() { printf 'FAIL: %s\\n' \"$1\"; exit 1; }\n"
        + "\n".join(functions)
        + '\ntrust_path "$TEST_PATH"\nprintf \'TRUSTED %s\\n\' "${trusted_path[@]}"\nadmit_base_tools\necho ADMITTED\n',
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)], cwd=tmp_path,
        env={**os.environ, "TEST_PATH": ":".join(str(entry) for entry in [*entries, tools])},
        capture_output=True, text=True, timeout=30,
    )


@linux_only
def test_linux_path_keeps_only_directories_with_trusted_writers(tmp_path):
    open_directory = tmp_path / "open"
    open_directory.mkdir()
    open_directory.chmod(0o777)
    # A canonical directory with a colon cannot be exported as one PATH entry.
    colon = tmp_path / "a:b"
    colon.mkdir(mode=0o755)
    (tmp_path / "colon-link").symlink_to(colon)
    for directory in (open_directory, colon):
        planted = directory / "cat"
        planted.write_text(f'#!/bin/sh\n: > "{tmp_path}/planted-ran"\n', encoding="utf-8")
        planted.chmod(0o755)
    result = _base_tools(tmp_path, [open_directory, tmp_path / "colon-link", Path("relative"), Path("")])
    assert result.returncode == 0, result.stdout + result.stderr
    assert [line for line in result.stdout.splitlines() if line.startswith("TRUSTED")] == [
        f"TRUSTED {tmp_path / 'tools'}",
    ]
    assert result.stdout.splitlines()[-1] == "ADMITTED"
    assert not (tmp_path / "planted-ran").exists()


@linux_only
# tar starts gzip by name for the uv archive, so gzip is required and admitted like the tools it names.
@pytest.mark.parametrize("tool", ["flock", "gzip"])
def test_linux_base_tools_are_required(tmp_path, tool):
    result = _base_tools(tmp_path, [], skip=(tool,))
    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == (
        f"FAIL: The base system tool {tool} is required. Install {tool} from your distribution, then run this "
        "command again."
    )


@linux_only
def test_linux_base_tool_in_a_relative_entry_names_why_it_does_not_run(tmp_path):
    # A private directory that PATH names relatively is a different directory in each working directory, so
    # its copy never runs, and the refusal says why rather than that other users can change it.
    relative = tmp_path / "local"
    relative.mkdir(mode=0o700)
    shutil.copy2(shutil.which("flock") or pytest.skip("This host has no flock."), relative / "flock")
    result = _base_tools(tmp_path, [Path("local")], skip=("flock",))
    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == (
        "FAIL: The base system tool flock is required. The one at local/flock does not run, because its PATH entry "
        "is not an absolute directory. Add the absolute directory that holds it to PATH, or install flock from "
        "your distribution, then run this command again."
    )


@linux_only
def test_linux_base_tool_in_a_shared_directory_names_why_it_does_not_run(tmp_path):
    # A copy in a directory that other users can change, such as a shared prefix, is never run, and the refusal
    # says so rather than that the tool is missing.
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    copy = shared / "flock"
    shutil.copy2(shutil.which("flock") or pytest.skip("This host has no flock."), copy)
    result = _base_tools(tmp_path, [shared], skip=("flock",))
    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == (
        f"FAIL: The base system tool flock is required. The one at {copy} does not run, because other users can "
        "change its PATH directory. Install flock from your distribution, then run this command again."
    )


@linux_only
@pytest.mark.parametrize("tool", ["stat", "gzip"])
def test_linux_base_tool_link_must_resolve_to_a_protected_file(tmp_path, tool):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    copy = shared / tool
    shutil.copy2(shutil.which(tool), copy)
    result = _base_tools(tmp_path, [], replace={tool: copy})
    assert result.returncode == 1
    assert result.stdout.splitlines()[-1] == (
        f"FAIL: The base system tool {tool} at {copy} must be owned by an administrator or the current user "
        "and protected from other users."
    )


def _main_lines(start: str, end: str) -> str:
    """Return the production script's lines from the one that starts with start up to the one that starts with end."""
    text = SCRIPT.read_text(encoding="utf-8")
    found = re.search(rf"(?ms)^{re.escape(start)}.*?(?=^{re.escape(end)})", text)
    assert found, f"The production lines from {start} are missing."
    return found.group(0)


@linux_only
@pytest.mark.parametrize("status", [0, 3])
def test_linux_cleanup_keeps_the_exit_status(tmp_path, status):
    # The staging removal fails, as for an entry the user cannot remove, and the maintenance copy still goes.
    trap = _main_lines("trap '[[ -z \"$staging\" ]]", "allocate staging")
    staging = tmp_path / "staging"
    (staging / "entry").mkdir(parents=True)
    temporary = tmp_path / "maintenance.tmp"
    temporary.write_bytes(b"partial")
    script = tmp_path / "cleanup.sh"
    script.write_text(
        "set -euo pipefail\n"
        'rm() { if [[ "$*" == *"$TEST_STAGING"* ]]; then echo "rm: cannot remove" >&2; return 1; fi; command rm "$@"; }\n'
        'staging="$TEST_STAGING"\nmaintenance_temp="$TEST_TEMPORARY"\n' + trap + 'exit "$TEST_STATUS"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "TEST_STAGING": str(staging), "TEST_TEMPORARY": str(temporary),
             "TEST_STATUS": str(status)},
    )
    assert result.returncode == status, result.stdout + result.stderr
    assert result.stderr == ""
    assert staging.is_dir() and not temporary.exists()


@linux_only
@pytest.mark.parametrize("site", ["staging", "maintenance"])
def test_linux_interrupt_while_mktemp_runs_leaves_no_entry(tmp_path, site):
    # mktemp has created the entry and not yet printed its name when an interrupt reaches the whole run.
    tmp_path.chmod(0o700)
    doubles, root = tmp_path / "doubles", tmp_path / "root"
    for directory in (doubles, root):
        directory.mkdir(mode=0o700)
    ready = tmp_path / "ready"
    mktemp = doubles / "mktemp"
    mktemp.write_text(
        f'#!/bin/bash\ncreated="$({shutil.which("mktemp")} "$@")" || exit\n: > "$TEST_READY"\nsleep 3\n'
        'printf "%s\\n" "$created"\n',
        encoding="utf-8",
    )
    mktemp.chmod(0o700)
    text = SCRIPT.read_text(encoding="utf-8")
    pieces = []
    for pattern in (r"^trap 'exit 130' INT$", r"^allocate\(\) \{.*?^\}", r"^trap '\[\[ -z \"\$staging\" \]\].*?' EXIT$"):
        found = re.search(pattern, text, re.MULTILINE | re.DOTALL)
        assert found, f"The production lines for {pattern} are missing."
        pieces.append(found.group(0))
    if site == "staging":
        found = re.search(r'(?ms)^[^\n]*"\$staging_root/run\.XXXXXXXXXX".*?\n(?=staging="\$admitted")', text)
        run = found.group(0) if found else ""
    else:
        found = re.search(r"(?ms)^expose_uv\(\) \{.*?^\}", text)
        run = found.group(0) + "\nexpose_uv\n" if found else ""
    assert run, f"The production {site} allocation is missing."
    script = tmp_path / "allocate.sh"
    script.write_text(
        "set -euo pipefail\n" + pieces[0] + "\n"
        "fail() { printf 'FAIL: %s\\n' \"$1\"; exit 1; }\nstage() { :; }\n"
        'admit_directory() { admitted="$1"; }\nkeeps_private() { :; }\nadmit_file() { :; }\npinned_uv() { :; }\n'
        + pieces[1] + '\nstaging_root="$TEST_ROOT"\nbin="$TEST_ROOT"\nuv="$TEST_ROOT/uv"\npath_uv=""\n'
        + 'staging=""\nmaintenance_temp=""\n' + pieces[2] + "\n" + run + "echo COMPLETED\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        ["bash", str(script)], cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "PATH": f"{doubles}:{os.environ['PATH']}", "TEST_ROOT": str(root),
             "TEST_READY": str(ready)},
        start_new_session=True,
    )
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.1)
        assert ready.exists(), "mktemp did not create its entry."
        os.killpg(process.pid, signal.SIGINT)
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    assert process.returncode == 130, stdout + stderr
    assert list(root.iterdir()) == []


@linux_only
@pytest.mark.parametrize("lock", ["absent", "file", "link", "dangling-link", "directory"])
def test_linux_install_lock_is_a_plain_file(tmp_path, lock):
    tmp_path.chmod(0o700)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    outside = tmp_path / "outside.txt"
    outside.write_text("unchanged\n", encoding="utf-8")
    path = data / "install.lock"
    if lock == "file":
        path.write_bytes(b"")
    elif lock == "link":
        path.symlink_to(outside)
    elif lock == "dangling-link":
        path.symlink_to(tmp_path / "created-elsewhere")
    elif lock == "directory":
        path.mkdir()
    text = SCRIPT.read_text(encoding="utf-8")
    function = re.search(r"(?ms)^lock_installation\(\) \{.*?^\}", text)
    assert function, "The production lock_installation function is missing."
    script = tmp_path / "lock.sh"
    script.write_text(
        "set -euo pipefail\nfail() { printf 'FAIL: %s\\n' \"$1\"; exit 1; }\n" + function.group(0)
        + '\ndata="$TEST_DATA"\nlock_installation\necho LOCKED\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "TEST_DATA": str(data)},
    )
    if lock in {"absent", "file"}:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[-1] == "LOCKED"
        assert path.is_file() and not path.is_symlink()
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stdout.splitlines()[-1] == (
            f"FAIL: The installation lock in {data} could not be opened. Inspect it before retrying."
        )
    assert outside.read_text(encoding="utf-8") == "unchanged\n"
    assert not (tmp_path / "created-elsewhere").exists()


@linux_only
@pytest.mark.parametrize("operation", ["install", "replace", "selection"])
def test_linux_installer_helper_receives_the_lock_only_to_change_the_tool(tmp_path, operation):
    # The call that changes the tool names the descriptor that holds the lock, which the helper passes on
    # to its uv. The selection check runs with the descriptor closed, as in the run, and names none,
    # whatever the caller exported.
    tmp_path.chmod(0o700)
    data, staging = tmp_path / "data", tmp_path / "staging"
    for directory in (data, staging):
        directory.mkdir(mode=0o700)
    helper = tmp_path / "helper"
    helper.write_text(
        '#!/bin/bash\nprintf "%s %s\\n" "${SITEOPS_INSTALL_LOCK_FD-none}" "$(readlink -- /proc/$$/fd/9 || echo closed)"\n',
        encoding="utf-8",
    )
    helper.chmod(0o700)
    text = SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("lock_installation", "check_payload"):
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text)
        assert found, f"The production {name} function is missing."
        functions.append(found.group(0))
    call = f"check_payload {operation}" if operation != "selection" else "{ check_payload selection; } 9>&-"
    script = tmp_path / "payload.sh"
    script.write_text(
        "set -euo pipefail\nfail() { printf 'FAIL: %s\\n' \"$1\"; exit 1; }\n" + "\n".join(functions)
        + '\ndata="$TEST_DATA"\nstaging="$TEST_STAGING"\npython="$TEST_HELPER"\ninstaller_helper=unused\n'
        + f"lock_installation\n{call}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "TEST_DATA": str(data), "TEST_STAGING": str(staging), "TEST_HELPER": str(helper),
             "SITEOPS_INSTALL_LOCK_FD": "7"},
    )
    assert result.returncode == 0, result.stdout + result.stderr + (staging / "helper-error").read_text()
    expected = "none closed" if operation == "selection" else f"9 {data / 'install.lock'}"
    assert result.stdout.splitlines() == [expected]


@linux_only
def test_linux_multicall_base_tool_is_admitted_by_its_target(tmp_path):
    # A multicall program, as uutils coreutils on Ubuntu 26.04, is linked under each tool's name.
    multicall = tmp_path / "multicall"
    multicall.mkdir(mode=0o755)
    program = multicall / "coreutils"
    shutil.copy2(shutil.which("env"), program)
    program.chmod(0o755)
    result = _base_tools(tmp_path, [], replace={"env": program})
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "ADMITTED"


@linux_only
def test_linux_bound_interpreter_must_be_the_runtime_the_tool_records(tmp_path):
    tmp_path.chmod(0o700)
    pydir = tmp_path / "python"
    _fake_runtime(pydir, PREVIOUS_PYTHON, tmp_path)
    # A planted interpreter outside uv's Python directory, which the tool's bin/python names.
    _fake_runtime(tmp_path / "outside", PREVIOUS_PYTHON, tmp_path)
    (tmp_path / "ran-3.11.16").unlink(missing_ok=True)
    tool = tmp_path / "tools" / "siteops"
    for directory in (tool.parent, tool, tool / "bin"):
        directory.mkdir(mode=0o700)
    configuration = tool / "pyvenv.cfg"
    configuration.write_text(
        f"home = {pydir}/cpython-{PREVIOUS_PYTHON}-linux-x86_64-gnu/bin\nversion_info = {PREVIOUS_PYTHON}\n",
        encoding="utf-8",
    )
    configuration.chmod(0o600)
    (tool / "bin" / "python").symlink_to(
        tmp_path / "outside" / f"cpython-{PREVIOUS_PYTHON}-linux-x86_64-gnu" / "bin" / "python3.11",
    )
    result = _select_runtime(tmp_path, 'run_uv() { printf "%s\\n" "$*" >> "$TEST_ROOT/uv.log"; }\n')
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == (
        f"FAIL: The Site Ops tool in {tmp_path}/tools/siteops uses an unsafe runtime. Review it, then run "
        f"{_removal(tmp_path)} and run this command again."
    )
    assert not list(tmp_path.glob("ran-*")) and not (tmp_path / "uv.log").exists()


@linux_only
@pytest.mark.parametrize(("change", "expected"), [
    # A rebuild that did not finish removed bin/python, or pyvenv.cfg.
    pytest.param("interpreter", "is incomplete. Close every running siteops command, run ", id="interpreter"),
    pytest.param("configuration", "is incomplete. Close every running siteops command, run ", id="configuration"),
    pytest.param("writable-configuration", "has a runtime configuration that this installer cannot read safely. "
                 "Review it, then run ", id="writable-configuration"),
])
def test_linux_tool_refusal_names_the_tool_and_its_removal(tmp_path, change, expected):
    tmp_path.chmod(0o700)
    pydir = tmp_path / "python"
    _fake_runtime(pydir, PREVIOUS_PYTHON, tmp_path)
    tool = tmp_path / "tools" / "siteops"
    for directory in (tool.parent, tool, tool / "bin"):
        directory.mkdir(mode=0o700)
    if change != "configuration":
        configuration = tool / "pyvenv.cfg"
        configuration.write_text(
            f"home = {pydir}/cpython-{PREVIOUS_PYTHON}-linux-x86_64-gnu/bin\nversion_info = {PREVIOUS_PYTHON}\n",
            encoding="utf-8",
        )
        configuration.chmod(0o666 if change == "writable-configuration" else 0o600)
    if change != "interpreter":
        (tool / "bin" / "python").symlink_to(pydir / f"cpython-{PREVIOUS_PYTHON}-linux-x86_64-gnu" / "bin" / "python3.11")
    result = _select_runtime(tmp_path, 'run_uv() { printf "%s\\n" "$*" >> "$TEST_ROOT/uv.log"; }\n')
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith(
        f"FAIL: The Site Ops tool in {tool} {expected}{_removal(tmp_path)}",
    )
    assert not list(tmp_path.glob("ran-*")) and not (tmp_path / "uv.log").exists()


def _admission(tmp_path: Path, body: str, **environment: str) -> subprocess.CompletedProcess[str]:
    """Run production admission functions under a private test root."""
    tmp_path.chmod(0o700)
    text = SCRIPT.read_text(encoding="utf-8")
    functions = []
    for name in ("writers_trusted", "trusted_parent", "admit_directory", "admit_file", "admit_tool_tree",
                 "quoted", "removal_command"):
        found = re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text)
        assert found, f"The production {name} function is missing."
        functions.append(found.group(0))
    script = tmp_path / "admission.sh"
    script.write_text(
        'set -euo pipefail\numask 022\nuid="$(id -u)"\nprivate_gid=""\n'
        "fail() { printf 'FAIL: %s\\n' \"$1\"; exit 1; }\n" + "\n".join(functions) + "\n" + body,
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={**os.environ, "TEST_ROOT": str(tmp_path), **environment},
    )


@linux_only
@pytest.mark.parametrize(("planted", "expected"), [
    pytest.param(None, "TOOL_ADMITTED", id="private"),
    pytest.param("group-writable", "FAIL: The Site Ops tool has files other users can change.", id="group-writable"),
    pytest.param("other-writable", "FAIL: The Site Ops tool has files other users can change.", id="other-writable"),
    pytest.param("outside-link", "FAIL: The Site Ops tool links outside itself and its runtime.", id="outside-link"),
])
def test_linux_tool_tree_is_admitted_to_its_last_file(tmp_path, planted, expected):
    def directory(path: Path) -> Path:
        path.mkdir()
        path.chmod(0o755)
        return path

    tool = directory(directory(tmp_path / "tools") / "siteops")
    site = directory(directory(tool / "lib") / "site")
    runtime = directory(directory(tmp_path / "python") / "cpython-3.14.10-linux-x86_64-gnu")
    directory(tool / "bin")
    directory(runtime / "bin")
    module = site / "module.py"
    for path, content in ((runtime / "bin" / "python3.14", "runtime"), (module, "VALUE = 1\n")):
        path.write_text(content, encoding="utf-8")
        path.chmod(0o644)
    (tool / "bin" / "python").symlink_to(runtime / "bin" / "python3.14")
    (tool / "lib64").symlink_to("lib")
    if planted == "group-writable":
        module.chmod(0o664)
    elif planted == "other-writable":
        site.chmod(0o757)
    elif planted == "outside-link":
        (site / "linked.py").symlink_to(tmp_path / "elsewhere.py")
        (tmp_path / "elsewhere.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = _admission(
        tmp_path,
        'tools="$TEST_ROOT/tools"\nadmit_tool_tree "$TEST_ROOT/python/cpython-3.14.10-linux-x86_64-gnu"\n'
        "echo TOOL_ADMITTED\n",
    )
    assert (result.returncode == 0) is (planted is None), result.stdout + result.stderr
    assert result.stdout.splitlines()[-1].startswith(expected)


@linux_only
def test_linux_removal_command_runs_as_printed(tmp_path):
    # Each value stays one single-quoted word, including a quote of its own. The run had no uv storage settings, so
    # uv chose both directories, from settings such as XDG_DATA_HOME, and the command still names them.
    uv = tmp_path / "o'uv" / "uv"
    uv.parent.mkdir()
    uv.write_text('#!/usr/bin/env bash\nprintf "%s|%s|%s\\n" "$UV_TOOL_DIR" "$UV_TOOL_BIN_DIR" "$*"\n', encoding="utf-8")
    uv.chmod(0o755)
    tools, commands = tmp_path / "it's tools", tmp_path / "bin dir"
    result = _admission(
        tmp_path, 'uv="$TEST_UV"\ntools="$TEST_TOOLS"\nbin="$TEST_BIN"\nprintf \'%s\\n\' "$(removal_command)"\n',
        TEST_UV=str(uv), TEST_TOOLS=str(tools), TEST_BIN=str(commands),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    printed = result.stdout.strip()
    assert printed.endswith(" tool uninstall siteops")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("UV_")}
    ran = subprocess.run(["bash", "-c", printed], env=environment, capture_output=True, text=True, timeout=30)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == f"{tools}|{commands}|tool uninstall siteops\n"


@linux_only
@pytest.mark.parametrize("planted", [None, "group-writable", "link", "fifo"])
def test_linux_reused_bundle_is_private_to_its_last_file(tmp_path, planted):
    text = SCRIPT.read_text(encoding="utf-8")
    block = re.search(r'(?ms)^if \[\[ -e "\$bundle" \|\| -L "\$bundle" \]\]; then\n.*?^fi\n', text).group(0)
    bundle = tmp_path / "bundles" / "selected"
    for directory in (tmp_path / "bundles", bundle, bundle / "wheels"):
        directory.mkdir()
        directory.chmod(0o700)
    wheel = bundle / "wheels" / "siteops.whl"
    wheel.write_text("wheel", encoding="utf-8")
    wheel.chmod(0o620 if planted == "group-writable" else 0o600)
    if planted == "link":
        (bundle / "wheels" / "linked.whl").symlink_to(wheel)
    elif planted == "fifo":
        os.mkfifo(bundle / "wheels" / "pipe")
    result = _admission(tmp_path, 'bundle="$TEST_ROOT/bundles/selected"\n' + block + "echo BUNDLE_ADMITTED\n")
    assert (result.returncode == 0) is (planted is None), result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == (
        "BUNDLE_ADMITTED" if planted is None
        else "FAIL: A retained installation directory must be owned by the current user and private."
    )

