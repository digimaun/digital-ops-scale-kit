"""Native uv consumption retains independent bundle and installed payload checks."""

import ast
import builtins
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import native_bundle
from tests.file_holds import hold_for_scan
from tests.installed_runtime import isolated_environment
from tests.native_bundle import DEPENDENCY_NAME, publish_assets
from tests.native_bundle import bundle_factory as bundle_factory
from tests.native_uv_consumers import native_uv, run_windows_installer
from tests.shell_helpers import bash_path, run_script

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import siteops_distribution as distribution  # noqa: E402


def test_fixture_lock_generation_does_not_require_the_build_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(
        native_bundle, "sys", SimpleNamespace(version_info=(3, 11), modules=sys.modules),
    )
    original_import = builtins.__import__

    def import_without_toml(name, *args, **kwargs):
        if name == "tomllib":
            raise ModuleNotFoundError(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_toml)
    root, manifest = native_bundle.bundle_factory.__wrapped__(tmp_path, monkeypatch)(1)
    assert (root / "pylock.toml").is_file()
    assert any(target.python == "3.11" for target in manifest.targets)


def test_every_supported_target_selects_the_same_locked_wheels(bundle_factory):
    root, manifest = bundle_factory(1)
    lock = (root / "pylock.toml").read_text(encoding="utf-8")
    for target in manifest.targets:
        assert f"python_version == '{target.python}'" in lock
    assert lock.count("[[packages]]") == 2
    assert f'name = "{DEPENDENCY_NAME}"' in lock
    assert os.name != "nt" or "\\" not in lock


def _platform_helpers(shell):
    suffix = ".sh" if shell == "bash" else ".ps1"
    script = (SCRIPTS / "bootstrap" / ("siteops-bootstrap" + suffix)).read_text(encoding="utf-8")
    if shell == "bash":
        return "extract_installer_helper() {" + script.split(
            "extract_installer_helper() {", 1,
        )[1].split('release=""', 1)[0]
    return "\n".join(
        re.search(rf"(?ms)^function {name}\([^\n]*\) \{{.*?^\}}", script).group(0)
        for name in ("Get-InstallerHelper", "Invoke-Helper", "Get-RemovalCommand", "Fail-IncompleteTool",
                     "Check-Payload", "Fail-Incomplete")
    )


def test_platform_helper_extraction_follows_provenance_admission():
    bash = (SCRIPTS / "bootstrap" / "siteops-bootstrap.sh").read_text(encoding="utf-8")
    windows = (SCRIPTS / "bootstrap" / "siteops-bootstrap.ps1").read_text(encoding="utf-8")
    assert bash.index('[[ "$verified" == true ]]') < bash.index('installer_helper="$(extract_installer_helper)"')
    assert windows.index("Fail 'The verified certificate does not match the selected release.'") < windows.index(
        "$installerHelper = Get-InstallerHelper $archive $download",
    )
    for script in (bash, windows):
        assert "BEGIN GENERATED PAYLOAD VALIDATOR" not in script


@pytest.fixture
def bundle(bundle_factory, tmp_path):
    root, manifest = bundle_factory()
    archive, _ = publish_assets(root, manifest, tmp_path / "assets")
    return root, manifest, archive


@pytest.mark.parametrize("shell", ["bash", "powershell"])
@pytest.mark.parametrize("altered", ["none", "wheel", "helper", "missing"])
def test_packaged_payload_helper_executes_the_shared_admission(bundle, tmp_path, shell, altered):
    root, manifest, archive = bundle
    retained = tmp_path / "retained"
    shutil.copytree(root, retained)
    if altered == "wheel":
        (retained / manifest.application_wheel).write_bytes(b"changed wheel")
    elif altered == "missing":
        (retained / manifest.application_wheel).unlink()
    elif altered == "helper":
        (retained / "siteops-install.py").write_text("raise SystemExit('UNVERIFIED_HELPER_RAN')\n")
    body = _platform_helpers(shell)
    helper_dir = tmp_path / "fresh-helper"
    helper_dir.mkdir()
    arguments = ["admit", str(archive), str(retained),
                 manifest.repository, manifest.source_sha, manifest.source_ref]
    if shell == "bash":
        import shlex

        result = run_script(
            f'python={shlex.quote(bash_path(Path(sys.executable)))}\n'
            + f"archive={shlex.quote(str(archive))}\nstaging={shlex.quote(str(helper_dir))}\n"
            + body + '\ninstaller_helper="$(extract_installer_helper)"\ncheck_payload '
            + shlex.join(arguments) + ' || { status=$?; helper_failure >&2; exit "$status"; }',
            tmp_path, {},
        )
    else:
        powershell = shutil.which("powershell")
        if powershell is None:
            pytest.skip("Native Windows PowerShell is unavailable.")
        wrapper = tmp_path / "payload.ps1"
        wrapper.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "function Fail([string]$message) { [Console]::Error.WriteLine($message); exit 1 }\n"
            "$python = $env:TEST_PYTHON\n$bundle = $env:TEST_RETAINED\n$download = $env:TEST_HELPER_DIR\n" + body
            + "\n$installerHelper = Get-InstallerHelper $env:TEST_ARCHIVE $env:TEST_HELPER_DIR\n"
            + "\nCheck-Payload @('admit', $env:TEST_ARCHIVE, $env:TEST_RETAINED, "
            + "'example/publisher', '" + manifest.source_sha + "', 'refs/heads/main')\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
            env={**os.environ, "TEST_PYTHON": sys.executable,
                 "TEST_ARCHIVE": str(archive), "TEST_RETAINED": str(retained),
                 "TEST_HELPER_DIR": str(helper_dir)},
            cwd=tmp_path, capture_output=True, text=True, timeout=30,
        )
    assert (result.returncode == 0) is (altered == "none"), result.stdout + result.stderr
    assert "UNVERIFIED_HELPER_RAN" not in result.stdout + result.stderr
    if altered == "none":
        assert manifest.version in result.stdout
    elif altered == "missing":
        # A bundle with missing files, as an interrupted earlier extraction leaves it, names its removal.
        output = " ".join((result.stdout + result.stderr).split())
        assert result.returncode == 6 if shell == "bash" else f"Retained files in {retained} are incomplete" in output
        assert "Remove that directory, then run this command again." in output
    else:
        assert "payload failed validation" in result.stderr


def test_authenticated_archive_admission_reuses_payload_validation(bundle, tmp_path):
    root, manifest, archive = bundle
    destination = tmp_path / "retained"
    admit = getattr(distribution, "admit_bundle", None)
    assert callable(admit), "The shared authenticated archive admission boundary is missing."
    selected = admit(
        archive, destination, repository=manifest.repository,
        source_sha=manifest.source_sha, source_ref=manifest.source_ref,
    )
    assert selected == manifest
    assert (destination / manifest.application_wheel).read_bytes() == (
        root / manifest.application_wheel
    ).read_bytes()
    admit(archive, destination, repository=manifest.repository,
          source_sha=manifest.source_sha, source_ref=manifest.source_ref)
    payload = destination / manifest.application_wheel
    payload.write_bytes(b"altered retained wheel")
    with pytest.raises(distribution.DistributionError):
        admit(archive, destination, repository=manifest.repository,
              source_sha=manifest.source_sha, source_ref=manifest.source_ref)
    assert payload.read_bytes() == b"altered retained wheel"


def _admit(archive, destination, manifest):
    return distribution.admit_bundle(
        archive, destination, repository=manifest.repository,
        source_sha=manifest.source_sha, source_ref=manifest.source_ref,
    )


def test_an_interrupted_extraction_publishes_nothing_and_the_next_run_completes(bundle, tmp_path, monkeypatch):
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    original = os.open
    created = []

    def full_disk(path, flags, *arguments, **keywords):
        if flags & os.O_EXCL:
            if len(created) == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            created.append(path)
        return original(path, flags, *arguments, **keywords)

    monkeypatch.setattr(distribution.os, "open", full_disk)
    with pytest.raises(OSError):
        _admit(archive, destination, manifest)
    monkeypatch.undo()
    assert len(created) == 2 and list(bundles.iterdir()) == []
    assert _admit(archive, destination, manifest) == manifest
    assert [path.name for path in bundles.iterdir()] == ["selected"]


def test_an_empty_directory_an_earlier_bootstrap_created_becomes_the_bundle(bundle, tmp_path):
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    destination.mkdir()
    assert _admit(archive, destination, manifest) == manifest
    distribution.verify_payload(destination, manifest)
    assert [path.name for path in bundles.iterdir()] == ["selected"]


def test_the_staging_a_bootstrap_prepares_becomes_the_bundle(bundle, tmp_path):
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    prepared = bundles / "bundle-staging-prepared"
    prepared.mkdir()
    # The same directory, which keeps the owner the bootstrap gave it, now holds the bundle.
    identity = os.stat(prepared).st_ino
    assert distribution.admit_bundle(
        archive, destination, repository=manifest.repository, source_sha=manifest.source_sha,
        source_ref=manifest.source_ref, staging=prepared,
    ) == manifest
    assert os.stat(destination).st_ino == identity
    assert [path.name for path in bundles.iterdir()] == ["selected"]


@pytest.mark.parametrize("earlier", [False, True])
def test_a_bundle_published_during_extraction_is_never_moved(bundle, tmp_path, monkeypatch, earlier):
    root, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    if earlier:
        # An earlier bootstrap created the directory, which an older writer then fills.
        destination.mkdir()
    checked = distribution._empty_directory
    published = []

    def another_writer(path):
        # Another writer publishes its complete bundle just after this one looks.
        observed = checked(path)
        if Path(path) == destination and not published:
            if destination.exists():
                destination.rmdir()
            shutil.copytree(root, destination)
            published.append(True)
            return True
        return observed

    def guarded(source, target, *arguments, **keywords):
        assert Path(source) != destination, "The published bundle was moved."
        return os.rename(source, target, *arguments, **keywords)

    monkeypatch.setattr(distribution, "_empty_directory", another_writer)
    monkeypatch.setattr(distribution, "os", SimpleNamespace(**{**vars(os), "rename": guarded}))
    with zipfile.ZipFile(archive) as package:
        assert distribution._publish_bundle(
            package, distribution._zip_members(package), destination, manifest,
        ) is False
    monkeypatch.undo()
    assert published
    assert [path.name for path in bundles.iterdir()] == ["selected"]
    distribution.verify_payload(destination, manifest)


def test_a_writer_that_finds_the_bundle_published_leaves_it_in_place(bundle, tmp_path, monkeypatch):
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    assert _admit(archive, destination, manifest) == manifest
    original = os.rename

    # Windows refuses to move a directory that the other writer is still verifying, so it is never moved.
    def guarded(source, target, *arguments, **keywords):
        assert Path(source) != destination, "The published bundle was moved."
        return original(source, target, *arguments, **keywords)

    monkeypatch.setattr(distribution.os, "rename", guarded)
    with zipfile.ZipFile(archive) as package:
        assert distribution._publish_bundle(package, distribution._zip_members(package), destination, manifest) is False
    monkeypatch.undo()
    assert [path.name for path in bundles.iterdir()] == ["selected"]
    distribution.verify_payload(destination, manifest)


windows_only = pytest.mark.skipif(os.name != "nt", reason="Only Windows refuses a rename for an open file.")


def _scanned_staging(monkeypatch, manifest, destination, at_first_pause=None):
    """Hold the staged application wheel open, as a file scanner does, once staging is verified.

    at_first_pause runs with the hold's closer during the first pause that publication takes, after Windows
    refused the first rename. Returns the closers to run at the end, and the pauses taken.
    """
    verify = distribution.verify_payload
    holds, pauses = [], []

    def verified_then_scanned(root, *arguments, **keywords):
        verify(root, *arguments, **keywords)
        if Path(root) != destination and not holds:
            holds.append(hold_for_scan(Path(root) / manifest.application_wheel))

    def pause(seconds):
        pauses.append(seconds)
        if at_first_pause is not None and len(pauses) == 1:
            at_first_pause(holds[0])
        time.sleep(seconds)

    monkeypatch.setattr(distribution, "verify_payload", verified_then_scanned)
    monkeypatch.setattr(distribution, "time", SimpleNamespace(sleep=pause), raising=False)
    return holds, pauses


@windows_only
def test_publication_waits_for_a_file_scanner_to_let_go_of_staging(bundle, tmp_path, monkeypatch):
    # Windows refuses to rename staging while a scanner holds a file that extraction just wrote.
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    holds, pauses = _scanned_staging(monkeypatch, manifest, destination, at_first_pause=lambda close: close())
    try:
        assert _admit(archive, destination, manifest) == manifest
    finally:
        for close in holds:
            close()
    assert pauses == [distribution._PUBLISH_RETRY_PAUSES[0]]
    assert [path.name for path in bundles.iterdir()] == ["selected"]
    distribution.verify_payload(destination, manifest)


@windows_only
def test_publication_keeps_the_refusal_of_a_scan_that_outlasts_its_pauses(bundle, tmp_path, monkeypatch):
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    holds, pauses = _scanned_staging(monkeypatch, manifest, destination)
    try:
        with pytest.raises(PermissionError) as refused:
            _admit(archive, destination, manifest)
    finally:
        for close in holds:
            close()
    assert refused.value.winerror == 5
    assert pauses == list(distribution._PUBLISH_RETRY_PAUSES)
    # Nothing is published, and the staging that the scanner held is removed.
    assert list(bundles.iterdir()) == []


@windows_only
def test_a_bundle_another_writer_publishes_during_the_pauses_is_kept(bundle, tmp_path, monkeypatch):
    root, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"

    def another_writer(close):
        # Another writer publishes its complete bundle while the scanner still holds this one's staging.
        shutil.copytree(root, destination)

    holds, pauses = _scanned_staging(monkeypatch, manifest, destination, at_first_pause=another_writer)
    original = os.rename

    def guarded(source, target, *arguments, **keywords):
        assert Path(source) != destination, "The published bundle was moved."
        return original(source, target, *arguments, **keywords)

    monkeypatch.setattr(distribution, "os", SimpleNamespace(**{**vars(os), "rename": guarded}))
    try:
        with zipfile.ZipFile(archive) as package:
            assert distribution._publish_bundle(
                package, distribution._zip_members(package), destination, manifest,
            ) is False
    finally:
        for close in holds:
            close()
    monkeypatch.undo()
    # Publication stops at the first refusal after the other bundle appears, rather than waiting out every pause.
    assert pauses == [distribution._PUBLISH_RETRY_PAUSES[0]]
    assert [path.name for path in bundles.iterdir()] == ["selected"]
    distribution.verify_payload(destination, manifest)


@pytest.mark.parametrize(
    "refusal",
    [OSError(errno.EACCES, "Access is denied", None, 1224), PermissionError(errno.EACCES, "Permission denied")],
    ids=["windows-mapped-file", "without-windows-code"],
)
def test_publication_raises_any_other_refusal_at_once(bundle, tmp_path, monkeypatch, refusal):
    # Only an open file in staging, which Windows reports as access denied or a sharing violation, is retried.
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    destination = bundles / "selected"
    calls, pauses = [], []

    def refused(source, target, *arguments, **keywords):
        calls.append(source)
        raise refusal

    monkeypatch.setattr(distribution, "os", SimpleNamespace(**{**vars(os), "rename": refused}))
    monkeypatch.setattr(distribution, "time", SimpleNamespace(sleep=pauses.append), raising=False)
    with zipfile.ZipFile(archive) as package, pytest.raises(OSError) as raised:
        distribution._publish_bundle(package, distribution._zip_members(package), destination, manifest)
    monkeypatch.undo()
    assert raised.value is refusal and len(calls) == 1 and pauses == []
    assert list(bundles.iterdir()) == []


def test_two_writers_publish_one_complete_bundle(bundle, tmp_path):
    _, manifest, archive = bundle
    helper = SCRIPTS / "siteops_distribution.py"
    for attempt in range(20):
        bundles = tmp_path / f"attempt-{attempt}"
        bundles.mkdir()
        command = [sys.executable, "-I", "-S", "-B", str(helper), "admit", str(archive), str(bundles / "selected"),
                   manifest.repository, manifest.source_sha, manifest.source_ref]
        writers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for _ in range(2)]
        results = [(writer.wait(timeout=60), *writer.communicate()) for writer in writers]
        assert [code for code, _, _ in results] == [0, 0], results
        # The writer that published second keeps the first one's bundle and removes its own staging.
        assert [path.name for path in bundles.iterdir()] == ["selected"]
        distribution.verify_payload(bundles / "selected", manifest)


@pytest.mark.parametrize("change", ["missing", "altered"])
def test_only_a_bundle_with_missing_files_names_the_removal_remedy(bundle, tmp_path, change):
    root, manifest, archive = bundle
    retained = tmp_path / "retained"
    shutil.copytree(root, retained)
    wheel = retained / manifest.application_wheel
    if change == "missing":
        wheel.unlink()
    else:
        wheel.write_bytes(b"x" * wheel.stat().st_size)
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(SCRIPTS / "siteops_distribution.py"), "admit", str(archive),
         str(retained), manifest.repository, manifest.source_sha, manifest.source_ref],
        capture_output=True, text=True, timeout=60,
    )
    if change == "missing":
        assert result.returncode == 6
        assert "Remove that directory, then run this command again." in result.stderr
    else:
        assert result.returncode == 1
        assert "payload failed validation" in result.stderr
    # A retained bundle is never rewritten in place.
    assert wheel.exists() is (change == "altered")


@pytest.mark.parametrize("fault", ["source", "traversal", "case-collision", "manifest", "payload"])
def test_archive_admission_refuses_before_publishing_content(bundle, tmp_path, fault):
    _, manifest, archive = bundle
    selected = archive
    if fault != "source":
        selected = tmp_path / "changed.zip"
        with zipfile.ZipFile(archive) as original, zipfile.ZipFile(selected, "w") as changed:
            for member in original.infolist():
                body = original.read(member)
                if fault == "manifest" and member.filename == "bundle.json":
                    body = body.replace(b'"kind":', b'"kind": "other", "kind":', 1)
                if fault == "payload" and member.filename == manifest.application_wheel:
                    body += b"altered"
                changed.writestr(member, body)
            if fault == "traversal":
                changed.writestr("../outside", b"invalid")
            if fault == "case-collision":
                changed.writestr("BUNDLE.json", b"invalid")
    admit = getattr(distribution, "admit_bundle", None)
    assert callable(admit), "The shared archive admission boundary is missing."
    destination = tmp_path / "selected"
    with pytest.raises(distribution.DistributionError):
        admit(selected, destination, repository=manifest.repository,
              source_sha="b" * 40 if fault == "source" else manifest.source_sha,
              source_ref=manifest.source_ref)
    assert not (tmp_path / "outside").exists()
    # Content that fails verification in staging is never published.
    assert not destination.exists() and not list(tmp_path.glob("bundle-staging-*"))


@pytest.fixture
def native_state(tmp_path):
    uv = native_uv()
    environment = isolated_environment(tmp_path / "state")
    home = tmp_path / "native"
    environment.update({
        "UV_TOOL_DIR": str(home / "tools"), "UV_TOOL_BIN_DIR": str(home / "bin"),
        "UV_CACHE_DIR": str(home / "cache"), "UV_PYTHON_INSTALL_DIR": str(home / "python"),
        "UV_NO_PROGRESS": "1", "UV_PYTHON_DOWNLOADS": "never",
    })
    version = subprocess.run(
        [str(uv), "--version"], env=environment, capture_output=True, text=True, timeout=20,
    )
    assert version.returncode == 0
    assert version.stdout.startswith("uv 0.13.14 "), version.stdout
    for name in ("tools", "bin"):
        (home / name).mkdir(parents=True)
    return Path(uv), home, environment


@pytest.mark.parametrize("fixture", ["missing", "wrong-version"])
def test_required_native_uv_fixture_fails_before_execution(tmp_path, monkeypatch, fixture):
    selected = tmp_path / ("uv.cmd" if fixture == "wrong-version" else "uv.exe")
    if fixture == "wrong-version":
        selected.write_text("@echo off\r\necho uv 0.12.19 (test fixture)\r\n", encoding="ascii")
    monkeypatch.setenv("SITEOPS_TEST_UV", str(selected))
    monkeypatch.setenv(
        "SITEOPS_REQUIRE_WINDOWS_UV" if os.name == "nt" else "SITEOPS_REQUIRE_LINUX_UV",
        "1",
    )
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("Unadmitted uv was executed."),
    )
    with pytest.raises(pytest.fail.Exception, match="qualified native uv 0.13.14"):
        native_state.__wrapped__(tmp_path)


@pytest.fixture
def native_installation(bundle, tmp_path, native_state):
    root, manifest, _ = bundle
    uv, home, environment = native_state
    arguments = [
        uv, "tool", "install", str(root / manifest.application_wheel),
        "--with-requirements", str(root / "pylock.toml"),
        "--find-links", str(root / "wheels"), "--python", sys._base_executable,
        "--no-config", "--offline", "--no-index", "--no-build", "--no-cache",
        "--no-python-downloads", "--link-mode", "copy",
    ]
    distribution.verify_payload(root, manifest)
    installed = subprocess.run(
        arguments, env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert installed.returncode == 0, installed.stderr
    return root, manifest, home, arguments, environment


@pytest.mark.parametrize(
    "fault", ["none", "application", "dependency", "metadata", "pth", "runtime", "creator"],
)
def test_installed_bytes_are_checked_before_running_the_command(native_installation, fault):
    root, manifest, home, _, environment = native_installation
    tool = home / "tools" / "siteops"
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    windows = os.name == "nt"
    packages = tool / ("Lib/site-packages" if windows else f"lib/python{python}/site-packages")
    if fault in {"application", "dependency"}:
        module = "siteops" if fault == "application" else "siteops_fixture_dependency"
        (packages / module / "cli.py").write_text("raise RuntimeError('unverified')\n")
    elif fault == "metadata":
        next(packages.glob("siteops-*.dist-info/METADATA")).write_text("Name: other\n")
    elif fault == "pth":
        (packages / "unexpected.pth").write_text("import unverified\n")
    elif fault == "runtime":
        config = tool / "pyvenv.cfg"
        config.write_text(config.read_text().replace(
            "include-system-site-packages = false", "include-system-site-packages = true",
        ))
    elif fault == "creator":
        # Only the qualified uv versions record a known set of startup files, so a tool from
        # another uv is refused even when its files match no startup file at all.
        config = tool / "pyvenv.cfg"
        config.write_text(re.sub(r"(?m)^uv = .*$", "uv = 0.13.13", config.read_text()))
        for name in ("_virtualenv.pth", "_virtualenv.py"):
            (packages / name).unlink(missing_ok=True)
    verify = getattr(distribution, "verify_installed_payload", None)
    assert callable(verify), "Installed bytes need an independent check before application execution."
    if fault != "none":
        with pytest.raises(distribution.DistributionError):
            verify(
                root,
                manifest,
                tool,
                python=python,
                platform="windows-x86_64" if windows else "linux-x86_64",
            )

        return
    verify(
        root,
        manifest,
        tool,
        python=python,
        platform="windows-x86_64" if windows else "linux-x86_64",
    )
    command = home / "bin" / ("siteops.exe" if windows else "siteops")
    result = subprocess.run(
        [str(command), "--version"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"siteops {manifest.version}"
    verify(
        root,
        manifest,
        tool,
        python=python,
        platform="windows-x86_64" if windows else "linux-x86_64",
    )


def _install(bundle, state, *, replace=False, earlier_home=None):
    root, manifest, archive = bundle
    uv, home, environment = state
    install = getattr(distribution, "install_verified_bundle", None)
    assert callable(install), "The verified uv lifecycle entry point is missing."
    return install(
        archive,
        root,
        uv=uv,
        tool_directory=home / "tools",
        command_directory=home / "bin",
        repository=manifest.repository,
        source_sha=manifest.source_sha,
        source_ref=manifest.source_ref,
        replace=replace,
        earlier_home=earlier_home,
        environment=environment,
    )


def test_verified_native_lifecycle_preserves_other_tools_and_requires_replacement(
    bundle,
    native_state,
    bundle_factory,
    tmp_path,
    monkeypatch,
):
    _, manifest, _ = bundle
    uv, home, environment = native_state
    other = home / "tools" / "other-tool"
    other.mkdir()
    (other / "operator-file").write_bytes(b"preserve")
    command = home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")
    assert _install(bundle, native_state).version == manifest.version
    marker = command.stat().st_mtime_ns
    assert _install(bundle, native_state).version == manifest.version
    assert command.stat().st_mtime_ns == marker
    upgraded, update = bundle_factory(2)
    archive, _ = publish_assets(upgraded, update, tmp_path / "upgrade-assets")
    with pytest.raises(distribution.DistributionError, match="replace"):
        _install((upgraded, update, archive), native_state)
    assert (
        _install((upgraded, update, archive), native_state, replace=True).version == update.version
    )
    assert _install(bundle, native_state, replace=True).version == manifest.version
    observed = subprocess.run(
        [str(command), "--version"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert observed.returncode == 0 and observed.stdout.strip() == f"siteops {manifest.version}"
    removed = subprocess.run(
        [str(uv), "tool", "uninstall", "siteops", "--no-config"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert removed.returncode == 0
    assert not command.exists()
    assert (other / "operator-file").read_bytes() == b"preserve"


@pytest.mark.skipif(os.name != "nt", reason="uv copies Windows launcher bytes.")
def test_changed_copied_launcher_bytes_refuse_reuse_before_execution(bundle, native_state):
    _install(bundle, native_state)
    _, home, _ = native_state
    command = home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")
    command.write_bytes(b"changed copied command; not an admitted executable")
    with pytest.raises(distribution.DistributionError, match="another installation"):
        _install(bundle, native_state)
    assert command.read_bytes() == b"changed copied command; not an admitted executable"


def test_native_reinstall_replaces_verified_requirements_and_index_policy(
    bundle, native_state, bundle_factory, tmp_path,
):
    _install(bundle, native_state)
    uv, home, environment = native_state
    replacement, manifest = bundle_factory(2)
    receipt = home / "tools" / "siteops" / "uv-receipt.toml"
    assert "no-index = true" in receipt.read_text(encoding="utf-8")
    result = subprocess.run(
        [
            str(uv), "tool", "install", str(replacement / manifest.application_wheel),
            "--python", sys._base_executable, "--no-build", "--reinstall",
            "--offline", "--find-links", str(replacement / "wheels"), "--no-cache", "--no-config",
        ],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = receipt.read_text(encoding="utf-8")
    assert "no-index = true" not in recorded
    assert 'name = "siteops-fixture-dependency"' not in recorded
    command = home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")
    observed = subprocess.run(
        [str(command), "--version"], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=30,
    )
    assert observed.returncode == 0 and observed.stdout.strip() == f"siteops {manifest.version}"
    assert _install(bundle, native_state, replace=True).version == bundle[1].version


@pytest.mark.parametrize("replace", [False, True])
def test_verified_install_never_overwrites_an_unrelated_exposed_command(
    bundle,
    native_state,
    replace,
):
    _, home, _ = native_state
    command = home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")
    command.write_bytes(b"an unrelated application")
    with pytest.raises(distribution.DistributionError, match="another installation"):
        _install(bundle, native_state, replace=replace)
    assert command.read_bytes() == b"an unrelated application"
    assert not (home / "tools" / "siteops").exists()


def test_invalid_payload_never_reaches_uv_and_preserves_the_installed_tool(
    bundle,
    native_state,
    monkeypatch,
):
    root, manifest, _ = bundle
    _install(bundle, native_state)
    _, home, _ = native_state
    installed = (
        home
        / "tools"
        / "siteops"
        / (
            "Lib/site-packages/siteops/cli.py"
            if os.name == "nt"
            else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/siteops/cli.py"
        )
    )
    expected = installed.read_bytes()
    wheel = root / manifest.application_wheel
    with zipfile.ZipFile(wheel) as archive:
        members = [(member, archive.read(member)) for member in archive.infolist()]
    with zipfile.ZipFile(wheel, "w") as archive:
        for member, content in members:
            if member.filename == "siteops/cli.py":
                content += b"\n# Changed without updating the authenticated payload hash.\n"
            archive.writestr(member, content)
    monkeypatch.setattr(
        distribution.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("uv must not consume an unadmitted payload."),
    )
    with pytest.raises(distribution.DistributionError):
        _install(bundle, native_state, replace=True)
    assert installed.read_bytes() == expected


def test_changed_installed_payload_requires_explicit_native_repair(bundle, native_state):
    _install(bundle, native_state)
    _, home, _ = native_state
    packages = (
        home
        / "tools"
        / "siteops"
        / (
            "Lib/site-packages"
            if os.name == "nt"
            else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        )
    )
    installed = packages / "siteops" / "cli.py"
    installed.write_bytes(b"changed installed application")
    with pytest.raises(distribution.DistributionError):
        _install(bundle, native_state)
    _install(bundle, native_state, replace=True)
    assert b"changed installed application" != installed.read_bytes()


def test_repeated_install_requires_the_selected_runtime_binding(bundle, native_state, monkeypatch):
    _install(bundle, native_state)
    uv, home, environment = native_state
    configuration = home / "tools" / "siteops" / "pyvenv.cfg"
    lines = configuration.read_text().splitlines()
    configuration.write_text("\n".join(
        f"home = {home / 'different-runtime'}" if line.startswith("home =") else line
        for line in lines
    ) + "\n")
    with monkeypatch.context() as patch:
        patch.setattr(
            distribution.subprocess, "run",
            lambda *args, **kwargs: pytest.fail("An inconsistent runtime reached native replacement."),
        )
        messages = []
        for replace in (False, True):
            with pytest.raises(distribution.DistributionError, match="runtime") as refused:
                _install(bundle, native_state, replace=replace)
            messages.append(str(refused.value))
        assert all("uv tool uninstall siteops" in message for message in messages)
    assert "different-runtime" in configuration.read_text()
    removed = subprocess.run(
        [str(uv), "tool", "uninstall", "siteops", "--no-config", "--offline"],
        env=environment, capture_output=True, text=True, timeout=30,
    )
    assert removed.returncode == 0, removed.stdout + removed.stderr
    # Native removal can remove empty storage. The caller prepares it again.
    for name in ("tools", "bin"):
        (home / name).mkdir(mode=0o700, exist_ok=True)
    _install(bundle, native_state)
    assert "different-runtime" not in configuration.read_text()


def test_native_repair_refuses_unknown_startup_files_before_uv(bundle, native_state, monkeypatch):
    _install(bundle, native_state)
    _, home, _ = native_state
    packages = home / "tools" / "siteops" / (
        "Lib/site-packages" if os.name == "nt"
        else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    marker = home / "unverified-hook-ran"
    (packages / "extra.pth").write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('not admitted')\n",
    )
    monkeypatch.setattr(
        distribution.subprocess, "run",
        lambda *a, **kw: pytest.fail("Unrecognized startup files must stop native installation."),
    )
    with pytest.raises(distribution.InstallationError, match="uv tool uninstall siteops"):
        _install(bundle, native_state, replace=True)
    assert not marker.exists()
    assert (packages / "extra.pth").exists()


def _packages(tool):
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    return tool / ("Lib/site-packages" if os.name == "nt" else f"lib/python{python}/site-packages")


def _helper_subprocess(run):
    """The helper's view of subprocess with another run, leaving the shared module unchanged."""
    return SimpleNamespace(**{**vars(subprocess), "run": run})


def _synthetic_tool(tools, *, home, wheel, creator="0.13.14", startup=None, configuration=None):
    """A tool environment in the shape a qualified uv records, written without running uv."""
    tool = tools / "siteops"
    metadata = _packages(tool) / "siteops-1.0.dist-info"
    metadata.mkdir(parents=True)
    lines = [
        f"home = {home}", "include-system-site-packages = false",
        "version_info = {}.{}.{}".format(*sys.version_info[:3]),
    ]
    if creator is not None:
        lines.append(f"uv = {creator}")
    (tool / "pyvenv.cfg").write_text("\n".join(configuration or lines) + "\n", encoding="utf-8")
    (tool / "uv-receipt.toml").write_text("[tool]\n", encoding="utf-8")
    (metadata / "direct_url.json").write_text(
        json.dumps({"url": Path(wheel).absolute().as_uri()}), encoding="utf-8",
    )
    for name, content in (startup or {}).items():
        (_packages(tool) / name).parent.mkdir(parents=True, exist_ok=True)
        (_packages(tool) / name).write_bytes(content)
    # The tool's own command, and the command that uv exposes for it: a copy on Windows and a link elsewhere.
    own = tool / ("Scripts/siteops.exe" if os.name == "nt" else "bin/siteops")
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_bytes(b"siteops")
    exposed = tools.parent / "bin" / own.name
    if os.name == "nt":
        exposed.write_bytes(b"siteops")
    else:
        exposed.symlink_to(own)
    return tool


@pytest.fixture
def synthetic_state(bundle, tmp_path, monkeypatch):
    """Storage and a stand-in uv for checks that must finish before uv runs."""
    root, manifest, _ = bundle
    home = tmp_path / "synthetic"
    for name in ("tools", "bin"):
        (home / name).mkdir(parents=True)
    uv = home / "uv.exe"
    uv.write_bytes(b"never executed")
    calls = []

    def run(arguments, **kwargs):
        calls.append(arguments)
        pytest.fail("uv ran before the checks finished.")

    # Only the helper's subprocess name changes, never the shared module that pytest uses too.
    monkeypatch.setattr(distribution, "subprocess", _helper_subprocess(run))
    return SimpleNamespace(
        state=(uv, home, {}), tools=home / "tools", wheel=root / manifest.application_wheel,
        selected=Path(sys._base_executable).parent, earlier=home / "earlier-runtime", calls=calls,
    )


# The bytes uv 0.12.20 writes into _virtualenv.pth.
_PTH_0_12_20 = b"import _virtualenv"


@pytest.mark.parametrize(("creator", "startup"), [
    ("0.12.20", {"_virtualenv.pth": _PTH_0_12_20, "_virtualenv.py": b"# a stand-in for the creator's module\n"}),
    ("0.13.14", {}),
])
def test_helper_accepts_each_qualified_creator_shape(bundle, synthetic_state, monkeypatch, creator, startup):
    root, manifest, _ = bundle
    module = startup.get("_virtualenv.py")
    if module:
        monkeypatch.setitem(
            distribution._UV_CREATORS["0.12.20"], "_virtualenv.py", hashlib.sha256(module).hexdigest(),
        )
    tool = _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel,
        creator=creator, startup=startup,
    )
    assert distribution._uv_matches_selection(tool, root, manifest) is True


@pytest.mark.parametrize("creator", ["0.13.13", "0.12.19", None, "duplicate"])
def test_helper_refuses_an_unknown_creator_before_uv(bundle, synthetic_state, creator):
    root, manifest, _ = bundle
    configuration = None
    if creator == "duplicate":
        configuration = [f"home = {synthetic_state.selected}", "uv = 0.13.14", "uv = 0.13.14"]
    tool = _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel,
        creator=creator, configuration=configuration,
    )
    # Before uv, even with replace, a missing or other uv value names the removal. A configuration
    # that cannot be read stays a validation failure, as the check after uv does.
    for check, named in (
        (lambda: distribution._uv_matches_selection(tool, root, manifest), True),
        (lambda: distribution.verify_installed_payload(
            root, manifest, tool, python="{}.{}".format(*sys.version_info[:2]),
            platform="windows-x86_64" if os.name == "nt" else "linux-x86_64",
        ), False),
        (lambda: _install(bundle, synthetic_state.state, replace=True), True),
    ):
        with pytest.raises(distribution.DistributionError) as refused:
            check()
        if named and creator != "duplicate":
            assert isinstance(refused.value, distribution.InstallationError)
            assert refused.value.exit_code == 7
            assert str(refused.value) == distribution._UNRECOGNIZED_CREATOR
        else:
            assert not isinstance(refused.value, distribution.InstallationError)
    assert synthetic_state.calls == []


@pytest.mark.parametrize("planted", [
    pytest.param("_virtualenv/__init__.py", id="package"),
    pytest.param("_virtualenv.cp314-win_amd64.pyd", id="windows-extension"),
    pytest.param("_virtualenv.cpython-314-x86_64-linux-gnu.so", id="linux-extension"),
    pytest.param("_virtualenv.abi3.so", id="stable-abi"),
    pytest.param("_virtualenv.pyc", id="bytecode"),
    pytest.param("_virtualenv.pyw", id="windows-source"),
])
@pytest.mark.parametrize("creator", ["0.12.20", "0.13.14"])
def test_helper_refuses_another_form_of_the_module_that_startup_imports(
    bundle, synthetic_state, monkeypatch, creator, planted,
):
    # uv 0.12.20's _virtualenv.pth imports _virtualenv at startup, and a package, extension module or bytecode of
    # that name would run in place of the creator's own file.
    root, manifest, _ = bundle
    module = b"# a stand-in for the creator's module\n"
    monkeypatch.setitem(distribution._UV_CREATORS["0.12.20"], "_virtualenv.py", hashlib.sha256(module).hexdigest())
    startup = {"_virtualenv.pth": _PTH_0_12_20, "_virtualenv.py": module} if creator == "0.12.20" else {}
    tool = _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel,
        creator=creator, startup=startup,
    )
    assert distribution._uv_matches_selection(tool, root, manifest) is True
    target = _packages(tool) / planted
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"")
    for replace in (False, True):
        with pytest.raises(distribution.InstallationError, match="Python startup files that its uv release does not write") as refused:
            _install(bundle, synthetic_state.state, replace=replace)
        assert refused.value.exit_code == 4
    assert synthetic_state.calls == []


@pytest.mark.parametrize("missing", ["command", "package-file"])
def test_helper_reports_a_repeat_over_an_incomplete_tool_with_the_uninstall_remedy(bundle, native_state, missing):
    # A repeat of the installed selection checks the tool without uv, so a file that a stopped change removed is
    # reported with the removal command rather than as another installation or a validation failure.
    root, manifest, _ = bundle
    uv, home, environment = native_state
    assert _install(bundle, native_state).version == manifest.version
    if missing == "command":
        (home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")).unlink()
    else:
        package = next(home.joinpath("tools", "siteops").rglob("siteops/cli.py"))
        package.unlink()
    with pytest.raises(distribution.InstallationError, match="uv tool uninstall siteops after review") as refused:
        _install(bundle, native_state)
    assert refused.value.exit_code == 5


@pytest.mark.parametrize("spelling", ["same", "letter-case"])
def test_bundle_staging_is_never_the_destination_itself(bundle, tmp_path, spelling):
    # Staging that aliases the destination would be removed with the bundle it just published.
    if spelling == "letter-case" and os.name != "nt":
        pytest.skip("Only Windows paths name one directory in any letter case.")
    _, manifest, archive = bundle
    bundles = tmp_path / "bundles"
    destination = bundles / "selected"
    destination.mkdir(parents=True)
    prepared = destination if spelling == "same" else bundles / "SELECTED"
    assert distribution.admit_bundle(
        archive, destination, repository=manifest.repository, source_sha=manifest.source_sha,
        source_ref=manifest.source_ref, staging=prepared,
    ) == manifest
    assert (destination / "bundle.json").is_file()
    assert sorted(path.name for path in bundles.iterdir()) == ["selected"]


@pytest.mark.parametrize(("creator", "startup"), [
    # A uv that writes no startup files leaves no room for one named like another creator's.
    pytest.param("0.13.14", {"_virtualenv.pth": _PTH_0_12_20}, id="planted-pth"),
    pytest.param("0.13.14", {"_virtualenv.py": b"import os\n"}, id="planted-module"),
    pytest.param("0.12.20", {"_virtualenv.pth": b"import _virtualenv; import os", "_virtualenv.py": b""},
                 id="changed-pth"),
    pytest.param("0.13.14", {"extra.pth": b"import os\n"}, id="extra-pth"),
    pytest.param("0.13.14", {"sitecustomize.py": b""}, id="sitecustomize"),
    pytest.param("0.13.14", {"usercustomize.py": b""}, id="usercustomize"),
    # An extension module or bytecode runs at startup as well as source does.
    pytest.param("0.13.14", {"sitecustomize.cpython-314-x86_64-linux-gnu.so": b""}, id="sitecustomize-linux-extension"),
    pytest.param("0.13.14", {"sitecustomize.cp314-win_amd64.pyd": b""}, id="sitecustomize-windows-extension"),
    pytest.param("0.13.14", {"usercustomize.abi3.so": b""}, id="usercustomize-stable-abi"),
    pytest.param("0.13.14", {"sitecustomize.pyc": b""}, id="sitecustomize-bytecode"),
])
def test_helper_refuses_startup_files_the_creator_does_not_write_before_uv(
    bundle, synthetic_state, creator, startup,
):
    tool = _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel,
        creator=creator, startup=startup,
    )
    for replace in (False, True):
        with pytest.raises(distribution.InstallationError, match="Python startup files that its uv release does not write") as refused:
            _install(bundle, synthetic_state.state, replace=replace)
        assert refused.value.exit_code == 4
    assert synthetic_state.calls == []
    assert all((_packages(tool) / name).exists() for name in startup)


@pytest.mark.parametrize("value", ["true", None])
def test_helper_refuses_system_site_packages_before_uv(bundle, synthetic_state, value):
    root, manifest, _ = bundle
    lines = [
        f"home = {synthetic_state.selected}", "version_info = {}.{}.{}".format(*sys.version_info[:3]), "uv = 0.13.14",
    ]
    if value is not None:
        lines.append(f"include-system-site-packages = {value}")
    tool = _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel, configuration=lines,
    )
    for check in (
        lambda: distribution._uv_matches_selection(tool, root, manifest),
        lambda: _install(bundle, synthetic_state.state, replace=True),
    ):
        with pytest.raises(distribution.DistributionError, match="differs from the selected runtime or tool"):
            check()
    assert synthetic_state.calls == []


@pytest.mark.parametrize(("values", "earlier"), [
    (["uv", "tools", "bin"], None),
    (["uv", "tools", "bin", "-"], None),
    (["uv", "tools", "bin", "earlier"], "earlier"),
    (["uv", "tools", "bin", "-", "staging"], None),
    (["uv", "tools", "bin", "earlier", "staging"], "earlier"),
    (["uv", "tools"], "refused"),
    (["uv", "tools", "bin", "earlier", "staging", "extra"], "refused"),
])
@pytest.mark.parametrize("mode", ["install", "replace"])
def test_helper_takes_three_to_five_installation_values(bundle, tmp_path, monkeypatch, capsys, mode, values, earlier):
    root, manifest, archive = bundle
    paths = [value if value == "-" else str(tmp_path / value) for value in values]
    recorded = []

    def record(*args, **kwargs):
        recorded.append(kwargs)
        return manifest

    monkeypatch.setattr(distribution, "install_verified_bundle", record)
    monkeypatch.setattr(sys, "argv", [
        "siteops-install.py", mode, str(archive), str(root),
        manifest.repository, manifest.source_sha, manifest.source_ref, *paths,
    ])
    if earlier == "refused":
        with pytest.raises(SystemExit, match="failed validation"):
            distribution.main()
        assert recorded == []
        return
    distribution.main()
    assert json.loads(capsys.readouterr().out)["version"] == manifest.version
    assert recorded[0]["replace"] is (mode == "replace")
    assert recorded[0]["earlier_home"] == (None if earlier is None else tmp_path / earlier)
    assert recorded[0]["staging"] == (tmp_path / "staging" if "staging" in values else None)


@pytest.mark.parametrize("earlier", ["relative", "selected"])
def test_helper_refuses_an_unusable_earlier_home(bundle, synthetic_state, earlier):
    selected = Path("earlier-runtime") if earlier == "relative" else synthetic_state.selected
    with pytest.raises(distribution.DistributionError, match="earlier runtime"):
        _install(bundle, synthetic_state.state, earlier_home=selected)
    assert synthetic_state.calls == []


@pytest.mark.parametrize("replace", [False, True])
def test_helper_refuses_a_binding_to_neither_runtime_before_uv(bundle, synthetic_state, replace):
    _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.tools.parent / "third-runtime",
        wheel=synthetic_state.wheel,
    )
    with pytest.raises(distribution.InstallationError, match="runtime other than the selected one") as refused:
        _install(bundle, synthetic_state.state, replace=replace, earlier_home=synthetic_state.earlier)
    assert refused.value.exit_code == 8
    assert synthetic_state.calls == []


def test_helper_refuses_another_selection_on_the_earlier_runtime_without_replace(bundle, synthetic_state):
    _synthetic_tool(
        synthetic_state.tools, home=synthetic_state.earlier,
        wheel=synthetic_state.tools.parent / "other-selection.whl",
    )
    with pytest.raises(distribution.InstallationError, match="replace") as refused:
        _install(bundle, synthetic_state.state, earlier_home=synthetic_state.earlier)
    assert refused.value.exit_code == 2
    assert synthetic_state.calls == []


def test_helper_rebuilds_on_the_selected_runtime_when_bound_to_the_earlier_one(
    bundle, synthetic_state, monkeypatch,
):
    tool = _synthetic_tool(synthetic_state.tools, home=synthetic_state.earlier, wheel=synthetic_state.wheel)
    calls = []
    monkeypatch.setattr(distribution, "subprocess", _helper_subprocess(
        lambda arguments, **kwargs: calls.append(arguments) or subprocess.CompletedProcess(arguments, 0),
    ))
    # A uv that leaves the earlier binding in place does not complete the move.
    with pytest.raises(distribution.InstallationError, match="runtime other than the selected one") as refused:
        _install(bundle, synthetic_state.state, earlier_home=synthetic_state.earlier)
    assert refused.value.exit_code == 8
    assert len(calls) == 1
    assert "--reinstall" in calls[0]
    assert calls[0][calls[0].index("--python") + 1] == sys._base_executable
    assert f"home = {synthetic_state.earlier}" in (tool / "pyvenv.cfg").read_text(encoding="utf-8")


def _bind_to_earlier(tool: Path, earlier: Path) -> None:
    """Bind the tool to an earlier runtime, as a tool built on that runtime is."""
    configuration = tool / "pyvenv.cfg"
    configuration.write_text("\n".join(
        f"home = {earlier}" if line.startswith("home =") else line
        for line in configuration.read_text(encoding="utf-8").splitlines()
    ) + "\n", encoding="utf-8")
    # On POSIX the environment's interpreters are links to the runtime, and uv reads them first.
    if os.name != "nt":
        for link in (tool / "bin").glob("python*"):
            if link.is_symlink():
                link.unlink()
                link.symlink_to(earlier / "python3")


def test_native_move_rebuilds_a_tool_bound_to_the_earlier_runtime(bundle, native_state, monkeypatch):
    _, manifest, _ = bundle
    _install(bundle, native_state)
    _, home, environment = native_state
    earlier = home / "earlier-runtime"
    _bind_to_earlier(home / "tools" / "siteops", earlier)
    assert _install(bundle, native_state, earlier_home=earlier).version == manifest.version
    assert distribution._uv_runtime_binding(home / "tools" / "siteops") is False
    command = home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")
    observed = subprocess.run(
        [str(command), "--version"], env=environment, capture_output=True, text=True, timeout=30,
    )
    assert observed.returncode == 0 and observed.stdout.strip() == f"siteops {manifest.version}"
    # Bound to the selected runtime, the same selection is verified without uv.
    with monkeypatch.context() as patch:
        patch.setattr(distribution, "subprocess", _helper_subprocess(
            lambda *args, **kwargs: pytest.fail("A verified installation reached uv."),
        ))
        assert _install(bundle, native_state, earlier_home=earlier).version == manifest.version


def test_native_pinned_uv_moves_a_tool_that_the_previous_uv_created(bundle, native_state):
    _, manifest, _ = bundle
    _, home, environment = native_state
    _install(bundle, (native_uv(previous=True), home, environment))
    tool = home / "tools" / "siteops"
    configuration = tool / "pyvenv.cfg"

    def creator():
        lines = configuration.read_text(encoding="utf-8").splitlines()
        hooks = sorted(path.name for path in _packages(tool).glob("_virtualenv.*"))
        return [line for line in lines if line.startswith("uv = ")], hooks

    assert creator() == (["uv = 0.12.20"], ["_virtualenv.pth", "_virtualenv.py"])
    # The pinned uv verifies the same selection on the same runtime without rebuilding it.
    assert _install(bundle, native_state).version == manifest.version
    assert creator() == (["uv = 0.12.20"], ["_virtualenv.pth", "_virtualenv.py"])
    earlier = home / "earlier-runtime"
    _bind_to_earlier(tool, earlier)
    assert _install(bundle, native_state, earlier_home=earlier).version == manifest.version
    assert creator() == (["uv = 0.13.14"], [])
    command = home / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")
    observed = subprocess.run(
        [str(command), "--version"], env=environment, capture_output=True, text=True, timeout=30,
    )
    assert observed.returncode == 0 and observed.stdout.strip() == f"siteops {manifest.version}"


@pytest.mark.parametrize(("case", "expected"), [
    ("same", 0), ("other", 2), ("startup", 4), ("missing", 5), ("partial", 5), ("emptied", 5), ("creator", 7),
    ("relative", "failed validation"), ("count", "failed validation"),
])
def test_helper_selection_check_reports_the_installed_selection_without_uv(
    bundle, synthetic_state, monkeypatch, capsys, case, expected,
):
    root, manifest, archive = bundle
    if case != "missing":
        _synthetic_tool(
            synthetic_state.tools, home=synthetic_state.earlier,
            wheel=synthetic_state.tools.parent / "other.whl" if case == "other" else synthetic_state.wheel,
            startup={"extra.pth": b""} if case == "startup" else None,
            creator="0.13.15" if case == "creator" else "0.13.14",
        )
    if case == "partial":
        # A uv change stopped by a running command can leave the tool without its packages.
        shutil.rmtree(_packages(synthetic_state.tools / "siteops"))
    elif case == "emptied":
        # Or with its package directory and none of the packages in it.
        shutil.rmtree(next(_packages(synthetic_state.tools / "siteops").glob("siteops-*.dist-info")))
    tools = "tools" if case == "relative" else str(synthetic_state.tools)
    values = [tools, "extra"] if case == "count" else [tools]
    monkeypatch.setattr(sys, "argv", [
        "siteops-install.py", "selection", str(archive), str(root),
        manifest.repository, manifest.source_sha, manifest.source_ref, *values,
    ])
    if expected == 0:
        distribution.main()
    else:
        with pytest.raises(SystemExit) as stopped:
            distribution.main()
        if isinstance(expected, int):
            assert stopped.value.code == expected
        else:
            assert expected in str(stopped.value.code)
    output = capsys.readouterr()
    assert output.out == ""
    assert ("Use --replace" in output.err) is (case == "other")
    assert ("uv tool uninstall siteops after review and retry" in output.err) is (expected == 5)
    # The helper prints its own refusal of another uv's tool rather than a validation failure.
    assert (distribution._UNRECOGNIZED_CREATOR in output.err) is (expected == 7)
    assert synthetic_state.calls == []


@pytest.mark.parametrize("stage", ["command", "exposed", "packages", "emptied", "configuration", "uv"])
@pytest.mark.parametrize("replace", [False, True])
def test_helper_reports_an_incomplete_tool_with_the_uninstall_remedy(
    bundle, synthetic_state, monkeypatch, stage, replace,
):
    tool = _synthetic_tool(synthetic_state.tools, home=synthetic_state.earlier, wheel=synthetic_state.wheel)
    if stage == "emptied":
        shutil.rmtree(next(_packages(tool).glob("siteops-*.dist-info")))
    elif stage == "configuration":
        # A rebuild that did not finish can leave the tool without its configuration.
        (tool / "pyvenv.cfg").unlink()
    elif stage == "command":
        # The exposed command remains while the tool's own copy is gone.
        (tool / ("Scripts/siteops.exe" if os.name == "nt" else "bin/siteops")).unlink()
    elif stage == "exposed":
        # The tool's own copy remains while the exposed command is gone, so a rebuild would not start.
        (synthetic_state.tools.parent / "bin" / ("siteops.exe" if os.name == "nt" else "siteops")).unlink()
    elif stage == "packages":
        shutil.rmtree(_packages(tool))
    else:
        calls = []
        monkeypatch.setattr(distribution, "subprocess", _helper_subprocess(
            lambda arguments, **kwargs: calls.append(arguments) or subprocess.CompletedProcess(arguments, 2),
        ))
    with pytest.raises(distribution.InstallationError, match="uv tool uninstall siteops after review") as refused:
        _install(bundle, synthetic_state.state, replace=replace, earlier_home=synthetic_state.earlier)
    assert refused.value.exit_code == 5
    if stage != "uv":
        assert synthetic_state.calls == []
    else:
        assert len(calls) == 1


@pytest.mark.skipif(os.name == "nt", reason="The Windows bootstrap holds its lock in its own process.")
@pytest.mark.parametrize("value", ["held", "closed", "invalid"])
def test_helper_passes_the_installation_lock_to_uv(bundle, synthetic_state, monkeypatch, tmp_path, value):
    # The uv that changes the tool holds the lock too, so a uv that outlives the run keeps other runs out.
    _synthetic_tool(synthetic_state.tools, home=synthetic_state.earlier, wheel=synthetic_state.wheel)
    lock = os.open(tmp_path / "install.lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    closed = 4000
    with pytest.raises(OSError):
        os.fstat(closed)
    calls = []

    def run(arguments, **kwargs):
        # The storage lock is open while uv runs, so its descriptor names the lock file then.
        storage = synthetic_state.tools / ".siteops-install.lock"
        calls.append((kwargs["pass_fds"], [
            os.path.samestat(os.fstat(descriptor), os.stat(storage)) for descriptor in kwargs["pass_fds"]
        ]))
        return subprocess.CompletedProcess(arguments, 2)

    monkeypatch.setattr(distribution, "subprocess", _helper_subprocess(run))
    monkeypatch.setenv("SITEOPS_INSTALL_LOCK_FD", {"held": str(lock), "closed": str(closed), "invalid": "1"}[value])
    try:
        if value == "held":
            with pytest.raises(distribution.InstallationError, match="uv tool uninstall siteops after review"):
                _install(bundle, synthetic_state.state, earlier_home=synthetic_state.earlier)
            # uv holds the installation lock and the tool storage lock.
            assert len(calls) == 1
            assert calls[0][0][0] == lock and calls[0][1] == [False, True]
        else:
            with pytest.raises(distribution.DistributionError, match="installation lock descriptor"):
                _install(bundle, synthetic_state.state, earlier_home=synthetic_state.earlier)
            assert calls == []
    finally:
        os.close(lock)


# Another run's helper, which holds the uv tool storage while its uv changes the tool. Only uv is replaced: it
# says that it started, then waits until the test lets it finish.
_OTHER_RUN = r"""
import json, subprocess, sys, types
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import siteops_distribution as distribution
values = json.loads(sys.argv[2])

def run(arguments, **kwargs):
    print("uv started", flush=True)
    sys.stdin.readline()
    return subprocess.CompletedProcess(arguments, 2)

distribution.subprocess = types.SimpleNamespace(**{**vars(subprocess), "run": run})
try:
    distribution.install_verified_bundle(
        Path(values["archive"]), Path(values["bundle"]), uv=Path(values["uv"]),
        tool_directory=Path(values["tools"]), command_directory=Path(values["bin"]),
        repository=values["repository"], source_sha=values["sha"], source_ref=values["ref"],
        replace=values["replace"], environment={},
    )
except distribution.InstallationError as error:
    print("exit", error.exit_code, flush=True)
"""


@pytest.mark.parametrize("change", ["install", "replace", "selection"])
def test_helper_checks_no_tool_while_another_run_changes_the_same_storage(
    bundle, synthetic_state, monkeypatch, capsys, change,
):
    # Two runs with different data roots share one uv tool storage. While the first one's uv changes the tool,
    # the second checks nothing, so it cannot act later on what it saw before that change.
    root, manifest, archive = bundle
    uv, home, _ = synthetic_state.state
    existing = change != "install"
    if existing:
        _synthetic_tool(synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel)
    values = {
        "archive": str(archive), "bundle": str(root), "uv": str(uv), "tools": str(home / "tools"),
        "bin": str(home / "bin"), "repository": manifest.repository, "sha": manifest.source_sha,
        "ref": manifest.source_ref, "replace": existing,
    }
    other = subprocess.Popen(
        [sys.executable, "-I", "-c", _OTHER_RUN, str(SCRIPTS), json.dumps(values)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    argv = [
        "siteops-install.py", "selection", str(archive), str(root), manifest.repository, manifest.source_sha,
        manifest.source_ref, str(synthetic_state.tools),
    ]
    try:
        assert other.stdout.readline() == "uv started\n"
        if change == "selection":
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as stopped:
                distribution.main()
            assert stopped.value.code == 9
            assert capsys.readouterr().err == distribution._TOOL_STORAGE_BUSY + "\n"
        else:
            with pytest.raises(distribution.InstallationError) as refused:
                _install(bundle, synthetic_state.state, replace=change == "replace")
            assert (refused.value.exit_code, str(refused.value)) == (9, distribution._TOOL_STORAGE_BUSY)
        assert synthetic_state.calls == []
    finally:
        output, _ = other.communicate("\n", timeout=60)
    assert output == "exit 5\n"
    # Once the other run ends, this run checks the tool and reaches uv or answers.
    if change == "selection":
        distribution.main()
    else:
        calls = []
        monkeypatch.setattr(distribution, "subprocess", _helper_subprocess(
            lambda arguments, **kwargs: calls.append(arguments) or subprocess.CompletedProcess(arguments, 2),
        ))
        with pytest.raises(distribution.InstallationError) as refused:
            _install(bundle, synthetic_state.state, replace=change == "replace")
        assert refused.value.exit_code == 5 and len(calls) == 1


@pytest.mark.parametrize("shape", ["directory", "link"])
def test_helper_refuses_a_tool_storage_lock_that_is_no_regular_file(bundle, synthetic_state, tmp_path, shape):
    lock = synthetic_state.tools / ".siteops-install.lock"
    target = tmp_path / "elsewhere.lock"
    if shape == "directory":
        lock.mkdir()
    else:
        target.write_bytes(b"")
        try:
            lock.symlink_to(target)
        except OSError:
            pytest.skip("Creating symbolic links is unavailable for this account.")
    with pytest.raises(distribution.DistributionError, match="uv tool storage lock must be a regular file"):
        _install(bundle, synthetic_state.state)
    assert synthetic_state.calls == []


def _run_as_siteops(scripts: Path, exposed: Path, marker: Path) -> subprocess.Popen:
    """Start a CPython copy as the tool's own siteops.exe, as a running siteops command is, and wait until it runs."""
    base = Path(sys._base_executable).parent
    shutil.copy2(base / "python.exe", scripts / "siteops.exe")
    shutil.copy2(base / "python.exe", exposed)
    for library in base.glob("*.dll"):
        shutil.copy2(library, scripts / library.name)
    running = subprocess.Popen(
        [str(scripts / "siteops.exe"), "-I", "-c",
         "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(120)", str(marker)],
        env={**os.environ, "PYTHONHOME": str(base)}, stdin=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 60
    while not marker.exists():
        assert running.poll() is None and time.monotonic() < deadline, "The stand-in siteops did not start."
        time.sleep(0.1)
    return running


@pytest.mark.skipif(os.name != "nt", reason="Windows keeps the files of a running program.")
@pytest.mark.parametrize("hold", ["running", "library", "exposed", "no-delete", "scanner", "read-only"])
def test_helper_refuses_a_windows_rebuild_while_siteops_runs(bundle, synthetic_state, monkeypatch, tmp_path, hold):
    # uv removes the tool before it rebuilds it, and fails on a file that a running siteops command holds, which
    # would leave the tool incomplete. The helper finds such a file first and changes nothing.
    tool = _synthetic_tool(synthetic_state.tools, home=synthetic_state.selected, wheel=synthetic_state.wheel)
    scripts, exposed = tool / "Scripts", synthetic_state.tools.parent / "bin" / "siteops.exe"
    library = _packages(tool) / "_speedups.cp311-win_amd64.pyd"
    library.write_bytes(b"library")
    running, release = None, None
    try:
        if hold == "running":
            running = _run_as_siteops(scripts, exposed, tmp_path / "started")
        elif hold == "read-only":
            # Opening a read-only file for writing is refused without a sharing violation, which says nothing about
            # a running siteops command, so uv reports whatever that file does to the rebuild.
            library.chmod(0o444)
            release = lambda: library.chmod(0o666)  # noqa: E731
        else:
            held = {"library": library, "exposed": exposed, "no-delete": library, "scanner": scripts / "siteops.exe"}[hold]
            # A file scanner shares writes and deletion, so it holds nothing that uv must change. A reader that
            # shares writes but not deletion still keeps uv from removing the file.
            release = hold_for_scan(held, share_write=hold in {"scanner", "no-delete"}, share_delete=hold != "no-delete")
        before = {path: path.read_bytes() for path in sorted(tool.rglob("*")) if path.is_file()}
        calls = []
        monkeypatch.setattr(distribution, "subprocess", _helper_subprocess(
            lambda arguments, **kwargs: calls.append(arguments) or subprocess.CompletedProcess(arguments, 2),
        ))
        with pytest.raises(distribution.InstallationError) as refused:
            _install(bundle, synthetic_state.state, replace=True)
        if hold in {"scanner", "read-only"}:
            assert refused.value.exit_code == 5 and len(calls) == 1
            return
        assert (refused.value.exit_code, str(refused.value)) == (10, distribution._TOOL_IN_USE)
        assert calls == []
        assert {path: path.read_bytes() for path in sorted(tool.rglob("*")) if path.is_file()} == before
    finally:
        if running is not None:
            running.kill()
            running.wait(timeout=30)
        if release is not None:
            release()
    # Once nothing holds the tool, the same rebuild reaches uv.
    with pytest.raises(distribution.InstallationError) as refused:
        _install(bundle, synthetic_state.state, replace=True)
    assert refused.value.exit_code == 5 and len(calls) == 1


@pytest.mark.parametrize(("code", "busy"), [
    (errno.EAGAIN, True), (errno.EACCES, True), (errno.EDEADLK, True), (errno.ENOLCK, False), (errno.EIO, False),
])
def test_helper_reports_another_run_only_for_a_lock_that_is_held(bundle, synthetic_state, monkeypatch, code, busy):
    # Each platform's lock call refuses a held lock with its own code, and any other failure says nothing about
    # another run.
    def refuse(*arguments):
        raise OSError(code, os.strerror(code))

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=refuse))
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=refuse))
    with pytest.raises(distribution.DistributionError) as refused:
        _install(bundle, synthetic_state.state)
    if busy:
        assert (type(refused.value), refused.value.exit_code) == (distribution.InstallationError, 9)
    else:
        assert type(refused.value) is distribution.DistributionError
        assert str(refused.value) == "The uv tool storage lock could not be taken."
    assert synthetic_state.calls == []


# The helper that v1.0.0b7 published, unchanged.
EARLIER_HELPER = SCRIPTS.parent / "tests" / "fixtures" / "compatibility" / "v1.0.0b7" / "siteops-install.py"
EARLIER_HELPER_SHA256 = "e792f27f999acb074fd845c7f6849a527373e0d61ae5230c22a751b8016d5f73"


def test_helper_declares_its_interface_for_the_bootstraps():
    source = (SCRIPTS / "siteops_distribution.py").read_text(encoding="utf-8")
    assert re.findall(r"(?m)^INSTALLER_INTERFACE = ([0-9]+)$", source) == ["2"]
    assert distribution.INSTALLER_INTERFACE == 2
    earlier = EARLIER_HELPER.read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha256(earlier).hexdigest() == EARLIER_HELPER_SHA256
    assert not re.search(rb"(?m)^INSTALLER_INTERFACE", earlier)


def test_helper_parses_with_python_3_10_grammar():
    # The selection check runs on the runtime a tool is bound to, which can still be CPython 3.10.
    source = (SCRIPTS / "siteops_distribution.py").read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 10))


def test_verified_install_ignores_package_policy_overrides(bundle, native_state):
    _, _, environment = native_state
    environment.update({
        "UV_FIND_LINKS": "https://unapproved.example.invalid/wheels",
        "UV_INDEX": "https://unapproved.example.invalid/simple",
        "UV_PYTHON": "not-the-selected-runtime",
        "UV_NO_BINARY": "1",
        "UV_LINK_MODE": "symlink",
        "PYTHONPATH": "unapproved-modules",
    })
    assert _install(bundle, native_state).version == bundle[1].version


@pytest.mark.parametrize("shell", ["bash", "powershell"])
def test_packaged_native_install_and_replacement_use_the_verified_path(
    bundle, native_state, bundle_factory, tmp_path, shell,
):
    import shlex

    uv, home, environment = native_state
    body = _platform_helpers(shell)

    def invoke(selected, replace=False):
        import tempfile

        root, manifest, archive = selected
        helper_dir = Path(tempfile.mkdtemp(prefix="helper-", dir=tmp_path))
        arguments = [
            "replace" if replace else "install", str(archive), str(root),
            manifest.repository, manifest.source_sha, manifest.source_ref,
            str(uv), str(home / "tools"), str(home / "bin"),
        ]
        if shell == "bash":
            # The bootstrap holds its installation lock on descriptor 9 while the helper installs.
            return run_script(
                f"python={shlex.quote(bash_path(Path(sys.executable)))}\n"
                + f"archive={shlex.quote(str(archive))}\nstaging={shlex.quote(str(helper_dir))}\n"
                + 'exec 9> "$staging/install.lock"\n'
                + body + '\ninstaller_helper="$(extract_installer_helper)"\ncheck_payload '
                + shlex.join(arguments) + ' || { status=$?; helper_failure >&2; exit "$status"; }',
                tmp_path, environment,
            )
        powershell = shutil.which("powershell")
        if powershell is None:
            pytest.skip("Native Windows PowerShell is unavailable.")
        wrapper = tmp_path / "install.ps1"
        phase = helper_dir / "phase.txt"
        # Record the helper's own assembly load and first archive open as phases, so a
        # timeout names the slow operation without running either twice.
        record = "    [IO.File]::WriteAllText($env:TEST_PHASE, '{}')\n"
        instrumented = body
        for line, before, after in (
            ("    Add-Type -AssemblyName System.IO.Compression.FileSystem\n", "loading-compression", None),
            ("    $zip = [IO.Compression.ZipFile]::OpenRead($Archive)\n", "opening-archive", "extracting-helper"),
        ):
            assert instrumented.count(line) == 1
            instrumented = instrumented.replace(
                line, record.format(before) + line + (record.format(after) if after else ""),
            )
        wrapper.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "function Fail([string]$message) { throw $message }\n"
            "$python = $env:TEST_PYTHON\n$download = $env:TEST_HELPER_DIR\n" + instrumented
            + "\n$installerHelper = Get-InstallerHelper $env:TEST_ARCHIVE $env:TEST_HELPER_DIR\n"
            + "\n[IO.File]::WriteAllText($env:TEST_PHASE, 'checking-payload')\n"
            + "\nCheck-Payload @(" + ",".join(
                "'" + value.replace("'", "''") + "'" for value in arguments
            ) + ")\n[IO.File]::WriteAllText($env:TEST_PHASE, 'complete')\n", encoding="utf-8",
        )
        # A fresh Windows PowerShell 5.1 process on a hosted runner has spent a full minute
        # loading System.IO.Compression.FileSystem, so allow three minutes before reporting a hang.
        return run_windows_installer(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
            environment={**environment, "TEST_PYTHON": sys.executable, "TEST_ARCHIVE": str(archive),
                         "TEST_HELPER_DIR": str(helper_dir), "TEST_PHASE": str(phase)},
            cwd=tmp_path, phase=phase, timeout=180,
        )

    first = invoke(bundle)
    assert first.returncode == 0, first.stdout + first.stderr
    newer, manifest = bundle_factory(2)
    archive, _ = publish_assets(newer, manifest, tmp_path / "next-assets")
    refused = invoke((newer, manifest, archive))
    assert refused.returncode != 0
    assert "replace" in refused.stderr.casefold()
    replaced = invoke((newer, manifest, archive), replace=True)
    assert replaced.returncode == 0, replaced.stdout + replaced.stderr
    assert manifest.version in replaced.stdout


@pytest.mark.skipif(os.name != "nt", reason="Native Windows process supervision.")
@pytest.mark.parametrize(
    "recorded", ["loading-compression", "opening-archive", "checking-payload", "private-identity-marker"],
)
def test_windows_installer_timeout_reports_only_fixed_phases_and_owned_processes(
    tmp_path, recorded,
):
    private_phase = recorded == "private-identity-marker"
    phase = tmp_path / "phase.txt"
    phase.write_bytes(recorded.encode("ascii"))
    child = "import time; time.sleep(60)"
    script = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-I', '-S', '-c', {child!r}]); "
        "time.sleep(60)"
    )
    with pytest.raises(pytest.fail.Exception) as caught:
        run_windows_installer(
            [sys.executable, "-I", "-S", "-c", script],
            environment=isolated_environment(tmp_path / "state"),
            cwd=tmp_path, phase=phase, timeout=3,
        )
    message = str(caught.value)
    assert ("phase=invalid-phase" if private_phase else f"phase={recorded},") in message
    assert re.search(r"phase_seconds=[0-9]+,", message)
    assert "processes=python.exe,python.exe" in message
    assert "private-identity-marker" not in message
    assert str(tmp_path) not in message


@pytest.mark.skipif(os.name != "nt", reason="Native Windows process supervision.")
@pytest.mark.parametrize("exit_code", [0, 9])
def test_windows_installer_preserves_completed_output_and_exit_status(tmp_path, exit_code):
    result = run_windows_installer(
        [sys.executable, "-I", "-S", "-c",
         f"import sys; print('out'); print('err',file=sys.stderr); sys.exit({exit_code})"],
        environment=isolated_environment(tmp_path / "state"), cwd=tmp_path,
        phase=tmp_path / "unused-phase",
    )
    assert result.returncode == exit_code
    assert result.stdout == "out\n"
    assert result.stderr == "err\n"
