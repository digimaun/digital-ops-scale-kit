"""Native Windows admission for shared uv storage and prerequisite tools."""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path, PureWindowsPath

import pytest

from siteops.process_supervision import _CREATE_SUSPENDED, WindowsJob
from tests.file_holds import hold_for_scan
from tests.install_skill import REFUSAL, path_advice
from tests.native_bundle import SUPPORTED_PYTHONS, publish_assets
from tests.native_bundle import bundle_factory as bundle_factory
from tests.native_uv_consumers import (
    END_OF_LIFE_PYTHON,
    MANAGED_PYTHON,
    MANAGED_PYTHON_MINOR,
    MOVED_PYTHON,
    PREVIOUS_PYTHON,
    _unavailable,
    native_uv,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bootstrap" / "siteops-bootstrap.ps1"
MANAGED_KEY = f"cpython-{MANAGED_PYTHON}-windows-x86_64-none"
PREVIOUS_KEY = f"cpython-{PREVIOUS_PYTHON}-windows-x86_64-none"
MOVED_KEY = f"cpython-{MOVED_PYTHON}-windows-x86_64-none"
END_OF_LIFE_KEY = f"cpython-{END_OF_LIFE_PYTHON}-windows-x86_64-none"
# The incomplete tool message names the tool, then the command that removes it.
_INCOMPLETE_TOOL = " is incomplete. Close every running siteops command, run "


def _uv_command(uv, arguments, **settings):
    """A printed uv command, with each setting set to the directory that the run resolved, for the command alone."""
    def quoted(value):
        return "'" + str(value).replace("'", "''") + "'"
    names = ", ".join(f"$env:{name}" for name in settings)
    assigned = "; ".join(f"$env:{name} = {quoted(value)}" for name, value in settings.items())
    return f"& {{ $saved = {names}; {assigned}; try {{ & {quoted(uv)} {arguments} }} finally {{ {names} = $saved }} }}"


def _removal_command(uv, tools, commands):
    return _uv_command(uv, "tool uninstall siteops", UV_TOOL_DIR=tools, UV_TOOL_BIN_DIR=commands)


def _incomplete_tool(tool, uv, commands):
    return (
        f"The Site Ops tool in {tool} is incomplete. Close every running siteops command, run "
        f"{_removal_command(uv, Path(tool).parent, commands)}, then run this command again."
    )


# A later patch of the pinned minor, which a new installation still does not select.
NEWER_PYTHON = f"{MANAGED_PYTHON_MINOR}.{int(MANAGED_PYTHON.rpartition('.')[2]) + 2}"
LIBRARY = f"python{MANAGED_PYTHON_MINOR.replace('.', '')}.dll"
RUNTIME_RECORD = {
    "key": MANAGED_KEY,
    "version": MANAGED_PYTHON,
    "version_parts": dict(zip(("major", "minor", "patch"), map(int, MANAGED_PYTHON.split(".")))),
    "implementation": "cpython",
    "arch": "x86_64",
    "os": "windows",
    "variant": "default",
    "libc": "none",
}
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows ACLs.")


def _functions(*names):
    source = SCRIPT.read_text(encoding="utf-8")
    bodies = []
    for name in dict.fromkeys(
        ("Read-NodeAcl", "Invoke-Tool", "Get-SystemTool", "Fail-Incomplete", "Remove-EmptyDirectory",
         "Move-StagedEntry", "Expose-MaintenanceUv", "Require-PrivateDescendants", "Invoke-Helper",
         "Get-UvCommand", "Get-RemovalCommand", "Fail-IncompleteTool", "Fail-ToolReview", "Fail-UnrecognizedTool",
         "Get-HelperInterface", "Fail-EarlierEngine", "Test-RetainedDirectory", *names),
    ):
        found = re.search(rf"(?ms)^function {name}\([^\n]*\) \{{.*?^\}}", source)
        assert found, f"The production {name} helper is missing."
        bodies.append(found.group())
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "Import-Module \"$PSHOME\\Modules\\Microsoft.PowerShell.Utility\\Microsoft.PowerShell.Utility.psd1\"\n"
        "Import-Module \"$PSHOME\\Modules\\Microsoft.PowerShell.Management\\Microsoft.PowerShell.Management.psd1\"\n"
        "function Fail([string]$message) { throw $message }\n" + "\n".join(bodies)
    )


def _runtime_functions(*names):
    source = SCRIPT.read_text(encoding="utf-8")
    helpers = tuple(
        name
        for name in (
            "Get-ManagedPythonCandidates", "Require-PrivateRuntimeTree", "Get-RuntimeFailure", "Read-PythonIdentity",
            "Require-ManagedRuntime", "Get-RuntimePatch", "Select-BoundRuntime", "Confirm-Selection",
        )
        if f"function {name}(" in source
    )
    return _functions(*names, *helpers)


def _runtime_choice():
    """The production runtime choice in Install-SiteOps as one function, for tests of a rerun without a move."""
    source = SCRIPT.read_text(encoding="utf-8")
    lines = [line for line in source.splitlines() if line.startswith(("    $target = if ($bound)", "    $moving = "))]
    assert len(lines) == 2, "The production runtime choice is missing."
    return (
        "function Select-TestRuntime([string]$Uv, [string]$Directory, [string]$Tools) {\n"
        "    $bound = Select-BoundRuntime $Directory $Tools\n" + "\n".join(lines) + "\n"
        "    return Select-ManagedPython $Uv $Directory $bound $(if ($moving) { $target } else { $null })\n}\n"
    )


def _shell(name):
    program = shutil.which(name)
    if program is None:
        pytest.skip(f"{name} is not installed on this host.")
    return program


def _run(wrapper, tmp_path, *, program="powershell.exe", **values):
    return subprocess.run(
        [program, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        cwd=tmp_path,
        env=_environment(**values),
        capture_output=True,
        text=True,
        timeout=90,
    )


def _environment(**values):
    environment = {
        key: item
        for key, item in os.environ.items()
        if not key.upper().startswith(("UV_", "PYTHON"))
    }
    environment.update({key: str(value) for key, value in values.items()})
    return environment


def _native_fixture():
    executable = os.environ.get("SITEOPS_TEST_UV")
    archive = os.environ.get("SITEOPS_TEST_UV_ARCHIVE")
    if (
        not executable
        or not archive
        or not Path(executable).is_file()
        or not Path(archive).is_file()
    ):
        if os.environ.get("CI") or os.environ.get("SITEOPS_REQUIRE_WINDOWS_UV") == "1":
            pytest.fail("Required qualified Windows uv and archive fixtures are unavailable.")
        pytest.skip("Qualified native uv and archive fixtures are not installed on this host.")
    return Path(executable), Path(archive)


def _managed_fixture(*keys: str):
    selected = os.environ.get("SITEOPS_TEST_UV_PYTHON_DIR")
    directory = Path(selected) if selected else None
    if directory is None or not all(
        (directory / key / "python.exe").is_file() for key in (MANAGED_KEY, *keys)
    ):
        if os.environ.get("CI") or os.environ.get("SITEOPS_REQUIRE_WINDOWS_UV") == "1":
            pytest.fail("The required managed Python fixture is unavailable.")
        pytest.skip("No qualified concrete managed Python fixture is installed.")
    return directory


@pytest.mark.parametrize(
    ("managed", "rights", "accepted"),
    [(False, "", True), (False, "RX", False), (True, "RX", True), (True, "M", False)],
)
def test_native_storage_distinguishes_readers_from_writers(tmp_path, managed, rights, accepted):
    directory = tmp_path / "storage"
    wrapper = tmp_path / "storage.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + "\nRequire-PrivateDataRoot $env:TEST_DIRECTORY\n"
        + (
            "\n& icacls.exe $env:TEST_DIRECTORY /grant '*S-1-5-32-545:(OI)(CI)"
            + rights
            + "' | Out-Null\n"
            "if ($LASTEXITCODE -ne 0) { throw 'Fixture ACL setup failed.' }\n"
            if rights
            else ""
        )
        + "\nRequire-PrivateDataRoot $env:TEST_DIRECTORY"
        + (" -Managed" if managed else "")
        + "\n'STORAGE_ACCEPTED'\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        env={**os.environ, "TEST_DIRECTORY": str(directory)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
    assert ("STORAGE_ACCEPTED" in result.stdout) is accepted
    if not accepted:
        assert "ROOT_DATA_ACL" in result.stderr


@pytest.mark.parametrize(
    ("setting", "value", "accepted"),
    [
        ("UV_INSECURE_HOST", "private.example.invalid", False),
        ("UV_PYTHON_DOWNLOADS_JSON_URL", "https://private.example.invalid/catalog.json", False),
        ("UV_PYTHON_INSTALL_MIRROR", "http://private.example.invalid/python", False),
        ("UV_PYTHON_INSTALL_MIRROR", "https://private.example.invalid/python", True),
        ("UV_INDEX", "https://private.example.invalid/simple", True),
    ],
)
def test_native_uv_invocation_isolates_policy_and_restores_caller_settings(
    tmp_path,
    setting,
    value,
    accepted,
):
    tool = tmp_path / "uv.cmd"
    marker = tmp_path / "called"
    tool.write_text(
        "@echo off\n"
        "if defined UV_INDEX exit /b 9\n"
        "if defined UV_CONFIG_FILE exit /b 9\n"
        'if not "%UV_TOOL_DIR%"=="%TEST_TOOL_DIR%" exit /b 9\n'
        'echo ran>"%TEST_MARKER%"\n'
        "echo uv 0.13.14 fixture\nexit /b 0\n",
        encoding="ascii",
    )
    wrapper = tmp_path / "invoke.ps1"
    wrapper.write_text(
        _functions("Invoke-Uv")
        + "\n$result = Invoke-Uv $env:TEST_UV @('--version')\n"
        + "if ([Environment]::GetEnvironmentVariable($env:TEST_SETTING) -cne $env:TEST_VALUE) "
        + "{ throw 'The caller environment changed.' }\n'UV_ACCEPTED'\n",
        encoding="utf-8",
    )
    environment = {
        key: item for key, item in os.environ.items() if not key.upper().startswith("UV_")
    }
    environment.update(
        {
            setting: value,
            "TEST_SETTING": setting,
            "TEST_VALUE": value,
            "TEST_UV": str(tool),
            "TEST_MARKER": str(marker),
            "TEST_TOOL_DIR": str(tmp_path / "tools"),
            "UV_TOOL_DIR": str(tmp_path / "tools"),
            "UV_CONFIG_FILE": str(tmp_path / "unselected.toml"),
        }
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
    assert marker.exists() is accepted
    assert value not in result.stdout + result.stderr


def _retention_admission() -> str:
    """The production lines that admit the staging for retained files before the installation changes."""
    source = SCRIPT.read_text(encoding="utf-8")
    start = "    # Staging for the retained files is admitted now"
    end = "    foreach ($assembly in $retention.Values) { Require-PrivateDataRoot $assembly }\n"
    assert source.count(start) == 1 and source.count(end) == 1
    return start + source.split(start, 1)[1].split(end, 1)[0] + end


@pytest.mark.parametrize("fault", [None, "version", "enrollment"])
def test_native_siteops_calls_run_without_the_callers_python_settings(tmp_path, fault):
    source = SCRIPT.read_text(encoding="utf-8")
    start = "    # Site Ops reads no bytecode beside its verified sources and writes none.\n"
    end = "    if ($EnrollSource) {\n        if ($env:SITEOPS_REDACT_OUTPUT -eq '1') {\n            Stage \"Installed"
    assert source.count(start) == 1 and source.count(end) == 1
    block = start + source.split(start, 1)[1].split(end, 1)[0]
    log = tmp_path / "siteops.log"
    tool = tmp_path / "siteops.cmd"
    # Records every Python, virtual environment and Conda setting that reaches the command.
    tool.write_text(
        "@echo off\n"
        'set PYTHON>>"%TEST_LOG%" 2>nul\n'
        'set VIRTUAL_ENV>>"%TEST_LOG%" 2>nul\n'
        'set CONDA_PREFIX>>"%TEST_LOG%" 2>nul\n'
        'echo call %*>>"%TEST_LOG%"\n'
        'if "%~1"=="--version" (echo siteops %TEST_REPORTED%& exit /b 0)\n'
        "exit /b %TEST_ENROLL_EXIT%\n",
        encoding="ascii",
    )
    caller = {
        "PYTHONPATH": str(tmp_path / "caller-path"),
        "PYTHONHOME": str(tmp_path / "caller-home"),
        "PYTHONSTARTUP": str(tmp_path / "caller-startup.py"),
        "PythonSafePath": "1",
        # The bootstrap's own bytecode settings replace the caller's for each call, and only there.
        "PYTHONPYCACHEPREFIX": str(tmp_path / "caller-bytecode"),
        "PYTHONDONTWRITEBYTECODE": "caller-choice",
        "VIRTUAL_ENV": str(tmp_path / "caller-venv"),
        "CONDA_PREFIX": str(tmp_path / "caller-conda"),
        "GH_TELEMETRY": "caller-choice",
    }
    wrapper = tmp_path / "siteops-calls.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Publish-Retained")
        + r"""
function Native([string]$Name) { throw 'The admitted command runs by its exact path.' }
function Stage([string]$Message) { Write-Host $Message }
function Save-CommandDirectory { throw 'The saved PATH must stay unchanged.' }
function Write-PathSteps { }
function Find-EarlierSiteOps { $null }
$expectedCommand = $env:TEST_SITEOPS
$commandDirectory = Split-Path -Parent $env:TEST_SITEOPS
$toolDirectory = 'C:\uv\tools'
$version = '1.2.3'
$NoModifyPath = $true
$uv = 'C:\uv\uv.exe'
$EnrollSource = 'demo'
$Repository = 'example/publisher'
$data = $env:TEST_DATA
Require-PrivateDataRoot $data
$download = Join-Path $data 'run'
Require-PrivateDataRoot $download
foreach ($name in @('siteops-install.zip', 'siteops-install.zip.attestation.jsonl')) {
    [IO.File]::WriteAllText((Join-Path $download $name), $name)
}
$assets = $download
$cache = Join-Path $data 'release'
$referenceDownload = $null
$callerPath = $env:PATH
try {
"""
        + _retention_admission()
        + block
        + r"""
    Write-Host 'BLOCK_COMPLETED'
} catch {
    Write-Host "BLOCK_FAILED: $_"
}
foreach ($name in $env:TEST_NAMES.Split(',')) {
    Write-Host "AFTER $name=$([Environment]::GetEnvironmentVariable($name))"
}
Write-Host "PATH_KEPT=$([string]::Equals($env:PATH, $callerPath, [StringComparison]::Ordinal))"
""",
        encoding="utf-8",
    )
    environment = {
        key: item for key, item in os.environ.items()
        if not key.upper().startswith(("PYTHON", "UV_")) and key.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX"}
    }
    environment.update(caller)
    environment.update({
        "TEST_SITEOPS": str(tool),
        "TEST_LOG": str(log),
        "TEST_REPORTED": "9.9.9" if fault == "version" else "1.2.3",
        "TEST_ENROLL_EXIT": "3" if fault == "enrollment" else "0",
        "TEST_NAMES": ",".join(caller),
        "TEST_DATA": str(tmp_path / "data"),
    })
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    logged = log.read_text(encoding="ascii").splitlines()
    calls = [line for line in logged if line.startswith("call ")]
    enroll = "call source enroll demo --source github:example/publisher"
    assert calls == (["call --version"] if fault == "version" else ["call --version", enroll])
    # Only the bootstrap's bytecode settings reach Site Ops, which then ignores bytecode beside its sources.
    settings = ["PYTHONDONTWRITEBYTECODE=1", f"PYTHONPYCACHEPREFIX={tmp_path / 'data' / 'run' / 'pycache'}"]
    assert [line for line in logged if not line.startswith("call ")] == settings * len(calls)
    expected = {
        None: "BLOCK_COMPLETED",
        "version": "BLOCK_FAILED: The exposed siteops command does not match the selected build.",
        # Site Ops is installed, so the outcome carries no failure prefix, and names the exact command to retry.
        "enrollment": f"BLOCK_FAILED: Site Ops 1.2.3 is installed, but source demo was not enrolled. To retry, run: "
                      f"& '{tool}' source enroll demo --source github:example/publisher",
    }[fault]
    assert expected in result.stdout, result.stdout + result.stderr
    # The release is retained before enrollment, so a failed enrollment keeps it for the next run.
    retained = tmp_path / "data" / "release"
    assert retained.is_dir() is (fault != "version")
    if fault != "version":
        assert sorted(item.name for item in retained.iterdir()) == [
            "siteops-install.zip", "siteops-install.zip.attestation.jsonl",
        ]
        assert (
            f"Retained files: install-downloads, engine-references, bundles and tools in {tmp_path / 'data'}, "
            "reused by the next run."
        ) in result.stdout
        removal = _removal_command("C:\\uv\\uv.exe", "C:\\uv\\tools", tmp_path)
        assert f"To remove Site Ops, run: {removal}" in result.stdout
    # The caller's own session keeps every setting, including after a failure.
    assert [line for line in result.stdout.splitlines() if line.startswith("AFTER ")] == [
        f"AFTER {name}={value}" for name, value in caller.items()
    ]
    assert "PATH_KEPT=True" in result.stdout


def _session_changes():
    """Each process environment or console encoding change in the bootstrap, with its guard."""
    inspector = r"""
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($env:TEST_SCRIPT, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'The bootstrap does not parse.' }
$changes = $ast.FindAll({
    param($node)
    ($node -is [Management.Automation.Language.InvokeMemberExpressionAst] -and
        $node.Member.Extent.Text -ceq 'SetEnvironmentVariable') -or
    ($node -is [Management.Automation.Language.AssignmentStatementAst] -and
        ($node.Left.Extent.Text -match '^\$env:' -or $node.Left.Extent.Text -ceq '[Console]::OutputEncoding'))
}, $true)
@($changes | ForEach-Object {
    $function = $null; $guarded = $false; $child = $_; $parent = $_.Parent
    while ($parent) {
        if ($parent -is [Management.Automation.Language.TryStatementAst] -and $parent.Finally -and
            ($child -eq $parent.Body -or $child -eq $parent.Finally)) { $guarded = $true }
        if (-not $function -and $parent -is [Management.Automation.Language.FunctionDefinitionAst]) {
            $function = $parent.Name
        }
        $child = $parent; $parent = $parent.Parent
    }
    [pscustomobject]@{ text = $_.Extent.Text; function = $function; guarded = $guarded }
}) | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", inspector],
        env={**os.environ, "TEST_SCRIPT": str(SCRIPT)}, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_native_session_changes_happen_only_inside_a_restoring_try():
    changes = _session_changes()
    # One runner owns every tool setting. The run's private temporary directory is the only other change.
    assert {change["function"] for change in changes} == {"Invoke-Tool", "Install-SiteOps"}
    temporary = [change["text"] for change in changes if change["function"] == "Install-SiteOps"]
    assert temporary and all(text.startswith("$env:T") for text in temporary)
    # A change before the try would stay if the pipeline stopped there.
    assert [change["text"] for change in changes if not change["guarded"]] == []


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_tool_settings_are_removed_rather_than_emptied(tmp_path, shell):
    wrapper = tmp_path / "presence.ps1"
    wrapper.write_text(
        _functions()
        + r"""
function Absent([string]$Name) { $null -eq [Environment]::GetEnvironmentVariable($Name) }
Invoke-Tool -Set @{ GH_TELEMETRY = 'false' } {
    Write-Host "DURING PYTHONPATH_ABSENT=$(Absent PYTHONPATH) GH_TELEMETRY=$env:GH_TELEMETRY"
}
Write-Host "AFTER PYTHONPATH=$env:PYTHONPATH GH_TELEMETRY_ABSENT=$(Absent GH_TELEMETRY)"
""",
        encoding="utf-8",
    )
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("UV_", "PYTHON")) and key.upper() != "GH_TELEMETRY"
    }
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        env={**environment, "PYTHONPATH": "caller"}, cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # PowerShell 7 passes $null to a .NET string as an empty one, which a program sees as set.
    assert "DURING PYTHONPATH_ABSENT=True GH_TELEMETRY=false" in result.stdout, result.stdout
    assert "AFTER PYTHONPATH=caller GH_TELEMETRY_ABSENT=True" in result.stdout, result.stdout


def test_native_stopped_tool_gives_back_every_setting(tmp_path):
    marker = tmp_path / "started"
    wrapper = tmp_path / "stop.ps1"
    wrapper.write_text(
        r"""
$legacy = $null
try { [Console]::OutputEncoding = [Text.Encoding]::GetEncoding(437); $legacy = 437 } catch [IO.IOException] { }
$run = [powershell]::Create()
[void]$run.AddScript($env:TEST_FUNCTIONS + @'

Invoke-Tool -ClearUv -KeepUv @('UV_TOOL_DIR') -Set @{ GH_TELEMETRY = 'false' } -Utf8 {
    $seen = @($env:PYTHONPATH, $env:UV_INDEX, $env:UV_TOOL_DIR, $env:GH_TELEMETRY, [Console]::OutputEncoding.CodePage)
    [IO.File]::WriteAllText($env:TEST_MARKER, ($seen -join '|'))
    Start-Sleep -Seconds 60
}
'@)
$pending = $run.BeginInvoke()
$deadline = [DateTime]::UtcNow.AddSeconds(30)
while (-not (Test-Path -LiteralPath $env:TEST_MARKER) -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 50 }
Start-Sleep -Milliseconds 200
$run.Stop()
Write-Host "INSIDE=$([IO.File]::ReadAllText($env:TEST_MARKER))"
foreach ($name in 'PYTHONPATH', 'UV_INDEX', 'UV_TOOL_DIR', 'GH_TELEMETRY') {
    Write-Host "AFTER $name=$([Environment]::GetEnvironmentVariable($name))"
}
if ($legacy) { Write-Host "ENCODING=$([Console]::OutputEncoding.CodePage)" }
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper, tmp_path,
        TEST_FUNCTIONS=_functions(), TEST_MARKER=marker,
        PYTHONPATH=tmp_path / "caller", UV_INDEX="https://caller.example.invalid/simple",
        UV_TOOL_DIR=tmp_path / "tools", GH_TELEMETRY="caller-choice",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    inside = re.search(r"INSIDE=(.*)", result.stdout).group(1).strip()
    assert inside.startswith(f"||{tmp_path / 'tools'}|false|"), inside
    assert [line for line in result.stdout.splitlines() if line.startswith("AFTER ")] == [
        f"AFTER PYTHONPATH={tmp_path / 'caller'}",
        "AFTER UV_INDEX=https://caller.example.invalid/simple",
        f"AFTER UV_TOOL_DIR={tmp_path / 'tools'}",
        "AFTER GH_TELEMETRY=caller-choice",
    ]
    if "ENCODING=" in result.stdout:
        assert inside.endswith("|65001") and "ENCODING=437" in result.stdout


# A directory name that a legacy console code page cannot represent.
UNICODE_NAME = "Zo\u00eb-\u4e2d"


def test_native_uv_directories_are_read_as_utf8_and_the_console_is_restored(tmp_path):
    reported = f"C:\\Users\\{UNICODE_NAME}\\AppData\\Roaming\\uv\\tools"
    emitter = tmp_path / "emit.py"
    emitter.write_text(
        'import os, sys\nsys.stdout.buffer.write(os.environ["TEST_REPORTED"].encode("utf-8") + b"\\r\\n")\n',
        encoding="utf-8",
    )
    tool = tmp_path / "uv.cmd"
    tool.write_text(f'@"{getattr(sys, "_base_executable", sys.executable)}" "{emitter}" %*\n', encoding="ascii")
    wrapper = tmp_path / "decode.ps1"
    wrapper.write_text(
        _functions("Invoke-Uv")
        + r"""
[Console]::OutputEncoding = [Text.Encoding]::GetEncoding(437)
try {
    $directory = Invoke-Uv $env:TEST_UV @('tool', 'dir')
    Write-Host "DECODED=$([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($directory)))"
    Write-Host "ENCODING=$([Console]::OutputEncoding.CodePage)"
} finally { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) }
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_UV=tool, TEST_REPORTED=reported)
    assert result.returncode == 0, result.stdout + result.stderr
    decoded = re.search(r"DECODED=(\S*)", result.stdout).group(1)
    assert base64.b64decode(decoded).decode("utf-8") == reported
    assert "ENCODING=437" in result.stdout


def test_native_python_identity_keeps_a_non_ascii_path(tmp_path):
    base = Path(getattr(sys, "_base_executable", sys.executable))
    link = tmp_path / UNICODE_NAME
    created = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(base.parent)],
                             capture_output=True, text=True, timeout=30)
    assert created.returncode == 0, created.stdout + created.stderr
    python = link / base.name
    wrapper = tmp_path / "identity.ps1"
    wrapper.write_text(
        _functions("Read-PythonIdentity")
        + r"""
[Console]::OutputEncoding = [Text.Encoding]::GetEncoding(437)
try {
    $identity = Read-PythonIdentity $env:TEST_PYTHON
    Write-Host "IDENTITY=$([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes([string]$identity)))"
} finally { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) }
""",
        encoding="utf-8",
    )
    try:
        result = _run(wrapper, tmp_path, TEST_PYTHON=python)
    finally:
        os.rmdir(link)
    assert result.returncode == 0, result.stdout + result.stderr
    identity = base64.b64decode(re.search(r"IDENTITY=(\S*)", result.stdout).group(1)).decode("utf-8")
    version = " ".join(map(str, sys.version_info[:3]))
    assert identity == f"cpython {version} True {python}"


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("entry", ["dot-source", "invoke-expression"])
def test_native_dot_sourcing_is_refused_before_any_change(tmp_path, shell, entry):
    run = {
        "dot-source": ". $env:TEST_SCRIPT -Release v1.0.0 -DryRun -Caller ci.yaml",
        "invoke-expression": "Invoke-Expression ([IO.File]::ReadAllText($env:TEST_SCRIPT))",
    }[entry]
    probe = (
        "$ErrorActionPreference = 'Continue'; $Release = 'mine'; $Repository = 'kept'; $DryRun = 'no'; "
        f"try {{ {run} }} catch {{ Write-Host \"REFUSED: $_\" }}; "
        # A refused run must not leave its parameters, or their validation, in the caller's scope.
        "$Caller = 'any value'; "
        "Write-Host \"PREFERENCE=$ErrorActionPreference\"; "
        "Write-Host \"VALUES=$Release|$Repository|$DryRun|$Caller\"; "
        "Write-Host \"DEFINED=$([bool](Get-Command Fail, Install-SiteOps -ErrorAction SilentlyContinue))\""
    )
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", probe],
        env={**os.environ, "TEST_SCRIPT": str(SCRIPT)}, cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REFUSED: Run siteops-bootstrap.ps1 in its own process" in result.stdout
    assert "PREFERENCE=Continue" in result.stdout
    assert "VALUES=mine|kept|no|any value" in result.stdout, result.stdout + result.stderr
    assert "DEFINED=False" in result.stdout


def _bound_entry(tmp_path):
    """The bootstrap's own entry point, with an installation that reports its options and runs a tool."""
    source = SCRIPT.read_text(encoding="utf-8")
    start = source.index("function Install-SiteOps {\n")
    parameters = source.index("\n)\n", start) + len("\n)\n")
    # The installation's last statement and the function close on consecutive lines.
    end = source.index("\n}\n}\n", start) + len("\n}\n}\n")
    entry = tmp_path / "siteops-bootstrap.ps1"
    entry.write_text(
        source[:parameters]
        + "cmd.exe /d /c exit 7\n"
        + "[IO.File]::WriteAllText($env:TEST_OUT, (ConvertTo-Json -Compress @{\n"
        + "    Release = $Release; ContentRelease = $ContentRelease; SourceCommit = $SourceCommit\n"
        + "    Repository = $Repository; SourceRef = $SourceRef; Caller = $Caller; EnrollSource = $EnrollSource\n"
        + "    Yes = [bool]$Yes; DryRun = [bool]$DryRun; Replace = [bool]$Replace; NoModifyPath = [bool]$NoModifyPath\n"
        + "    Common = @($PSBoundParameters.Keys | Where-Object {\n"
        + "        [Management.Automation.Cmdlet]::CommonParameters -contains $_ } | Sort-Object)\n"
        + "}))\n}\n"
        + source[end:],
        encoding="utf-8",
    )
    return entry


# Each option as the installation binds it when the call does not give it.
_UNSET = {
    "Release": "", "ContentRelease": "", "SourceCommit": "", "Repository": "Azure/digital-ops-scale-kit",
    "SourceRef": "refs/heads/main", "Caller": "release.yaml", "EnrollSource": "",
    "Yes": False, "DryRun": False, "Replace": False, "NoModifyPath": False, "Common": [],
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_options_bind_as_written_and_a_session_call_changes_nothing(tmp_path, shell):
    entry, out = _bound_entry(tmp_path), tmp_path / "bound.json"
    environment = {**os.environ, "TEST_ENTRY": str(entry), "TEST_OUT": str(out)}
    probe = (
        "$ErrorActionPreference = 'Continue'; cmd.exe /d /c exit 3; "
        "$before = @(Get-Module | ForEach-Object Name) -join ','; "
        "& $env:TEST_ENTRY -Release v1.0.0 -Yes:$false -DryRun:$true -Caller:ci.yaml; "
        "$status = $LASTEXITCODE; $after = @(Get-Module | ForEach-Object Name) -join ','; "
        "Write-Host \"STATUS=$status\"; "
        "Write-Host \"MODULES_KEPT=$($before -ceq $after)\"; "
        "Write-Host \"PREFERENCE=$ErrorActionPreference\""
    )
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", probe],
        env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # -Yes:$false never means -Yes.
    assert json.loads(out.read_text(encoding="utf-8")) == {
        **_UNSET, "Release": "v1.0.0", "Caller": "ci.yaml", "DryRun": True,
    }
    for observed in ("STATUS=3", "MODULES_KEPT=True", "PREFERENCE=Continue"):
        assert observed in result.stdout, result.stdout + result.stderr

    out.unlink()
    refused = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(entry), "-Caller", "unknown"],
        env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert refused.returncode == 1 and not out.exists(), refused.stdout + refused.stderr


# Every string option, by name, as a release's notes write a call.
_COMMIT = "0" * 40
_NAMED = [
    "-Release", "v1.0.0", "-ContentRelease", "", "-SourceCommit", _COMMIT,
    "-Repository", "Azure/digital-ops-scale-kit", "-SourceRef", "refs/heads/main", "-Caller", "release.yaml",
]
_ENROLL = ["-EnrollSource", "official"]


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize(("written", "windows", "core"), [
    pytest.param([*_ENROLL, "-Yes", "-NoModifyPath"], {"Yes": True, "NoModifyPath": True},
                 {"Yes": True, "NoModifyPath": True}, id="consent"),
    # Windows PowerShell -File separates each value below from its switch. Left over, the value
    # would otherwise bind to the first option the call did not give, or be dropped.
    pytest.param(["-Yes:false"], None, {"Yes": False}, id="yes-false-without-a-source"),
    pytest.param([*_ENROLL, "-Yes:false"], None, {"Yes": False}, id="yes-false"),
    pytest.param(["-Yes:false", *_ENROLL], None, {"Yes": False}, id="yes-false-first"),
    pytest.param([*_ENROLL, "-Yes:$false"], None, {"Yes": False}, id="yes-dollar-false"),
    pytest.param([*_ENROLL, "-DryRun:false"], None, {}, id="dry-run-false"),
    pytest.param([*_ENROLL, "-Replace:false"], None, {}, id="replace-false"),
    pytest.param([*_ENROLL, "-NoModifyPath:false"], None, {}, id="no-modify-path-false"),
    # PowerShell 7 leaves this value over too.
    pytest.param([*_ENROLL, "-Yes:0"], None, None, id="yes-zero"),
    pytest.param([*_ENROLL, "extra"], None, None, id="value-without-an-option"),
    pytest.param([*_ENROLL, "-DryRn"], None, None, id="undeclared-option"),
])
def test_native_options_bind_only_by_name_when_every_option_is_given(tmp_path, shell, written, windows, core):
    entry, out = _bound_entry(tmp_path), tmp_path / "bound.json"
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(entry), *_NAMED, *written],
        env={**os.environ, "TEST_ENTRY": str(entry), "TEST_OUT": str(out)},
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    bound = core if shell == "pwsh" else windows
    if bound is None:
        # Refused before the installation runs, so nothing installs or enrolls without consent.
        assert result.returncode == 1 and not out.exists(), result.stdout + result.stderr
        assert re.search(
            r"A (positional parameter|parameter) cannot be found that (accepts argument|matches parameter name)",
            " ".join(result.stderr.split()),
        ), result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    enrolled = {"EnrollSource": "official"} if "-EnrollSource" in written else {}
    assert json.loads(out.read_text(encoding="utf-8")) == {
        **_UNSET, "Release": "v1.0.0", "SourceCommit": _COMMIT, **enrolled, **bound,
    }


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("launch", ["-Command", "-File"])
@pytest.mark.parametrize("options", [
    "-Release:v1.0.0 -Release:v2.0.0",
    "-Yes:$false -Yes:$true",
    "-Release v1.0.0 -Release:v2.0.0",
    "-Release:v1.0.0 -Release v2.0.0",
    "-Rel v1.0.0 -Release:v2.0.0",
    # An abbreviation that a common parameter shares, as -D does with -Debug, names the option.
    "-D -DryRun:$false",
    "-DryRun:$false -D",
    "-E official -EnrollSource:other",
    "-EnrollSource:other -E official",
])
def test_native_an_option_given_twice_is_refused(tmp_path, shell, launch, options):
    entry, out = _bound_entry(tmp_path), tmp_path / "bound.json"
    # -File passes each word as written, so a value there carries no variable.
    command = (
        ["-Command", f"& $env:TEST_ENTRY {options}"] if launch == "-Command"
        else ["-File", str(entry), *options.replace("$", "").split()]
    )
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", *command],
        env={**os.environ, "TEST_ENTRY": str(entry), "TEST_OUT": str(out)},
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    # As binding the options directly refused it, on both PowerShells, before the installation runs.
    assert result.returncode == 1 and not out.exists(), result.stdout + result.stderr
    assert "is specified more than once" in " ".join(result.stderr.split()), result.stderr


def test_native_colon_switch_values_never_install_without_consent(tmp_path):
    # Every option is given, so a value Windows PowerShell -File separates from -Yes has no option
    # left. -DryRun and private storage keep a regression from installing anything.
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
         *_NAMED, *_ENROLL, "-DryRun", "-Yes:False"],
        env={**os.environ, "LOCALAPPDATA": str(tmp_path / "state")},
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1
    assert "A positional parameter cannot be found that accepts argument 'False'" in " ".join(
        (result.stdout + result.stderr).split()
    )


def test_native_tool_run_gives_the_environment_back_when_the_console_goes_away(tmp_path):
    # Without its console, Windows PowerShell cannot restore the output encoding, which must not
    # keep the caller's Python settings away from the session.
    out = tmp_path / "environment.txt"
    wrapper = tmp_path / "console.ps1"
    wrapper.write_text(
        _functions()
        + r"""
Add-Type -Namespace Probe -Name Console -MemberDefinition '[DllImport("kernel32.dll")] public static extern bool FreeConsole();'
$env:PYTHONPATH = 'caller-path'
try {
    Invoke-Tool -Utf8 { [void][Probe.Console]::FreeConsole() }
    $outcome = 'returned'
} catch {
    $outcome = 'failed'
}
[IO.File]::WriteAllText($env:TEST_OUT, "$outcome PYTHONPATH=$env:PYTHONPATH")
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_OUT=out)
    assert result.returncode == 0, result.stdout + result.stderr
    assert out.read_text(encoding="utf-8") == "returned PYTHONPATH=caller-path"


def test_native_system_tools_come_from_the_windows_directory(tmp_path):
    shadows = tmp_path / "shadows"
    shadows.mkdir()
    # Programs that ignore these arguments, placed where an earlier PATH entry would select them.
    system = Path(os.environ["SystemRoot"]) / "System32"
    for name in ("curl.exe", "icacls.exe"):
        shutil.copyfile(system / "hostname.exe", shadows / name)
    wrapper = tmp_path / "system-tools.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Select-Curl")
        + r"""
$env:PATH = $env:TEST_SHADOWS + ';' + $env:PATH
Write-Host "CURL=$(Select-Curl)"
Require-PrivateDataRoot $env:TEST_DATA
'DATA_ROOT_PROTECTED'
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_SHADOWS=shadows, TEST_DATA=tmp_path / "data")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"CURL={system / 'curl.exe'}".casefold() in result.stdout.casefold()
    assert "DATA_ROOT_PROTECTED" in result.stdout


@pytest.mark.parametrize("site", ["version", "verify", "discover"])
def test_native_github_cli_alone_runs_without_telemetry(tmp_path, site):
    log = tmp_path / "gh.log"
    wrapper = tmp_path / "gh.ps1"
    wrapper.write_text(
        _functions("Require-PrivateExecutablePath", "Select-GitHubCli", "Verify-ReleaseAsset", "Find-SourceCommit")
        + r"""
function Native([string]$Name) { 'Test-Gh' }
function Require-PrivateExecutablePath { }
function Test-Gh {
    [IO.File]::AppendAllText($env:TEST_LOG, "GH_TELEMETRY=$env:GH_TELEMETRY`n")
    $global:LASTEXITCODE = 1
    'gh version 2.95.0 (fixture)'
}
$gh = 'Test-Gh'
$Repository = 'example/publisher'; $SourceRef = 'refs/heads/main'; $Caller = 'release.yaml'
try {
    switch ($env:TEST_SITE) {
        'version' { $null = Select-GitHubCli }
        'verify' { Verify-ReleaseAsset 'subject' ('c' * 40) $SourceRef $Caller 'signer.yaml' }
        'discover' { $null = Find-SourceCommit 'subject' 'signer.yaml' }
    }
} catch { }
Write-Host "AFTER GH_TELEMETRY=$env:GH_TELEMETRY"
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_LOG=log, TEST_SITE=site, GH_TELEMETRY="caller-choice")
    assert result.returncode == 0, result.stdout + result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["GH_TELEMETRY=false"]
    assert "AFTER GH_TELEMETRY=caller-choice" in result.stdout


def test_windows_install_uses_the_authenticated_helper_and_native_uv():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "function Select-Uv(" in source
    assert "function Select-ManagedPython(" in source
    assert "6590eab7ee7abf178b34ac8213e3b9ecff61c79c04a4f84cc381481cd0269113" in source
    assert "36d6a6f3f23f538a97159440df12708d52759a2725080fba6799436688edb17e" in source
    assert "Check-Payload @($mode, $archive, $bundle" in source
    assert source.index("attestation verify") < source.index(
        "$installerHelper = Get-InstallerHelper"
    )
    assert source.index("$installerHelper = Get-InstallerHelper") < source.index(
        "Check-Payload @($mode, $archive, $bundle"
    )
    assert "tool uninstall siteops" in source
    assert "pipx" not in source.lower()
    assert "Python.Python." not in source


def test_windows_install_admits_storage_and_runtime_before_execution():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "Ensure-UvStorage $toolDirectory" in source
    assert "Ensure-UvStorage $commandDirectory" in source
    assert "Ensure-UvStorage $pythonDirectory" in source
    runtime_selection = source.split("function Select-ManagedPython(", 1)[1].split("\n}\n", 1)[0]
    admission = source.split("function Require-ManagedRuntime(", 1)[1].split("\n}\n", 1)[0]
    order = [
        "Require-PrivateDataRoot (Split-Path -Parent $Python) -Managed",
        "Test-Path -LiteralPath $Python -PathType Leaf",
        "Require-PrivateRuntimeTree (Split-Path -Parent $Python) $Directory $Python",
        "Read-PythonIdentity $Python",
    ]
    assert [admission.index(step) for step in order] == sorted(admission.index(step) for step in order)
    # Every managed interpreter runs first through that admission, and only there.
    assert source.count("Read-PythonIdentity $") == 1
    bound = source.split("function Select-BoundRuntime(", 1)[1].split("\n}\n", 1)[0]
    for body in (bound, runtime_selection):
        assert "Require-ManagedRuntime $Directory" in body
        assert "& $" not in body and "Read-PythonIdentity" not in body
    assert "'python', 'list'" not in source
    flow = source.split("    $uv = Select-Uv $data $download $curl\n", 1)[1]
    steps = [
        "$bound = Select-BoundRuntime $pythonDirectory $toolDirectory",
        "Require-PrivateRuntimeTree $toolHome $toolDirectory",
        "Confirm-Selection $bound.Python $toolDirectory -Replace:$Replace",
        "$python = Select-ManagedPython $uv $pythonDirectory $bound",
        "$installed = Check-Payload",
    ]
    assert [flow.index(step) for step in steps] == sorted(flow.index(step) for step in steps)
    # The command is spelled only in the remedy that a provisioning failure names, with the admitted uv and the
    # runtime directory that the run resolved.
    assert source.count("python install $Version") == source.count(
        '$prepare = Get-UvCommand $Uv "python install $Version --no-bin --no-registry --no-config --system-certs" (\n'
        "        [ordered]@{ UV_PYTHON_INSTALL_DIR = $pythonDirectory })"
    ) == 1
    assert "then retry. To prepare it, run: $prepare\"" in source
    assert "'--no-bin', '--no-registry'" in source
    assert f"$pinned = '{MANAGED_PYTHON}'" in runtime_selection
    assert '"cpython-$version-windows-x86_64-none"' in runtime_selection


def test_windows_maintenance_uv_goes_to_the_directory_uv_reports():
    # As on Linux, the maintenance uv sits beside siteops in the directory that uv tool dir --bin reports.
    source = SCRIPT.read_text(encoding="utf-8")
    flow = source.split("    $uv = Select-Uv $data $download $curl\n", 1)[1]
    steps = [
        "$commandDirectory = Invoke-Uv $uv @('tool', 'dir', '--bin')",
        "Ensure-UvStorage $commandDirectory",
        "if (-not $script:UvOnPath) { Expose-MaintenanceUv $uv $commandDirectory }",
        "$bound = Select-BoundRuntime $pythonDirectory $toolDirectory",
    ]
    assert [flow.index(step) for step in steps] == sorted(flow.index(step) for step in steps)
    assert "USERPROFILE" not in source.split("function Select-Uv(", 1)[1].split("\n}\n", 1)[0]


def test_windows_retained_proof_and_archive_paths_are_admitted_before_verification():
    source = SCRIPT.read_text(encoding="utf-8")
    # The retained release is admitted, even when it is empty, before its entries are counted.
    flow = source.split("    $cacheRoot = Join-Path $data 'install-downloads'\n", 1)[1]
    assert flow.index("Require-PrivateDataRoot $cacheRoot") < flow.index("if (Test-RetainedDirectory $cache) {") < (
        flow.index("Get-ChildItem -LiteralPath $cache -Force")
    )
    assert source.index("Require-PrivateExecutablePath $asset $assets") < source.index(
        "Verify-ReleaseAsset $archive $engineCommit"
    )
    assert source.index("Require-PrivateExecutablePath $path $referenceAssets") < source.index(
        "Verify-ReleaseAsset $referencePath $SourceCommit"
    )
    # Retained files are assembled in staging and published with one rename.
    assert "Move-StagedEntry $Assembly $Target -Directory" in source
    assert "Publish-Retained $cache $retention.Release $download" in source
    assert "[IO.File]::Copy($source, $target" not in source


def test_windows_every_staged_move_waits_out_a_brief_hold():
    # A scanner can hold any file that the run just wrote, so every move goes through the one that waits for it.
    source = SCRIPT.read_text(encoding="utf-8")
    helper = re.search(r"(?ms)^function Move-StagedEntry\([^\n]*\) \{.*?^\}", source)
    assert helper, "The production Move-StagedEntry helper is missing."
    remainder = source.replace(helper.group(), "")
    assert "::Move(" not in remainder and "Move-Item" not in remainder and "Rename-Item" not in remainder


@pytest.mark.parametrize(
    ("tamper", "expected"),
    [
        ("", "ARCHIVE_ACCEPTED"),
        ("archive", "native uv archive differs"),
        ("executable", "retained native uv executable differs"),
    ],
)
def test_native_pinned_archive_and_executable_bytes(tmp_path, tamper, expected):
    executable, archive = _native_fixture()
    wrapper = tmp_path / "pinned.ps1"
    wrapper.write_text(
        _functions("Require-PrivateExecutablePath", "Assert-UvArchive", "Assert-PinnedUv")
        + """
$target = Join-Path $env:TEST_HOME 'uv.exe'
Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $env:TEST_HOME 'uv-windows.zip')
if ($env:TEST_TAMPER -eq 'archive') {
    [IO.File]::AppendAllText((Join-Path $env:TEST_HOME 'uv-windows.zip'), 'x')
}
Assert-UvArchive (Join-Path $env:TEST_HOME 'uv-windows.zip') $target
if ($env:TEST_TAMPER -eq 'executable') { [IO.File]::AppendAllText($target, 'x') }
Assert-PinnedUv $target $env:TEST_HOME
'ARCHIVE_ACCEPTED'
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        TEST_HOME=tmp_path,
        TEST_ARCHIVE=archive,
        TEST_TAMPER=tamper,
    )
    assert (result.returncode == 0) is (not tamper), result.stdout + result.stderr
    assert expected in (result.stdout if not tamper else result.stderr)


_OTHER_UV = (
    "Keep: the other uv installation unchanged. Site Ops installs with the pinned uv 0.13.14 copy, and no action is "
    "needed."
)
# A plain private file of another uv release, as v1.0.0b7 placed, and a location that is no such file.
_ANOTHER_UV = "is not uv 0.13.14 and stays unchanged. No action is needed."
_OCCUPIED_UV = (
    "stays unchanged, and this installation never runs it, because it is not a plain file that only you or "
    "administrators can change."
)


# Anything already at the maintenance location stays as it is, never runs and is never selected.
@pytest.mark.parametrize(
    ("occupant", "expected"),
    [
        pytest.param(occupant, expected, id=occupant) for occupant, expected in (
            ("path", _OTHER_UV), ("empty", "MAINTENANCE_EXPOSED"), ("other", _ANOTHER_UV),
            ("pinned", "MAINTENANCE_KEPT"), ("link", _OCCUPIED_UV), ("dangling", _OCCUPIED_UV),
            # The pinned bytes in a file that other users can change are never read as the maintenance uv.
            ("writable-pinned", _OCCUPIED_UV),
            ("qualified", "Keep: the selected qualified uv installation."),
        )
    ],
)
def test_native_uv_selection_preserves_other_tools_and_exposes_only_when_absent(
    tmp_path,
    occupant,
    expected,
):
    executable, archive = _native_fixture()
    wrapper = tmp_path / "select-uv.ps1"
    wrapper.write_text(
        _functions(
            "Require-PrivateDataRoot",
            "Ensure-UvStorage",
            "Require-PrivateExecutablePath",
            "Assert-UvArchive",
            "Assert-PinnedUv",
            "Select-Uv",
            "Expose-MaintenanceUv",
        )
        + """
function Stage([string]$message) { Write-Host $message }
function Native([string]$name) {
    if ($env:TEST_EXISTING) { return $env:TEST_EXISTING }
    return $null
}
$env:USERPROFILE = $env:TEST_PROFILE
$data = Join-Path $env:TEST_HOME 'siteops'
Require-PrivateDataRoot $data
$cache = Join-Path $data 'tools\\uv\\0.13.14'
Ensure-UvStorage $cache
Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $cache 'uv-windows.zip')
Copy-Item -LiteralPath $env:TEST_QUALIFIED -Destination (Join-Path $cache 'uv.exe')
$expected = Join-Path $cache 'uv.exe'
if ($env:TEST_OCCUPANT -ceq 'qualified') {
    # A qualified uv on PATH is used as it is, so nothing is placed for maintenance.
    $qualified = Join-Path $env:TEST_HOME 'qualified'
    Ensure-UvStorage $qualified
    $env:TEST_EXISTING = Join-Path $qualified 'uv.exe'
    Copy-Item -LiteralPath $env:TEST_QUALIFIED -Destination $env:TEST_EXISTING
    $expected = $env:TEST_EXISTING
}
$selected = Select-Uv $data $env:TEST_HOME $null
if ($selected -cne $expected) { throw 'Wrong uv selected.' }
$commandDirectory = if ($env:UV_TOOL_BIN_DIR) { $env:UV_TOOL_BIN_DIR } else { Join-Path $env:USERPROFILE '.local\\bin' }
Ensure-UvStorage $commandDirectory
if (-not $script:UvOnPath) { Expose-MaintenanceUv $selected $commandDirectory }
"REFUSED=$([bool]$script:RefusedMaintenanceUv)"
$exposed = Join-Path $env:USERPROFILE '.local\\bin\\uv.exe'
if ($env:TEST_EXISTING -and (Test-Path -LiteralPath $exposed)) {
    throw 'Another uv was replaced.'
}
if ($env:TEST_OCCUPANT -ceq 'empty') {
    Assert-PinnedUv $exposed (Split-Path -Parent $exposed)
    'MAINTENANCE_EXPOSED'
}
if ($env:TEST_OCCUPANT -ceq 'pinned') { 'MAINTENANCE_KEPT' }
""",
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    profile.mkdir()
    existing = ""
    if occupant == "path":
        existing = tmp_path / "existing" / "uv.exe"
        existing.parent.mkdir()
        shutil.copy2(shutil.which("where.exe"), existing)
    maintenance = profile / ".local" / "bin" / "uv.exe"
    target = executable if occupant == "link" else tmp_path / "missing" / "uv.exe"
    if occupant in {"other", "pinned", "writable-pinned", "link", "dangling"}:
        maintenance.parent.mkdir(parents=True)
    if occupant == "other":
        maintenance.write_bytes(b"another tool; never execute this marker")
    elif occupant in {"pinned", "writable-pinned"}:
        shutil.copy2(executable, maintenance)
        if occupant == "writable-pinned":
            subprocess.run(
                ["icacls.exe", str(maintenance), "/grant", "*S-1-5-32-545:(M)"],
                capture_output=True, text=True, check=True, timeout=20,
            )
    elif occupant in {"link", "dangling"}:
        try:
            maintenance.symlink_to(target)
        except OSError as error:
            if error.winerror == 1314 and os.environ.get("SITEOPS_REQUIRE_WINDOWS_SYMLINK_REJECTION") != "1":
                pytest.skip("This host cannot create the required file link.")
            raise
    before = maintenance.read_bytes() if occupant in {"other", "pinned", "writable-pinned"} else None
    result = _run(
        wrapper,
        tmp_path,
        TEST_HOME=tmp_path,
        TEST_PROFILE=profile,
        TEST_ARCHIVE=archive,
        TEST_QUALIFIED=executable,
        TEST_EXISTING=existing,
        TEST_OCCUPANT=occupant,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert expected in result.stdout
    # Only an occupant that the run refused keeps the command directory off the saved PATH.
    assert ("REFUSED=True" in result.stdout) is (expected == _OCCUPIED_UV)
    if occupant == "pinned":
        assert _OTHER_UV not in result.stdout and "Maintenance uv:" not in result.stdout
    if occupant == "path":
        assert existing.read_bytes() == Path(shutil.which("where.exe")).read_bytes()
    if before is not None:
        assert maintenance.read_bytes() == before
    if occupant in {"link", "dangling"}:
        # Windows reads a link's target back in its \\?\ form, which names the same path.
        link = os.readlink(maintenance)
        assert maintenance.is_symlink() and Path(link.removeprefix("\\\\?\\")) == target


# The bootstrap that v1.0.0b7 published, unchanged.
EARLIER_BOOTSTRAP = ROOT / "tests" / "fixtures" / "compatibility" / "v1.0.0b7" / "siteops-bootstrap.ps1"


@pytest.mark.parametrize("on_path", [False, True], ids=["off-path", "on-path"])
def test_native_earlier_bootstrap_after_removal_needs_the_maintenance_directory_on_path(tmp_path, on_path):
    # The removal command leaves the maintenance uv 0.13.14 in uv's command directory. The v1.0.0b7 bootstrap stops
    # at it when no uv.exe is on PATH, and leaves it as it is, without running it, when PATH finds it there, which
    # the guide's rollback row arranges.
    executable, _ = _native_fixture()
    previous = native_uv(previous=True)
    previous_archive = os.environ.get("SITEOPS_TEST_UV_PREVIOUS_ARCHIVE")
    if not previous_archive or not Path(previous_archive).is_file():
        _unavailable("SITEOPS_TEST_UV_PREVIOUS_ARCHIVE must name the uv 0.12.20 Windows archive.")
    source = EARLIER_BOOTSTRAP.read_text(encoding="utf-8")
    functions = [
        re.search(rf"(?ms)^function {name}\([^\n]*\) \{{.*?^\}}", source).group()
        for name in ("Read-NodeAcl", "Native", "Require-PrivateDataRoot", "Ensure-UvStorage",
                     "Require-PrivateExecutablePath", "Assert-UvArchive", "Assert-PinnedUv", "Select-Uv")
    ]
    wrapper = tmp_path / "earlier.ps1"
    wrapper.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "Import-Module \"$PSHOME\\Modules\\Microsoft.PowerShell.Utility\\Microsoft.PowerShell.Utility.psd1\"\n"
        "Import-Module \"$PSHOME\\Modules\\Microsoft.PowerShell.Management\\Microsoft.PowerShell.Management.psd1\"\n"
        "function Fail([string]$Message) { Write-Host ('FAIL: ' + $Message); exit 1 }\n"
        "function Stage([string]$Message) { Write-Host ('STAGE: ' + $Message) }\n"
        + "\n".join(functions)
        + """
$env:USERPROFILE = $env:TEST_PROFILE
$data = Join-Path $env:TEST_HOME 'siteops'
Require-PrivateDataRoot $data
Ensure-UvStorage (Join-Path $data 'tools\\uv')
$cache = Join-Path $data 'tools\\uv\\0.12.20'
Require-PrivateDataRoot $cache
Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $cache 'uv-windows.zip')
Copy-Item -LiteralPath $env:TEST_PREVIOUS -Destination (Join-Path $cache 'uv.exe')
$env:Path = $env:TEST_PATH
$selected = Select-Uv $data $env:TEST_HOME 'curl.exe'
Write-Host ('SELECTED ' + $selected)
""",
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    commands = profile / ".local" / "bin"
    commands.mkdir(parents=True)
    shutil.copy2(executable, commands / "uv.exe")
    maintenance = (commands / "uv.exe").read_bytes()
    system = str(Path(os.environ["SystemRoot"]) / "System32")
    result = _run(
        wrapper,
        tmp_path,
        TEST_HOME=tmp_path,
        TEST_PROFILE=profile,
        TEST_ARCHIVE=previous_archive,
        TEST_PREVIOUS=previous,
        TEST_PATH=f"{commands};{system}" if on_path else system,
    )
    lines = result.stdout.splitlines()
    if on_path:
        assert result.returncode == 0, result.stdout + result.stderr
        assert lines == [
            "STAGE: Keep: the other uv installation unchanged. Use a pinned Site Ops tooling copy.",
            f"SELECTED {tmp_path / 'siteops' / 'tools' / 'uv' / '0.12.20' / 'uv.exe'}",
        ]
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert lines[-1] == "FAIL: The retained native uv executable differs from the selected release."
    assert (commands / "uv.exe").read_bytes() == maintenance
    rollback = next(line for line in (ROOT / "docs" / "install-siteops.md").read_text(encoding="utf-8").splitlines()
                    if line.startswith("| Return to a release before v1.0.0b8 |"))
    assert "`$env:Path = '<command directory>;' + $env:Path` in PowerShell" in rollback


@pytest.mark.parametrize("ambient", ["writable", "writable-qualified", "file-link"])
def test_native_uv_selection_keeps_unadmitted_ambient_tool_and_uses_pinned_cache(
    tmp_path, ambient,
):
    executable, archive = _native_fixture()
    wrapper = tmp_path / "select.ps1"
    wrapper.write_text(
        _functions(
            "Require-PrivateDataRoot", "Ensure-UvStorage", "Require-PrivateExecutablePath",
            "Assert-UvArchive", "Assert-PinnedUv", "Select-Uv",
        )
        + """
function Native([string]$name) { return $env:TEST_AMBIENT }
function Stage([string]$message) { Write-Host $message }
$data = Join-Path $env:TEST_HOME 'siteops'
Require-PrivateDataRoot $data
$cache = Join-Path $data 'tools\\uv\\0.13.14'
Ensure-UvStorage $cache
Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $cache 'uv-windows.zip')
Copy-Item -LiteralPath $env:TEST_QUALIFIED -Destination (Join-Path $cache 'uv.exe')
$selected = Select-Uv $data $env:TEST_HOME $null
if ($selected -cne (Join-Path $cache 'uv.exe')) { throw 'Wrong uv selected.' }
'PINNED_CACHE_SELECTED'
""",
        encoding="utf-8",
    )
    outside = tmp_path / "other"
    outside.mkdir()
    ambient_uv = outside / "uv.exe"
    if ambient in {"writable", "writable-qualified"}:
        if ambient == "writable-qualified":
            shutil.copy2(executable, ambient_uv)
        else:
            ambient_uv.write_bytes(b"another tool; never execute this marker")
        grant = subprocess.run(
            ["icacls.exe", str(outside), "/grant", "*S-1-5-32-545:(OI)(CI)M"],
            capture_output=True, text=True, timeout=20,
        )
        if grant.returncode:
            pytest.skip("The test user cannot change the synthetic ambient-tool ACL.")
    else:
        try:
            ambient_uv.symlink_to(executable)
        except OSError as error:
            if error.winerror == 1314 and os.environ.get("SITEOPS_REQUIRE_WINDOWS_SYMLINK_REJECTION") != "1":
                pytest.skip("This host cannot create the required file link.")
            raise
    before = ambient_uv.read_bytes() if ambient == "writable" else None
    try:
        result = _run(
            wrapper, tmp_path, TEST_HOME=tmp_path, TEST_ARCHIVE=archive,
            TEST_QUALIFIED=executable, TEST_AMBIENT=ambient_uv,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Keep: the other uv installation unchanged" in result.stdout
        assert "PINNED_CACHE_SELECTED" in result.stdout
        if before is not None:
            assert ambient_uv.read_bytes() == before
        elif ambient == "writable-qualified":
            assert ambient_uv.read_bytes() == executable.read_bytes()
        else:
            assert ambient_uv.is_symlink() and ambient_uv.resolve() == executable
    finally:
        if ambient in {"writable", "writable-qualified"}:
            subprocess.run(
                ["icacls.exe", str(outside), "/remove:g", "*S-1-5-32-545"],
                capture_output=True, text=True, check=True, timeout=20,
            )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("other_state", ["incomplete", "writable"])
def test_native_runtime_selection_ignores_unrelated_candidate(tmp_path, existing, other_state):
    source = _managed_fixture() / MANAGED_KEY
    managed = tmp_path / "managed"
    selected = managed / source.name
    shutil.copytree(source, selected)
    other = managed / f"cpython-{NEWER_PYTHON}-windows-x86_64-none"
    other.mkdir()
    marker = other / "operator-file"
    marker.write_bytes(b"unrelated runtime")
    if other_state == "writable":
        shutil.copy2(shutil.which("where.exe"), other / "python.exe")
        grant = subprocess.run(
            ["icacls.exe", str(other), "/grant", "*S-1-5-32-545:(OI)(CI)M"],
            capture_output=True, text=True, timeout=20,
        )
        if grant.returncode:
            pytest.skip("The test user cannot change the unrelated runtime ACL.")
    tools = tmp_path / "tools"
    tools.mkdir()
    if existing:
        current = tools / "siteops"
        current.mkdir()
        (current / "pyvenv.cfg").write_text(
            f"version_info = {MANAGED_PYTHON}\nhome = {selected}\n", encoding="utf-8",
        )
    wrapper = tmp_path / "select-python.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython",
        )
        + _runtime_choice()
        + """
function Stage([string]$message) { }
function Invoke-Uv { throw 'Unselected uv operation.' }
$python = Select-TestRuntime 'unused' $env:TEST_MANAGED $env:TEST_TOOLS
if ($python -cne $env:TEST_SELECTED) { throw 'Wrong runtime selected.' }
'SAFE_RUNTIME_SELECTED'
""",
        encoding="utf-8",
    )
    try:
        result = _run(
            wrapper, tmp_path, TEST_MANAGED=managed, TEST_TOOLS=tools,
            TEST_SELECTED=selected / "python.exe",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "SAFE_RUNTIME_SELECTED" in result.stdout
        assert marker.read_bytes() == b"unrelated runtime"
    finally:
        if other_state == "writable":
            subprocess.run(
                ["icacls.exe", str(other), "/remove:g", "*S-1-5-32-545"],
                capture_output=True, text=True, check=True, timeout=20,
            )


def test_native_runtime_selection_refuses_unsafe_selected_candidate(tmp_path):
    source = _managed_fixture() / MANAGED_KEY
    managed = tmp_path / "managed"
    selected = managed / source.name
    shutil.copytree(source, selected)
    executable = selected / "python.exe"
    grant = subprocess.run(
        ["icacls.exe", str(executable), "/grant", "*S-1-5-32-545:M"],
        capture_output=True, text=True, timeout=20,
    )
    if grant.returncode:
        pytest.skip("The test user cannot change the selected runtime ACL.")
    wrapper = tmp_path / "unsafe-python.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython",
        )
        + _runtime_choice()
        + """
function Stage([string]$message) { }
function Invoke-Uv { throw 'Unselected uv operation.' }
Select-TestRuntime 'unused' $env:TEST_MANAGED $env:TEST_TOOLS
""",
        encoding="utf-8",
    )
    try:
        result = _run(wrapper, tmp_path, TEST_MANAGED=managed, TEST_TOOLS=tmp_path / "tools")
        assert result.returncode != 0
        assert "TOOL_ACL" in result.stderr
    finally:
        subprocess.run(
            ["icacls.exe", str(executable), "/remove:g", "*S-1-5-32-545"],
            capture_output=True, text=True, check=True, timeout=20,
        )


@pytest.mark.parametrize("existing", [False, True])
def test_native_managed_runtime_uses_concrete_patch_path_and_existing_binding(tmp_path, existing):
    executable, _ = _native_fixture()
    managed = _managed_fixture()
    concrete = managed / MANAGED_KEY / "python.exe"
    tools = tmp_path / "tools"
    tools.mkdir()
    wrapper = tmp_path / "python.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot",
            "Require-PrivateExecutablePath",
            "Invoke-Uv",
            "Select-ManagedPython",
        )
        + _runtime_choice()
        + """
function Stage([string]$message) { }
$env:UV_PYTHON_INSTALL_DIR = $env:TEST_PYTHON_DIR
$python = Select-TestRuntime $env:TEST_UV $env:TEST_PYTHON_DIR $env:TEST_TOOLS
if ($python -cne $env:TEST_CONCRETE) { throw 'The minor alias was selected.' }
'CONCRETE_PYTHON_ACCEPTED'
""",
        encoding="utf-8",
    )
    if existing:
        current = tools / "siteops"
        current.mkdir()
        (current / "pyvenv.cfg").write_text(
            f"version_info = {MANAGED_PYTHON}\nhome = {concrete.parent}\n",
            encoding="utf-8",
        )
    result = _run(
        wrapper,
        tmp_path,
        TEST_PYTHON_DIR=managed,
        TEST_UV=executable,
        TEST_TOOLS=tools,
        TEST_CONCRETE=concrete,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CONCRETE_PYTHON_ACCEPTED" in result.stdout


@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [
        (0, "HELPER_INSTALLED"),
        (2, "Use -Replace"),
        (3, "exposed command belongs"),
        (4, " has Python startup files that its uv release does not write. Review it, then run "),
        (5, _INCOMPLETE_TOOL),
        (7, " was built by a uv release that this installer does not recognize. Run "),
        (8, " uses a runtime other than the selected one. Review it, then run "),
        (1, "FAIL: The installed runtime differs. Inspect the tool."),
        (9, "FAIL: The bundle or installed payload failed validation."),
        ("long", "FAIL: " + "x" * 1024 + "\n"),
    ],
)
def test_native_fresh_archive_helper_runs_with_isolated_python_and_maps_exit(
    tmp_path,
    exit_code,
    expected,
):
    python = _managed_fixture() / MANAGED_KEY / "python.exe"
    archive = tmp_path / "bundle.zip"
    helper = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['TEST_INVOCATION']).write_text(json.dumps(sys.argv[1:]))\n"
        # Bytecode goes to the run's prefix, never beside the helper.
        "assert sys.dont_write_bytecode and sys.pycache_prefix == os.environ['TEST_PREFIX']\n"
        + {
            1: "sys.stderr.write('The installed runtime differs.\\x07\\r\\nInspect the tool.\\n')\n",
            "long": "sys.stderr.write('x' * 5000 + '\\n'); raise SystemExit(1)\n",
        }.get(exit_code, "")
        + f"if {exit_code if isinstance(exit_code, int) else 0}: raise SystemExit({exit_code})\n"
        "print(json.dumps({'version':'1.0.0','wheel':'wheels/siteops-1.0.0.whl'}))\n"
    )
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("siteops-install.py", helper)
    wrapper = tmp_path / "install.ps1"
    wrapper.write_text(
        _functions("Require-PrivateExecutablePath", "Get-InstallerHelper", "Check-Payload")
        + _REPORTED_FAIL
        + """
$python = $env:TEST_PYTHON
$download = $env:TEST_HOME
$toolDirectory = Join-Path $env:TEST_HOME 'tools'
$commandDirectory = Join-Path $env:TEST_HOME 'bin'
$toolHome = Join-Path $toolDirectory 'siteops'
$uv = $env:TEST_UV
$installerHelper = Get-InstallerHelper $env:TEST_ARCHIVE $env:TEST_HOME
Require-PrivateExecutablePath $installerHelper $env:TEST_HOME
$mode = if ($env:TEST_REPLACE) { 'replace' } else { 'install' }
$installed = Check-Payload @($mode, $env:TEST_ARCHIVE, (Join-Path $env:TEST_HOME 'bundle'),
    'example/siteops', ('c'*40), 'refs/heads/main',
    $env:TEST_UV, (Join-Path $env:TEST_HOME 'tools'), (Join-Path $env:TEST_HOME 'bin'))
if ($installed.version -cne '1.0.0') { throw 'Wrong helper result.' }
'HELPER_INSTALLED'
""",
        encoding="utf-8",
    )
    invocation = tmp_path / "invocation.json"
    result = _run(
        wrapper,
        tmp_path,
        TEST_PYTHON=python,
        TEST_ARCHIVE=archive,
        TEST_HOME=tmp_path,
        TEST_UV=tmp_path / "uv.exe",
        TEST_INVOCATION=invocation,
        TEST_REPLACE="1",
        TEST_PREFIX=tmp_path / "pycache",
    )
    assert (result.returncode == 0) is (exit_code == 0), result.stdout + result.stderr
    if exit_code == 5:
        expected = _incomplete_tool(tmp_path / "tools" / "siteops", tmp_path / "uv.exe", tmp_path / "bin")
    elif exit_code in (4, 7, 8):
        # Each refusal names the command that removes this installation from the storage that the run resolved.
        expected += _removal_command(tmp_path / "uv.exe", tmp_path / "tools", tmp_path / "bin")
    assert expected in result.stdout
    assert not (tmp_path / "__pycache__").exists() and not (tmp_path / "pycache").exists()
    assert json.loads(invocation.read_text(encoding="utf-8"))[0] == "replace"


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_installer_helper_entries_are_compared_ordinally(tmp_path, shell):
    program = _shell(shell)
    cases = {
        "exact": ((), "EXTRACTED"),
        # An entry spelled with U+00AD is another file, not a second copy of a selected name.
        "soft-hyphen": (("bun\u00addle.json", "siteops-instal\u00adl.py"), "EXTRACTED"),
        "metadata-letter-case": (("BUNDLE.JSON",), "The bundle has no valid version metadata."),
        "helper-letter-case": (
            ("SITEOPS-INSTALL.PY",),
            "The authenticated release has no valid installer helper.",
        ),
    }
    for name, (extra, _) in cases.items():
        (tmp_path / name).mkdir()
        with zipfile.ZipFile(tmp_path / f"{name}.zip", "w") as package:
            for entry in ("bundle.json", "siteops-install.py", *extra):
                package.writestr(entry, '{"package": {"version": "1.0.0"}}')
    wrapper = tmp_path / "entries.ps1"
    wrapper.write_text(
        _functions("Get-InstallerHelper")
        + """
foreach ($name in $env:TEST_CASES.Split(',')) {
    $result = try {
        $helper = Get-InstallerHelper (Join-Path $env:TEST_HOME "$name.zip") (Join-Path $env:TEST_HOME $name) '1.0.0'
        if ($helper -cne (Join-Path (Join-Path $env:TEST_HOME $name) 'siteops-install.py')) { throw 'Wrong helper.' }
        'EXTRACTED'
    } catch { "$_" }
    $name + '=' + $result
}
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper, tmp_path, program=program, TEST_HOME=tmp_path, TEST_CASES=",".join(cases)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == {
        name: expected for name, (_, expected) in cases.items()
    }


def test_native_qualified_uv_is_reused_without_creating_a_tooling_cache(tmp_path):
    executable, _ = _native_fixture()
    wrapper = tmp_path / "reuse.ps1"
    wrapper.write_text(
        _functions(
            "Require-PrivateDataRoot",
            "Ensure-UvStorage",
            "Require-PrivateExecutablePath",
            "Assert-UvArchive",
            "Assert-PinnedUv",
            "Select-Uv",
        )
        + """
function Native([string]$name) { return $env:TEST_UV }
function Stage([string]$message) { Write-Host $message }
$data = Join-Path $env:TEST_HOME 'siteops'
Require-PrivateDataRoot $data
$selected = Select-Uv $data $env:TEST_HOME $null
if ($selected -cne $env:TEST_UV -or (Test-Path -LiteralPath (Join-Path $data 'tools'))) {
    throw 'The existing qualified uv was not preserved.'
}
'QUALIFIED_REUSED'
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_UV=executable, TEST_HOME=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "QUALIFIED_REUSED" in result.stdout


@pytest.mark.parametrize(
    "operation", ["retained-move", "retained-empty", "pinned-copy", "maintenance", "maintenance-move"],
)
def test_native_storage_that_refuses_a_change_is_reported_without_raw_errors(tmp_path, operation):
    # Antivirus or an access rule can refuse a move or copy with UnauthorizedAccessException rather than IOException.
    # .NET reports a refused directory move as IOException, so these rules keep a file in place or refuse a copy.
    denied = tmp_path / ("download" if operation == "pinned-copy" else "denied")
    deny_removal = """
function Deny-Removal([string]$File) {
    & icacls.exe $File /deny '*S-1-1-0:(DE)' | Out-Null
    & icacls.exe (Split-Path -Parent $File) /deny '*S-1-1-0:(DC)' | Out-Null
}
"""
    body = {
        "retained-move": """
$download = Join-Path $env:TEST_HOME 'download'
Require-PrivateDataRoot $download
$assembly = Join-Path $download 'retain-release'
Require-PrivateDataRoot $assembly
$source = $env:TEST_DENIED
[void][IO.Directory]::CreateDirectory($source)
[IO.File]::WriteAllText((Join-Path $source 'siteops-install.zip'), 'archive')
Deny-Removal (Join-Path $source 'siteops-install.zip')
'RETAINED=' + (Publish-Retained (Join-Path $env:TEST_HOME 'release') $assembly $source @('siteops-install.zip'))
""",
        "retained-empty": """
function Remove-EmptyDirectory([string]$Path) { throw [UnauthorizedAccessException]::new('Access is denied.') }
$download = Join-Path $env:TEST_HOME 'download'
Require-PrivateDataRoot $download
$assembly = Join-Path $download 'retain-release'
Require-PrivateDataRoot $assembly
'RETAINED=' + (Publish-Retained (Join-Path $env:TEST_HOME 'release') $assembly $env:TEST_HOME @('siteops-install.zip'))
""",
        "pinned-copy": """
function Stage([string]$message) { }
function Native([string]$name) { return $null }
function ControlledCurl {
    $output = $args[[array]::IndexOf($args, '--output') + 1]
    Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination $output
    Deny-Removal $output
    $global:LASTEXITCODE = 0
}
$download = $env:TEST_DENIED
Require-PrivateDataRoot $download
$null = Select-Uv (Join-Path $env:TEST_HOME 'siteops') $download 'ControlledCurl'
""",
        "maintenance": """
function Stage([string]$message) { }
Expose-MaintenanceUv $env:TEST_UV $env:TEST_DENIED
""",
    }["maintenance" if operation == "maintenance-move" else operation]
    executable, archive = _native_fixture() if operation.startswith(("pinned", "maintenance")) else (None, None)
    wrapper = tmp_path / "refused.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Ensure-UvStorage", "Require-PrivateExecutablePath",
                   "Assert-UvArchive", "Assert-PinnedUv", "Select-Uv", "Publish-Retained")
        + _REPORTED_FAIL + deny_removal + body + "'COMPLETED'\n",
        encoding="utf-8",
    )
    if operation.startswith("maintenance"):
        denied.mkdir()
        # The copy is refused, or the copy lands and neither its move nor its removal is allowed.
        for rule in (["*S-1-1-0:(WD,AD)"] if operation == "maintenance" else ["*S-1-1-0:(OI)(DE)", "*S-1-1-0:(DC)"]):
            subprocess.run(["icacls.exe", str(denied), "/deny", rule], capture_output=True, check=True, timeout=20)
    try:
        result = _run(
            wrapper, tmp_path, TEST_HOME=tmp_path, TEST_DENIED=denied, TEST_UV=executable or "",
            TEST_ARCHIVE=archive or "",
        )
    finally:
        for path in [denied, *denied.iterdir()] if denied.is_dir() else []:
            subprocess.run(["icacls.exe", str(path), "/remove:d", "*S-1-1-0"], capture_output=True, timeout=20)
    output = result.stdout + result.stderr
    assert "Access to the path" not in output and "Access is denied" not in output, output
    if operation.startswith("retained"):
        # The installation is complete by then, so only the retained files are lost.
        assert result.returncode == 0, output
        assert result.stdout.splitlines()[-2:] == ["RETAINED=False", "COMPLETED"]
    else:
        assert result.returncode == 1, output
        expected = {
            "pinned-copy": "FAIL: The pinned uv copy could not be retained.",
            "maintenance": "FAIL: The maintenance uv could not be added.",
            "maintenance-move": "FAIL: The maintenance uv could not be added.",
        }[operation]
        assert result.stdout.splitlines()[-1] == expected


def test_native_retained_files_wait_for_a_file_scanner_to_let_go(tmp_path):
    # A scanner holds the release download that the run just verified, so Windows refuses to move the directory
    # that holds it until the scanner lets go.
    source = tmp_path / "source"
    source.mkdir()
    (source / "siteops-install.zip").write_bytes(b"archive")
    moving = tmp_path / "moving"
    wrapper = tmp_path / "retained.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Publish-Retained")
        + """
$download = Join-Path $env:TEST_HOME 'download'
Require-PrivateDataRoot $download
$assembly = Join-Path $download 'retain-release'
Require-PrivateDataRoot $assembly
$clock = [Diagnostics.Stopwatch]::StartNew()
[IO.File]::WriteAllText($env:TEST_MOVING, 'moving')
$retained = Publish-Retained (Join-Path $env:TEST_HOME 'release') $assembly $env:TEST_SOURCE @('siteops-install.zip')
'RETAINED=' + $retained
'ELAPSED=' + $clock.ElapsedMilliseconds
""",
        encoding="utf-8",
    )
    release = hold_for_scan(source / "siteops-install.zip")
    try:
        process = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
            cwd=tmp_path, env=_environment(TEST_HOME=tmp_path, TEST_SOURCE=source, TEST_MOVING=moving),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(1200):
            if moving.exists() or process.poll() is not None:
                break
            time.sleep(0.05)
        time.sleep(0.4)
    finally:
        release()
    stdout, stderr = process.communicate(timeout=90)
    lines = stdout.splitlines()
    assert process.returncode == 0 and lines[-2] == "RETAINED=True", stdout + stderr
    # The move started while the scanner held the file, so it waited until the scanner let go.
    assert int(lines[-1].removeprefix("ELAPSED=")) >= 300
    assert (tmp_path / "release" / "siteops-install.zip").read_bytes() == b"archive"


@pytest.mark.parametrize(
    ("kind", "refusal"),
    [("directory", "IOException 0x80070005"), ("file", "IOException 0x80070020"), ("taken", "IOException 0x800700B7")],
)
def test_native_staged_move_waits_only_for_a_hold(tmp_path, kind, refusal):
    # A scanner holds a file inside the directory, or a reader that shares no deletion holds the file itself, past
    # every pause. A target that is already there refuses the move at once.
    entry = tmp_path / ("staged" if kind == "directory" else "staged.exe")
    held = entry / "uv.exe" if kind == "directory" else entry
    held.parent.mkdir(exist_ok=True)
    held.write_bytes(b"uv")
    target = tmp_path / "published"
    if kind == "taken":
        target.write_bytes(b"other")
    wrapper = tmp_path / "move.ps1"
    wrapper.write_text(
        _functions()
        + """
$clock = [Diagnostics.Stopwatch]::StartNew()
try {
    Move-StagedEntry $env:TEST_ENTRY $env:TEST_TARGET -Directory:($env:TEST_KIND -eq 'directory')
    'MOVED'
} catch [IO.IOException], [UnauthorizedAccessException] {
    $refusal = $_.Exception
    'REFUSED=' + $refusal.GetType().Name + ' ' + ('0x{0:X8}' -f $refusal.HResult)
}
'ELAPSED=' + $clock.ElapsedMilliseconds
""",
        encoding="utf-8",
    )
    release = hold_for_scan(held, share_delete=kind == "directory") if kind != "taken" else lambda: None
    try:
        result = _run(wrapper, tmp_path, TEST_ENTRY=entry, TEST_TARGET=target, TEST_KIND=kind)
    finally:
        release()
    lines = result.stdout.splitlines()
    assert result.returncode == 0 and lines[-2] == f"REFUSED={refusal}", result.stdout + result.stderr
    elapsed = int(lines[-1].removeprefix("ELAPSED="))
    # A hold is waited out through every pause, about three seconds in all, and the refusal kept.
    assert (3000 <= elapsed < 10000) if kind != "taken" else (elapsed < 1000)
    assert held.exists() and (target.read_bytes() == b"other" if kind == "taken" else not target.exists())


@pytest.mark.parametrize("state", ["shared-empty", "unlisted"])
def test_native_retained_uv_copy_is_admitted_before_it_is_read_or_removed(tmp_path, state):
    # An empty directory that other users can read, or one that cannot be listed, is refused with its category before
    # anything reads, removes or replaces it.
    copy = tmp_path / "siteops" / "tools" / "uv" / "0.13.14"
    copy.mkdir(parents=True)
    if state == "unlisted":
        (copy / "uv.exe").write_bytes(b"retained")
    rule = {"shared-empty": ["/grant", "*S-1-1-0:(R)"], "unlisted": ["/deny", "*S-1-1-0:(RD)"]}[state]
    wrapper = tmp_path / "retained-uv.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Ensure-UvStorage", "Require-PrivateExecutablePath",
                   "Assert-UvArchive", "Assert-PinnedUv", "Select-Uv")
        + _REPORTED_FAIL
        + """
function Stage([string]$message) { }
function Native([string]$name) { return $null }
function ControlledCurl { [IO.File]::WriteAllText($env:TEST_CURLED, 'called'); $global:LASTEXITCODE = 22 }
$download = Join-Path $env:TEST_HOME 'download'
Require-PrivateDataRoot $download
$null = Select-Uv (Join-Path $env:TEST_HOME 'siteops') $download 'ControlledCurl'
'SELECTED'
""",
        encoding="utf-8",
    )
    curled = tmp_path / "curled"
    subprocess.run(["icacls.exe", str(copy), *rule], capture_output=True, check=True, timeout=20)
    try:
        result = _run(wrapper, tmp_path, TEST_HOME=tmp_path, TEST_CURLED=curled)
    finally:
        subprocess.run(["icacls.exe", str(copy), "/remove", "*S-1-1-0"], capture_output=True, timeout=20)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert result.stdout.splitlines()[-1] == (
        "FAIL: Configure a private Site Ops data root. ROOT_DATA_ACL Use trusted, non-symlinked directories."
    ), output
    assert "Access to the path" not in output and not curled.exists() and copy.is_dir()


def test_native_bundle_store_is_admitted_before_its_leftovers_are_removed(tmp_path):
    # A bundle store that other users can read is refused with its category before the scan reads or removes anything.
    source = SCRIPT.read_text(encoding="utf-8")
    prefix = "# One installation runs at a time for each data root."
    setup = prefix + source.split(prefix, 1)[1].split("    if (-not $commitSupplied) {\n", 1)[0]
    cleanup = "finally {\n" + source.split("\nfinally {\n", 1)[1].split("\n}\n}\n", 1)[0] + "\n}\n"
    wrapper = tmp_path / "bundles.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + "\n$data = $env:TEST_DATA\nRequire-PrivateDataRoot $data\n"
        + setup
        + "    'RUN=' + $download\n}\n"
        + cleanup,
        encoding="utf-8",
    )
    data = tmp_path / "siteops"
    first = _run(wrapper, tmp_path, TEST_DATA=data, TEMP=tmp_path, TMP=tmp_path)
    assert first.returncode == 0, first.stdout + first.stderr
    bundles = data / "bundles"
    left = bundles / "bundle-staging-left"
    left.mkdir(parents=True)
    subprocess.run(["icacls.exe", str(bundles), "/grant", "*S-1-1-0:(R)"], capture_output=True, check=True, timeout=20)
    try:
        shared = _run(wrapper, tmp_path, TEST_DATA=data, TEMP=tmp_path, TMP=tmp_path)
    finally:
        subprocess.run(["icacls.exe", str(bundles), "/remove", "*S-1-1-0"], capture_output=True, timeout=20)
    output = "".join((shared.stdout + shared.stderr).split())
    assert shared.returncode != 0 and "RUN=" not in shared.stdout
    assert "ConfigureaprivateSiteOpsdataroot.ROOT_DATA_ACL" in output, shared.stdout + shared.stderr
    assert left.is_dir()


@pytest.mark.parametrize(("owner", "admitted"), [
    pytest.param(None, True, id="user"),
    pytest.param("S-1-5-32-544", True, id="administrators"),
    pytest.param("S-1-5-32-545", False, id="users"),
    pytest.param("S-1-5-18", False, id="system"),
])
def test_native_private_storage_admits_the_owner_an_elevated_terminal_assigns(tmp_path, owner, admitted):
    # A directory that an elevated terminal creates belongs to Administrators rather than to the user. The owner is
    # substituted in the ACL that the admission reads, since only an elevated process can assign it.
    wrapper = tmp_path / "owner.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + _REPORTED_FAIL
        + """
$target = Join-Path $env:TEST_HOME 'siteops'
Require-PrivateDataRoot $target
$script:readAcl = ${function:Read-NodeAcl}
function Read-NodeAcl([string]$Path, [switch]$Directory) {
    $acl = & $script:readAcl $Path -Directory:$Directory
    if ($env:TEST_OWNER -and $Path -ceq $target) {
        $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($env:TEST_OWNER))
    }
    return $acl
}
Require-PrivateDataRoot $target
'ADMITTED'
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_HOME=tmp_path, TEST_OWNER=owner or "")
    assert result.returncode == (0 if admitted else 1), result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == ("ADMITTED" if admitted else (
        "FAIL: Configure a private Site Ops data root. ROOT_DATA_OWNER Use trusted, non-symlinked directories."
    ))


@pytest.mark.parametrize("tamper", [False, True])
def test_native_uv_acquisition_uses_the_pinned_archive_without_other_downloads(tmp_path, tamper):
    _, archive = _native_fixture()
    profile = tmp_path / "profile"
    profile.mkdir()
    wrapper = tmp_path / "acquire.ps1"
    wrapper.write_text(
        _functions(
            "Require-PrivateDataRoot",
            "Ensure-UvStorage",
            "Require-PrivateExecutablePath",
            "Assert-UvArchive",
            "Assert-PinnedUv",
            "Select-Uv",
        )
        + """
function Stage([string]$message) { }
function Native([string]$name) { return $null }
function ControlledCurl {
    if ($args[0] -cne '-q') { throw 'A curl configuration file must not change the download.' }
    if ($args[-1] -cne 'https://github.com/astral-sh/uv/releases/download/0.13.14/uv-x86_64-pc-windows-msvc.zip') {
        throw 'Unexpected download target.'
    }
    $index = [array]::IndexOf($args, '--output')
    if ($index -lt 0) { throw 'Missing bounded download target.' }
    Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination $args[$index + 1]
    if ($env:TEST_TAMPER) { [IO.File]::AppendAllText($args[$index + 1], 'x') }
    $global:LASTEXITCODE = 0
}
$env:USERPROFILE = $env:TEST_PROFILE
$data = Join-Path $env:TEST_HOME 'siteops'
Require-PrivateDataRoot $data
$download = Join-Path $env:TEST_HOME 'download'
Require-PrivateDataRoot $download
$uv = Select-Uv $data $download 'ControlledCurl'
$commandDirectory = Join-Path $env:USERPROFILE '.local\\bin'
Ensure-UvStorage $commandDirectory
if (-not $script:UvOnPath) { Expose-MaintenanceUv $uv $commandDirectory }
Assert-PinnedUv $uv (Split-Path -Parent $uv)
'PINNED_ACQUISITION_ACCEPTED'
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        TEST_HOME=tmp_path,
        TEST_PROFILE=profile,
        TEST_ARCHIVE=archive,
        TEST_TAMPER="1" if tamper else "",
    )
    assert (result.returncode == 0) is (not tamper), result.stdout + result.stderr
    if tamper:
        assert "native uv archive differs" in result.stderr
        assert not (profile / ".local" / "bin" / "uv.exe").exists()
    else:
        assert "PINNED_ACQUISITION_ACCEPTED" in result.stdout
        assert (profile / ".local" / "bin" / "uv.exe").is_file()


def test_native_incomplete_managed_python_refuses_before_install(tmp_path):
    directory = tmp_path / "python"
    concrete = directory / MANAGED_KEY
    concrete.mkdir(parents=True)
    marker = concrete / "operator-file"
    marker.write_text("unchanged", encoding="ascii")
    wrapper = tmp_path / "incomplete.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython"
        )
        + """
function Invoke-Uv([string]$tool, [string[]]$arguments) {
    if ($arguments -contains 'install') { throw 'UNEXPECTED_PYTHON_DOWNLOAD' }
    return '[]'
}
function Stage([string]$message) { }
Select-ManagedPython 'unused' $env:TEST_PYTHON_DIR $null $null
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        TEST_PYTHON_DIR=directory,
    )
    assert result.returncode != 0
    assert "uv-managed Python installation is incomplete" in result.stderr
    assert "UNEXPECTED_PYTHON_DOWNLOAD" not in result.stderr
    assert marker.read_text(encoding="ascii") == "unchanged"


@pytest.mark.parametrize("existing", ["", "home", "letter-case", "soft-hyphen"])
def test_existing_siteops_runtime_wins_over_the_default_managed_patch(tmp_path, existing):
    tools = tmp_path / "tools"
    tools.mkdir()
    python_directory = tmp_path / "managed"
    previous = python_directory / f"cpython-{PREVIOUS_PYTHON}-windows-x86_64-none"
    for version in (MANAGED_PYTHON, PREVIOUS_PYTHON, NEWER_PYTHON):
        concrete = python_directory / f"cpython-{version}-windows-x86_64-none"
        concrete.mkdir(parents=True)
        shutil.copy2(shutil.which("where.exe"), concrete / "python.exe")
    home = ""
    if existing:
        # A home spelled with U+00AD names another folder, so it binds no available runtime.
        home = {
            "home": str(previous),
            "letter-case": str(previous).upper(),
            "soft-hyphen": str(previous).replace("none", "n\u00adone"),
        }[existing]
        current = tools / "siteops"
        current.mkdir()
        (current / "pyvenv.cfg").write_text(
            f"version_info = {PREVIOUS_PYTHON}\nhome = {home}\n",
            encoding="utf-8",
        )
    wrapper = tmp_path / "binding.ps1"
    wrapper.write_text(
        _runtime_functions("Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython")
        + "\n"
        + _REPORTED_FAIL
        + "function Invoke-Uv { throw 'Unexpected uv inventory execution.' }\n"
        + "function Stage([string]$message) { }\n"
        # Admission runs the interpreter, so this test records the runtime it would admit.
        + "function Require-ManagedRuntime([string]$Directory, [string]$Version, [string]$Python) {\n"
        + "    Write-Host \"ADMIT $Version $Python\"\n}\n"
        + """
$bound = Select-BoundRuntime $env:TEST_PYTHON_DIR $env:TEST_TOOLS
if ($bound) {
    Write-Host "BOUND $($bound.Version) $($bound.Minor) $($bound.Home)"
} else {
    $null = Select-ManagedPython 'unused' $env:TEST_PYTHON_DIR $null $null
}
'EXISTING_RUNTIME_REUSED'
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_PYTHON_DIR=python_directory, TEST_TOOLS=tools)
    if existing == "soft-hyphen":
        assert result.returncode == 1, result.stdout + result.stderr
        assert (
            "FAIL: The Site Ops tool in "
            in result.stdout
        ) and " uses a runtime that is not an available uv-managed Python. Review it, then run " in result.stdout
        assert "ADMIT" not in result.stdout
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXISTING_RUNTIME_REUSED" in result.stdout
    version = PREVIOUS_PYTHON if existing else MANAGED_PYTHON
    expected = python_directory / f"cpython-{version}-windows-x86_64-none" / "python.exe"
    assert result.stdout.count("ADMIT ") == 1
    assert f"ADMIT {version} {expected}" in result.stdout
    if existing:
        # The helper compares the home that pyvenv.cfg records, so it is returned as written.
        assert f"BOUND {PREVIOUS_PYTHON} {PREVIOUS_PYTHON.rpartition('.')[0]} {home}" in result.stdout


@pytest.mark.parametrize("older", [(), ("3.10.20", PREVIOUS_PYTHON)], ids=["none", "older-runtimes"])
def test_absent_managed_python_is_provisioned_without_aliases_or_registry(tmp_path, older):
    # A new installation never reuses another runtime that uv already manages.
    for version in older:
        concrete = tmp_path / "python" / f"cpython-{version}-windows-x86_64-none"
        concrete.mkdir(parents=True)
        shutil.copy2(shutil.which("where.exe"), concrete / "python.exe")
        (concrete / "operator-file").write_text("unchanged", encoding="ascii")
    wrapper = tmp_path / "provision.ps1"
    wrapper.write_text(
        _runtime_functions("Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython")
        + """
function Stage([string]$message) { Write-Host $message }
function Invoke-Uv([string]$tool, [string[]]$arguments, [string]$Runtime) {
    if ($arguments -contains 'install') {
        if ($arguments -cnotcontains $env:TEST_PINNED -or $Runtime -cne $env:TEST_PINNED -or
            $arguments -cnotcontains '--no-bin' -or
            $arguments -cnotcontains '--no-registry') { throw 'Unsafe runtime provisioning.' }
        $concrete = Join-Path $env:TEST_PYTHON_DIR ('cpython-' + $env:TEST_PINNED + '-windows-x86_64-none')
        New-Item -ItemType Directory -Path $concrete -ErrorAction Stop | Out-Null
        Copy-Item -LiteralPath $env:TEST_DUMMY_PYTHON -Destination (Join-Path $concrete 'python.exe')
        [IO.File]::WriteAllText($env:TEST_MARKER, 'provisioned')
        return ''
    }
    throw 'Unexpected uv inventory execution.'
}
# Admission runs the interpreter, so this test records the runtime it would admit.
function Require-ManagedRuntime([string]$Directory, [string]$Version, [string]$Python) {
    Write-Host "ADMIT $Version $Python"
}
$python = Select-ManagedPython 'unused' $env:TEST_PYTHON_DIR $null $null
if ($python -cne (Join-Path $env:TEST_PYTHON_DIR ('cpython-' + $env:TEST_PINNED + '-windows-x86_64-none\\python.exe'))) {
    throw 'The concrete runtime was not selected.'
}
'PROVISION_ACCEPTED'
""",
        encoding="utf-8",
    )
    marker = tmp_path / "provisioned"
    result = _run(
        wrapper,
        tmp_path,
        TEST_PYTHON_DIR=tmp_path / "python",
        TEST_DUMMY_PYTHON=shutil.which("where.exe"),
        TEST_MARKER=marker,
        TEST_PINNED=MANAGED_PYTHON,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PROVISION_ACCEPTED" in result.stdout
    assert f"Provisioning uv-managed CPython {MANAGED_PYTHON} without command aliases" in result.stdout
    assert f"ADMIT {MANAGED_PYTHON} " in result.stdout and "Moving" not in result.stdout
    assert marker.read_text(encoding="ascii") == "provisioned"
    for version in older:
        concrete = tmp_path / "python" / f"cpython-{version}-windows-x86_64-none"
        assert (concrete / "operator-file").read_text(encoding="ascii") == "unchanged"


# {command} stands for the admitted uv's command, which each test fills in and then runs.
_RUNTIME_REMEDY = (
    "Allow uv's runtime source, set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, or prepare the runtime "
    "yourself, then retry. To prepare it, run: {command}"
)


def _replay_runtime_command(program, message, uv, tmp_path):
    """Run the printed remedy in a fresh shell with a recording uv, and return the arguments and runtime directory."""
    command = message.split("To prepare it, run: ", 1)[1]
    record = tmp_path / "replayed.txt"
    uv.write_text(f'@echo off\r\necho ARGS=%*>"{record}"\r\necho DIR=%UV_PYTHON_INSTALL_DIR%>>"{record}"\r\n',
                  encoding="ascii")
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith(("UV_", "PYTHON"))}
    replayed = subprocess.run([program, "-NoProfile", "-Command", command], env=environment, capture_output=True,
                              text=True, timeout=60)
    assert replayed.returncode == 0, replayed.stdout + replayed.stderr
    return [line.strip() for line in record.read_text(encoding="ascii").splitlines()]


_RUNTIME_GENERIC = f"CPython {MANAGED_PYTHON} could not be provisioned through uv. {_RUNTIME_REMEDY}"
_UV_INSTALL_FAILED = f"error: Failed to install {MANAGED_KEY}\n"


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize(
    ("report", "code", "expected"),
    [
        pytest.param(
            f"Downloading {MANAGED_KEY} (download) (21.3MiB)\n Downloaded {MANAGED_KEY} (download)\n"
            f"{_UV_INSTALL_FAILED}  cause: Hash mismatch for `{MANAGED_KEY}`\n\n"
            f"         Expected:\n         {'b' * 64}\n\n         Computed:\n         {'c' * 64}\n",
            1,
            f"The downloaded CPython {MANAGED_PYTHON} archive did not match its expected digest and was "
            "not used. Check the runtime source, mirror or proxy that served it, including "
            "UV_PYTHON_INSTALL_MIRROR if it is set.",
            id="digest",
        ),
        pytest.param(
            f"{_UV_INSTALL_FAILED}  cause: Request failed after 3 retries in 10.8s\n"
            "  cause: Failed to download https://private.example.invalid/python/cpython.tar.gz\n"
            "  cause: error sending request for url (https://private.example.invalid/python/cpython.tar.gz)\n"
            "  cause: client error (Connect)\n  cause: tcp connect error\n"
            "  cause: No connection could be made because the target machine actively refused it. "
            "(os error 10061)\n",
            1,
            f"CPython {MANAGED_PYTHON} could not be downloaded. Its runtime source, mirror or proxy "
            f"could not be reached or refused the request. {_RUNTIME_REMEDY}",
            id="unreachable",
        ),
        pytest.param(
            f"Downloading {MANAGED_KEY} (download) (21.3MiB)\n{_UV_INSTALL_FAILED}"
            "  cause: Failed to extract archive: private.example.invalid.tar.gz\n"
            "  cause: There is not enough space on the disk. (os error 112)\n",
            2,
            _RUNTIME_GENERIC,
            id="extraction",
        ),
        pytest.param("", 1, _RUNTIME_GENERIC, id="silent"),
        # Only a bounded part of uv's report is read.
        pytest.param(
            "x" * 70000 + "\n  cause: Failed to download https://private.example.invalid/python/cpython.tar.gz\n",
            1,
            _RUNTIME_GENERIC,
            id="beyond-bound",
        ),
    ],
)
def test_native_runtime_provisioning_failure_names_its_cause(tmp_path, shell, report, code, expected):
    program = _shell(shell)
    directory = tmp_path / "python"
    # An older managed runtime must not replace the refused download.
    previous = directory / PREVIOUS_KEY
    previous.mkdir(parents=True)
    shutil.copy2(shutil.which("where.exe"), previous / "python.exe")
    (tmp_path / "report.txt").write_text(report, encoding="utf-8")
    # A uv double that reports like uv on stderr and fails the runtime download.
    uv = tmp_path / "uv.cmd"
    uv.write_text(f'@echo off\r\ntype "%TEST_REPORT%" 1>&2\r\nexit /b {code}\r\n', encoding="ascii")
    wrapper = tmp_path / "provision.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Invoke-Uv", "Select-ManagedPython",
        )
        + "\n"
        + _REPORTED_FAIL
        + "function Stage([string]$message) { }\n"
        + "$pythonDirectory = $env:TEST_PYTHON_DIR\n"
        + "Select-ManagedPython $env:TEST_UV $pythonDirectory $null $null\n'PROVISIONED'\n",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        program=program,
        TEST_UV=uv,
        TEST_REPORT=tmp_path / "report.txt",
        TEST_PYTHON_DIR=directory,
        TEST_TOOLS=tmp_path / "tools",
        UV_PYTHON_INSTALL_MIRROR="https://private.example.invalid/python",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    # The remedy runs the uv that this run admitted, not whichever uv PATH finds, as this run did, and names the
    # runtime directory that the run resolved, which a terminal without the run's settings would not choose.
    arguments = f"python install {MANAGED_PYTHON} --no-bin --no-registry --no-config --system-certs"
    expected = expected.replace("{command}", _uv_command(uv, arguments, UV_PYTHON_INSTALL_DIR=directory))
    shown = " ".join(result.stdout.split())
    assert f"FAIL: {expected}" in shown
    if "To prepare it, run: " in expected:
        assert _replay_runtime_command(program, expected, uv, tmp_path) == [f"ARGS={arguments}", f"DIR={directory}"]
    # uv's report selects the message and is never shown.
    for detail in ("private.example.invalid", "b" * 64, "cause:", "os error"):
        assert detail not in output
    assert "PROVISIONED" not in result.stdout
    assert not (directory / MANAGED_KEY).exists()


def test_native_unsafe_explicit_tool_storage_refuses_before_uv(tmp_path):
    source = SCRIPT.read_text(encoding="utf-8")
    selection = source.split("    foreach ($name in @('UV_TOOL_DIR'", 1)[1].split(
        "    $uv = Select-Uv",
        1,
    )[0]
    shared = tmp_path / "shared"
    shared.mkdir()
    grant = subprocess.run(
        ["icacls.exe", str(shared), "/grant", "*S-1-5-32-545:(OI)(CI)M"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if grant.returncode:
        pytest.skip("The local test user cannot change the synthetic fixture ACL.")
    try:
        wrapper = tmp_path / "unsafe.ps1"
        wrapper.write_text(
            _functions("Require-PrivateDataRoot", "Ensure-UvStorage")
            + """
function Select-Uv { [IO.File]::WriteAllText($env:TEST_MARKER, 'executed') }
$env:UV_TOOL_DIR = $env:TEST_UNSAFE
"""
            + "    foreach ($name in @('UV_TOOL_DIR'"
            + selection
            + "\n    $uv = Select-Uv\n",
            encoding="utf-8",
        )
        marker = tmp_path / "executed"
        result = _run(
            wrapper,
            tmp_path,
            TEST_UNSAFE=shared / "tools",
            TEST_MARKER=marker,
        )
        assert result.returncode != 0
        # The refusal names uv storage and the directory, not the Site Ops data root.
        expected = (
            f"The uv storage directory {shared / 'tools'} must be private. ROOT_ANCESTOR_ACL Use trusted, "
            "non-symlinked directories."
        )
        # Windows PowerShell wraps a long error at the console width, inside a word too.
        assert "".join(expected.split()) in "".join(result.stderr.split()), result.stderr
        assert not marker.exists()
    finally:
        subprocess.run(
            ["icacls.exe", str(shared), "/remove:g", "*S-1-5-32-545"],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )


def _production_install_wrapper(
    wrapper: Path, *, pinned: str = MANAGED_PYTHON, reported: bool = False, retained: bool = False,
) -> Path:
    """Write the production install block with fixture inputs, an optional earlier pin and failures on stdout.

    With retained set, the run downloaded the release into staging, so the block keeps it in the release cache.
    """
    source = SCRIPT.read_text(encoding="utf-8")
    install = source.split("    $installerHelper = Get-InstallerHelper $archive $download $engineVersion\n", 1)[
        1
    ].split(
        '    Stage "Command directory:',
        1,
    )[0]
    functions = _runtime_functions(
        "Get-InstallerHelper",
        "Check-Payload",
        "Require-PrivateDataRoot",
        "Ensure-UvStorage",
        "Invoke-Uv",
        "Require-PrivateExecutablePath",
        "Assert-UvArchive",
        "Assert-PinnedUv",
        "Select-Uv",
        "Select-ManagedPython",
        "Publish-Retained",
    )
    current = f"    $pinned = '{MANAGED_PYTHON}'\n"
    assert functions.count(current) == 1
    wrapper.write_text(
        functions.replace(current, f"    $pinned = '{pinned}'\n")
        + (_REPORTED_FAIL if reported else "")
        + """
function Native([string]$name) {
    if ($name -ceq 'uv.exe') { return $env:TEST_UV }
    if ($name -ceq 'siteops.exe') { return (Join-Path $env:UV_TOOL_BIN_DIR 'siteops.exe') }
    throw 'Unexpected native command.'
}
function Stage([string]$message) { Write-Host $message }
Require-PrivateDataRoot $env:TEST_DOWNLOAD
Require-PrivateDataRoot $env:TEST_DATA
$archive = $env:TEST_ARCHIVE
$download = $env:TEST_DOWNLOAD
$data = $env:TEST_DATA
$curl = $null
$engineRelease = 'siteops/v1.0.0b7'
$Repository = 'example/publisher'
$SourceCommit = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
$SourceRef = 'refs/heads/main'
$engineCommit = $SourceCommit
$engineRef = $SourceRef
$engineVersion = ''
$Replace = $env:TEST_REPLACE -eq '1'
$bundleId = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
"""
        + (_RETAINED_DOWNLOAD if retained else "")
        + "    $installerHelper = Get-InstallerHelper $archive $download $engineVersion\n"
        + install
        + "\n'PRODUCTION_INSTALL_ACCEPTED'\n",
        encoding="utf-8",
    )
    return wrapper


# A run that downloaded the release into staging, as the bootstrap does before it retains the download.
_RETAINED_DOWNLOAD = """
$assets = $download
Copy-Item -LiteralPath $archive -Destination (Join-Path $download 'siteops-install.zip')
[IO.File]::WriteAllText((Join-Path $download 'siteops-install.zip.attestation.jsonl'), 'proof')
$cache = Join-Path $data 'install-downloads\\selection'
Require-PrivateDataRoot (Split-Path -Parent $cache)
"""


def _runtime_binding(tool: Path) -> tuple[str, Path]:
    settings = dict(
        line.split(" = ", 1) for line in (tool / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
        if " = " in line
    )
    return settings["version_info"], Path(settings["home"])


@pytest.mark.parametrize("refused", [False, True], ids=["admitted", "refused"])
def test_native_retention_staging_is_admitted_before_the_installation_changes(bundle_factory, tmp_path, refused):
    # Storage that refuses the staging for retained files stops the run before the tool changes, never after a
    # completed installation.
    executable, _ = _native_fixture()
    managed = _managed_fixture()
    root, manifest = bundle_factory()
    archive, _ = publish_assets(root, manifest, tmp_path / "assets")
    download, data, storage = tmp_path / "staging", tmp_path / "siteops", tmp_path / "uv"
    wrapper = _production_install_wrapper(tmp_path / "retained.ps1", reported=True, retained=True)
    # The run's own uv cache is already there, so only new staging directories meet the refusal.
    source = wrapper.read_text(encoding="utf-8")
    anchor = "    $installerHelper = Get-InstallerHelper $archive $download $engineVersion\n"
    wrapper.write_text(source.replace(anchor, """
Ensure-UvStorage (Join-Path $download 'uv-cache')
if ($env:TEST_REFUSED) { & icacls.exe $download /deny '*S-1-1-0:(AD)' | Out-Null }
""" + anchor, 1), encoding="utf-8")
    try:
        result = _run(
            wrapper, tmp_path, TEST_UV=executable, TEST_ARCHIVE=archive, TEST_DOWNLOAD=download, TEST_DATA=data,
            UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin", UV_PYTHON_INSTALL_DIR=managed,
            TEST_REPLACE="", TEST_REFUSED="1" if refused else "",
        )
    finally:
        subprocess.run(["icacls.exe", str(download), "/remove:d", "*S-1-1-0"], capture_output=True, timeout=20)
    cache = data / "install-downloads" / "selection"
    if refused:
        assert result.returncode != 0
        assert result.stdout.splitlines()[-1] == (
            "FAIL: Configure a private Site Ops data root. ROOT_DATA_CREATE Use trusted, non-symlinked directories."
        ), result.stdout + result.stderr
        assert not (storage / "tools" / "siteops").exists() and not cache.exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PRODUCTION_INSTALL_ACCEPTED" in result.stdout
        assert sorted(item.name for item in cache.iterdir()) == [
            "siteops-install.zip", "siteops-install.zip.attestation.jsonl",
        ]


def test_native_production_install_block_executes_the_actual_verified_helper(
    bundle_factory,
    tmp_path,
):
    executable, _ = _native_fixture()
    managed = _managed_fixture()
    root, manifest = bundle_factory()
    archive, _ = publish_assets(root, manifest, tmp_path / "assets")
    download = tmp_path / "staging"
    data = tmp_path / "siteops"
    wrapper = _production_install_wrapper(tmp_path / "production-install.ps1")
    env = dict(
        TEST_UV=executable,
        TEST_ARCHIVE=archive,
        TEST_DOWNLOAD=download,
        TEST_DATA=data,
        UV_TOOL_DIR=tmp_path / "uv" / "tools",
        UV_TOOL_BIN_DIR=tmp_path / "uv" / "bin",
        UV_PYTHON_INSTALL_DIR=managed,
    )
    result = _run(wrapper, tmp_path, **env, TEST_REPLACE="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" in result.stdout
    assert (tmp_path / "uv" / "bin" / "siteops.exe").is_file()
    assert (data / "bundles").is_dir()
    configuration = tmp_path / "uv" / "tools" / "siteops" / "pyvenv.cfg"
    initial = configuration.stat().st_mtime_ns
    repeated = _run(
        wrapper,
        tmp_path,
        **{**env, "TEST_DOWNLOAD": tmp_path / "repeat"},
        TEST_REPLACE="",
    )
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert configuration.stat().st_mtime_ns == initial
    package = tmp_path / "uv" / "tools" / "siteops" / "Lib" / "site-packages" / "siteops" / "__init__.py"
    interpreter = tmp_path / "uv" / "tools" / "siteops" / "Scripts" / "python.exe"
    _plant_tampered_bytecode(interpreter, package, manifest.version)
    tampered = _run(wrapper, tmp_path, **{**env, "TEST_DOWNLOAD": tmp_path / "tampered"}, TEST_REPLACE="")
    assert tampered.returncode == 0, tampered.stdout + tampered.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" in tampered.stdout
    damaged = package.read_bytes() + b"\n# damaged installed payload\n"
    package.write_bytes(damaged)
    without_repair = _run(
        wrapper,
        tmp_path,
        **{**env, "TEST_DOWNLOAD": tmp_path / "without-repair"},
        TEST_REPLACE="",
    )
    assert without_repair.returncode != 0
    assert "bundle or installed payload failed validation" in without_repair.stderr
    replacement = _run(
        wrapper,
        tmp_path,
        **{**env, "TEST_DOWNLOAD": tmp_path / "replacement"},
        TEST_REPLACE="1",
    )
    assert replacement.returncode == 0, replacement.stdout + replacement.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" in replacement.stdout
    assert package.read_bytes() != damaged


def _plant_tampered_bytecode(interpreter: Path, package: Path, version: str) -> None:
    """Compile a source that reports another version into the bytecode that Python would read for package."""
    original = package.stat()
    tampered = package.parent.parent / "tampered-source.py"
    tampered.write_bytes(package.read_bytes().replace(version.encode(), b"9" * len(version)))
    os.utime(tampered, ns=(original.st_atime_ns, original.st_mtime_ns))
    script = (
        "import importlib.util, py_compile, sys\n"
        "py_compile.compile(sys.argv[1], cfile=importlib.util.cache_from_source(sys.argv[2]), doraise=True)\n"
    )
    clean = {key: value for key, value in os.environ.items() if not key.upper().startswith("PYTHON")}
    subprocess.run([str(interpreter), "-I", "-c", script, str(tampered), str(package)],
                   env=clean, check=True, capture_output=True, timeout=60)
    tampered.unlink()
    # Without a bytecode prefix, the tool's own Python runs the tampered bytecode.
    observed = subprocess.run(
        [str(interpreter), "-I", "-c", "import siteops; print(siteops.__version__)"],
        env=clean, check=True, capture_output=True, text=True, timeout=60,
    )
    assert observed.stdout.strip() == "9" * len(version)


# The selection that the production install wrapper verifies.
_SEED_REPOSITORY = "example/publisher"
_SEED_COMMIT = "a" * 40
_SEED_REF = "refs/heads/main"


def _seed_previous_installation(
    archive: Path, storage: Path, managed: Path, data: Path, version: str = PREVIOUS_PYTHON,
) -> Path:
    """Install as a v1.0.0b7 bootstrap did: the helper on CPython 3.11.16, or another runtime, with uv 0.12.20."""
    key = f"cpython-{version}-windows-x86_64-none"
    previous_uv = native_uv(previous=True)
    bundle = data / "bundles" / hashlib.sha256(archive.read_bytes()).hexdigest()
    bundle.parent.mkdir(parents=True, exist_ok=True)
    staging = storage / "seed"
    for directory in (storage / "tools", storage / "bin", staging):
        directory.mkdir(parents=True, exist_ok=True)
    helper = staging / "siteops-install.py"
    with zipfile.ZipFile(archive) as package:
        helper.write_bytes(package.read("siteops-install.py"))
    environment = {
        key: value for key, value in os.environ.items() if not key.upper().startswith(("UV_", "PYTHON"))
    }
    environment.update(UV_CACHE_DIR=str(staging / "cache"))
    result = subprocess.run(
        [str(managed / key / "python.exe"), "-I", "-S", "-B", str(helper), "install", str(archive),
         str(bundle), _SEED_REPOSITORY, _SEED_COMMIT, _SEED_REF, str(previous_uv), str(storage / "tools"), str(storage / "bin")],
        env=environment, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    tool = storage / "tools" / "siteops"
    assert _runtime_binding(tool) == (version, managed / key)
    assert "uv = 0.12.20" in (tool / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    return tool


def _creator(tool: Path) -> tuple[list[str], list[str]]:
    lines = (tool / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    hooks = sorted(path.name for path in (tool / "Lib" / "site-packages").glob("_virtualenv.*"))
    return [line for line in lines if line.startswith("uv = ")], hooks


def _moved(previous: str = PREVIOUS_PYTHON) -> str:
    return f"Moving the existing Site Ops installation from CPython {previous} to {MOVED_PYTHON}."


def test_native_rerun_moves_a_previous_installation_to_the_newest_patch_release(bundle_factory, tmp_path):
    executable, _ = _native_fixture()
    managed = _managed_fixture(PREVIOUS_KEY, MOVED_KEY)
    root, manifest = bundle_factory(1)
    archive, _ = publish_assets(root, manifest, tmp_path / "first")
    current = _production_install_wrapper(tmp_path / "current.ps1", reported=True)
    storage = tmp_path / "existing"
    data = tmp_path / "siteops"
    tool = _seed_previous_installation(archive, storage, managed, data)

    def install(label):
        result = _run(
            current, tmp_path, TEST_UV=executable, TEST_DATA=data, UV_PYTHON_INSTALL_DIR=managed,
            TEST_ARCHIVE=archive, TEST_DOWNLOAD=tmp_path / f"download-{label}",
            UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin", TEST_REPLACE="",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PRODUCTION_INSTALL_ACCEPTED" in result.stdout
        # The target runtime is already present, so it is admitted and reused without a download.
        assert "Provisioning uv-managed CPython" not in result.stdout
        return result

    moved = install("move")
    assert _moved() in moved.stdout
    assert _runtime_binding(tool) == (MOVED_PYTHON, managed / MOVED_KEY)
    assert _creator(tool) == (["uv = 0.13.14"], [])
    observed = subprocess.run(
        [str(storage / "bin" / "siteops.exe"), "--version"], capture_output=True, text=True, timeout=30, check=True,
    )
    assert observed.stdout.strip() == f"siteops {manifest.version}"
    configuration = tool / "pyvenv.cfg"
    before = (configuration.read_bytes(), configuration.stat().st_mtime_ns)
    repeated = install("repeat")
    assert "Moving" not in repeated.stdout
    assert (configuration.read_bytes(), configuration.stat().st_mtime_ns) == before


def test_native_move_waits_for_the_selection_and_replace(bundle_factory, tmp_path):
    executable, _ = _native_fixture()
    managed = _managed_fixture(PREVIOUS_KEY, MOVED_KEY)
    first_root, first_manifest = bundle_factory(1)
    second_root, second_manifest = bundle_factory(2)
    first, _ = publish_assets(first_root, first_manifest, tmp_path / "first")
    second, _ = publish_assets(second_root, second_manifest, tmp_path / "second")
    current = _production_install_wrapper(tmp_path / "current.ps1", reported=True)
    storage = tmp_path / "existing"
    data = tmp_path / "siteops"
    tool = _seed_previous_installation(first, storage, managed, data)
    configuration = (tool / "pyvenv.cfg").read_bytes()

    def install(label, replace):
        return _run(
            current, tmp_path, TEST_UV=executable, TEST_DATA=data, UV_PYTHON_INSTALL_DIR=managed,
            TEST_ARCHIVE=second, TEST_DOWNLOAD=tmp_path / f"download-{label}",
            UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin", TEST_REPLACE=replace,
        )

    refused = install("other", "")
    assert refused.returncode != 0
    assert "FAIL: Another Site Ops selection is installed. Use -Replace after review." in refused.stdout
    assert "Moving" not in refused.stdout and "Provisioning" not in refused.stdout
    assert (tool / "pyvenv.cfg").read_bytes() == configuration
    replaced = install("replace", "1")
    assert replaced.returncode == 0, replaced.stdout + replaced.stderr
    assert _moved() in replaced.stdout
    assert _runtime_binding(tool) == (MOVED_PYTHON, managed / MOVED_KEY)
    observed = subprocess.run(
        [str(storage / "bin" / "siteops.exe"), "--version"], capture_output=True, text=True, timeout=30, check=True,
    )
    assert observed.stdout.strip() == f"siteops {second_manifest.version}"


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_preview_shows_whatever_the_callers_preferences(tmp_path, shell):
    # The consent preview and outcomes are information records, so caller settings that hide them, skip changes
    # or suppress errors stay outside the installation, and the caller's session keeps them.
    if shutil.which("gh") is None:
        if os.environ.get("CI"):
            pytest.fail("GitHub CLI is required for the preview.")
        pytest.skip("GitHub CLI is unavailable.")
    probe = (
        "$InformationPreference = 'Ignore'; $WhatIfPreference = $true; "
        "$ConfirmPreference = 'Low'; $PSDefaultParameterValues = @{ '*:InformationAction' = 'Ignore'; "
        "'*:ErrorAction' = 'SilentlyContinue'; '*:WhatIf' = $true }; "
        f"& $env:TEST_SCRIPT -Release siteops/v1.0.0b1 -SourceCommit {_COMMIT} -DryRun; "
        "Write-Output ('CALLER=' + $InformationPreference + ',' + $WhatIfPreference + "
        "',' + $ConfirmPreference + ',' + $PSDefaultParameterValues.Count)"
    )
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", probe],
        env={**os.environ, "TEST_SCRIPT": str(SCRIPT), "LOCALAPPDATA": str(tmp_path / "state")},
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Site Ops installation: Preview only." in result.stdout, result.stdout + result.stderr
    assert "No tools or content were downloaded" in result.stdout
    assert result.stdout.splitlines()[-1] == "CALLER=Ignore,True,Low,3"
    assert not (tmp_path / "state" / "siteops").exists()


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_installation_makes_its_changes_whatever_the_callers_whatif(tmp_path, shell):
    # A caller's $WhatIfPreference would make New-Item and Remove-Item only describe creating the data root
    # and removing the run's staging.
    source = SCRIPT.read_text(encoding="utf-8")
    start = "# The caller's preference variables"
    preferences = start + source.split(start, 1)[1].split("# The caller's session changes only", 1)[0]
    prefix = "# One installation runs at a time for each data root."
    setup = prefix + source.split(prefix, 1)[1].split("    if (-not $commitSupplied) {\n", 1)[0]
    cleanup = "finally {\n" + source.split("\nfinally {\n", 1)[1].split("\n}\n}\n", 1)[0] + "\n}\n"
    wrapper = tmp_path / "changes.ps1"
    wrapper.write_text(
        preferences
        + _functions("Require-PrivateDataRoot")
        + "\n$data = $env:TEST_DATA\nRequire-PrivateDataRoot $data\n"
        + setup
        + "\n    'RUN=' + $download\n}\n"
        + cleanup,
        encoding="utf-8",
    )
    data = tmp_path / "siteops"
    environment = {
        key: item for key, item in os.environ.items() if not key.upper().startswith(("UV_", "PYTHON"))
    }
    environment.update(TEST_DATA=str(data), TEST_WRAPPER=str(wrapper), TEMP=str(tmp_path), TMP=str(tmp_path))
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         "$WhatIfPreference = $true; & $env:TEST_WRAPPER; Write-Output ('CALLER=' + $WhatIfPreference)"],
        env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "What if" not in result.stdout + result.stderr
    assert "RUN=" in result.stdout and result.stdout.splitlines()[-1] == "CALLER=True"
    assert list((data / "install-staging").iterdir()) == []


# The helper that v1.0.0b7 published, which takes only three installation values and checks only tools that uv
# 0.12.20 built, and the CPython releases that its bundles carried wheels for.
EARLIER_HELPER = ROOT / "tests" / "fixtures" / "compatibility" / "v1.0.0b7" / "siteops-install.py"
EARLIER_PYTHONS = ("3.10", "3.11", "3.12", "3.13", "3.14")


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
def test_native_earlier_engine_is_refused_before_the_installation_changes(bundle_factory, tmp_path, existing):
    executable, _ = _native_fixture()
    managed = _managed_fixture()
    root, manifest = bundle_factory(
        5, pythons=EARLIER_PYTHONS, requires_python=">=3.10",
        helper=EARLIER_HELPER.read_bytes().replace(b"\r\n", b"\n"),
    )
    archive, _ = publish_assets(root, manifest, tmp_path / "earlier")
    wrapper = _production_install_wrapper(tmp_path / "install.ps1", reported=True)
    data, storage = tmp_path / "siteops", tmp_path / "uv"
    settings = dict(
        TEST_UV=executable, TEST_DATA=data, UV_PYTHON_INSTALL_DIR=managed,
        UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin", TEST_REPLACE="1",
    )
    before = {}
    if existing:
        root, manifest = bundle_factory(1)
        current, _ = publish_assets(root, manifest, tmp_path / "current")
        installed = _run(wrapper, tmp_path, **settings, TEST_ARCHIVE=current, TEST_DOWNLOAD=tmp_path / "download-current")
        assert installed.returncode == 0, installed.stdout + installed.stderr
        before = {path: path.read_bytes() for path in sorted(storage.rglob("*")) if path.is_file()}
        bundles = sorted((data / "bundles").iterdir())
    refused = _run(wrapper, tmp_path, **settings, TEST_ARCHIVE=archive, TEST_DOWNLOAD=tmp_path / "download-earlier")
    assert refused.returncode != 0
    assert refused.stdout.splitlines()[-1] == (
        "FAIL: Site Ops release siteops/v1.0.0b7 was published before v1.0.0b8, and this bootstrap cannot install it. "
        "Use the bootstrap script from that release, or select a release with Site Ops v1.0.0b8 or newer. "
        "If Site Ops v1.0.0b8 or newer is installed, that script cannot replace it, so first run the removal "
        "command that its installation printed."
    ), refused.stdout + refused.stderr
    # The refusal comes once the verified helper is read, before the bundle store, uv or the tool changes.
    if existing:
        assert {path: path.read_bytes() for path in sorted(storage.rglob("*")) if path.is_file()} == before
        assert sorted((data / "bundles").iterdir()) == bundles
    else:
        assert not storage.exists() and not (data / "bundles").exists() and not (data / "tools").exists()


@pytest.mark.parametrize(("declaration", "expected"), [
    pytest.param(None, 2, id="current"),
    pytest.param("earlier", 1, id="earlier"),
    pytest.param("INSTALLER_INTERFACE = 3\n", 2, id="later"),
    pytest.param("INSTALLER_INTERFACE = 1\n", 1, id="first"),
    pytest.param("    INSTALLER_INTERFACE = 2\n", 1, id="indented"),
])
def test_native_helper_interface_is_read_from_its_declaration(tmp_path, declaration, expected):
    helper = tmp_path / "siteops-install.py"
    if declaration is None:
        helper.write_bytes((ROOT / "scripts" / "siteops_distribution.py").read_bytes())
    elif declaration == "earlier":
        helper.write_bytes(EARLIER_HELPER.read_bytes())
    else:
        helper.write_text("import sys\n" + declaration, encoding="utf-8")
    wrapper = tmp_path / "interface.ps1"
    wrapper.write_text(_functions() + "\n\"INTERFACE=$(Get-HelperInterface $env:TEST_HELPER)\"\n", encoding="utf-8")
    result = _run(wrapper, tmp_path, TEST_HELPER=helper)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [f"INTERFACE={expected}"]


def test_native_rerun_moves_an_end_of_life_installation_to_the_pinned_runtime(bundle_factory, tmp_path):
    executable, _ = _native_fixture()
    fixture = _managed_fixture(END_OF_LIFE_KEY)
    # Only the bound runtime is present at first, so the move needs a download.
    managed = tmp_path / "python"
    managed.mkdir()
    shutil.copytree(fixture / END_OF_LIFE_KEY, managed / END_OF_LIFE_KEY)
    # An earlier release still carried wheels for CPython 3.10. The newer one carries none.
    legacy_root, legacy_manifest = bundle_factory(
        3, pythons=("3.10", *SUPPORTED_PYTHONS), requires_python=">=3.10",
    )
    legacy, _ = publish_assets(legacy_root, legacy_manifest, tmp_path / "legacy")
    root, manifest = bundle_factory(1)
    archive, _ = publish_assets(root, manifest, tmp_path / "first")
    current = _production_install_wrapper(tmp_path / "current.ps1", reported=True)
    storage = tmp_path / "existing"
    data = tmp_path / "siteops"
    tool = _seed_previous_installation(legacy, storage, managed, data, END_OF_LIFE_PYTHON)
    configuration = (tool / "pyvenv.cfg").read_bytes()
    settings = dict(
        TEST_UV=executable, TEST_DATA=data, UV_PYTHON_INSTALL_DIR=managed, TEST_ARCHIVE=archive,
        UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin", TEST_REPLACE="1",
    )
    # Site Ops needs Python 3.11 or newer, so a pinned runtime that cannot be installed stops the run.
    refused = _run(
        current, tmp_path, **settings, UV_PYTHON_INSTALL_MIRROR="https://127.0.0.1:9",
        TEST_DOWNLOAD=tmp_path / "download-refused",
    )
    assert refused.returncode != 0
    output = " ".join(refused.stdout.split())
    assert (
        f"FAIL: Site Ops needs Python 3.11 or newer, so the existing Site Ops installation must move to CPython "
        f"{MANAGED_PYTHON}. It stays unchanged until then. CPython {MANAGED_PYTHON} could not be downloaded."
    ) in output, output
    assert "Keep: CPython" not in output and "127.0.0.1" not in output
    assert (tool / "pyvenv.cfg").read_bytes() == configuration
    # Once the pinned runtime is available, the rerun moves the installation to it with the newer release.
    shutil.copytree(_managed_fixture() / MANAGED_KEY, managed / MANAGED_KEY)
    moved = _run(current, tmp_path, **settings, TEST_DOWNLOAD=tmp_path / "download-moved")
    assert moved.returncode == 0, moved.stdout + moved.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" in moved.stdout
    assert (f"Moving the existing Site Ops installation from CPython {END_OF_LIFE_PYTHON} to {MANAGED_PYTHON}."
            in " ".join(moved.stdout.split()))
    assert _runtime_binding(tool) == (MANAGED_PYTHON, managed / MANAGED_KEY)
    observed = subprocess.run(
        [str(storage / "bin" / "siteops.exe"), "--version"], capture_output=True, text=True, timeout=30, check=True,
    )
    assert observed.stdout.strip() == f"siteops {manifest.version}"


def test_native_move_keeps_the_runtime_when_its_patch_release_cannot_be_downloaded(bundle_factory, tmp_path):
    executable, _ = _native_fixture()
    fixture = _managed_fixture(PREVIOUS_KEY)
    # Only the bound runtime is present, so the move needs a download.
    managed = tmp_path / "python"
    managed.mkdir()
    shutil.copytree(fixture / PREVIOUS_KEY, managed / PREVIOUS_KEY)
    root, manifest = bundle_factory(1)
    archive, _ = publish_assets(root, manifest, tmp_path / "first")
    current = _production_install_wrapper(tmp_path / "current.ps1", reported=True)
    storage = tmp_path / "existing"
    data = tmp_path / "siteops"
    tool = _seed_previous_installation(archive, storage, managed, data)
    configuration = (tool / "pyvenv.cfg").read_bytes()
    result = _run(
        current, tmp_path, TEST_UV=executable, TEST_DATA=data, UV_PYTHON_INSTALL_DIR=managed,
        UV_PYTHON_INSTALL_MIRROR="https://127.0.0.1:9", TEST_ARCHIVE=archive,
        TEST_DOWNLOAD=tmp_path / "download-keep", UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin",
        TEST_REPLACE="",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" in result.stdout
    output = " ".join(result.stdout.split())
    assert f"Keep: CPython {PREVIOUS_PYTHON} for the existing Site Ops installation." in output
    assert f"CPython {MOVED_PYTHON} could not be downloaded." in output
    assert "Moving" not in output and "127.0.0.1" not in output
    assert (tool / "pyvenv.cfg").read_bytes() == configuration
    assert not (managed / MOVED_KEY).exists()


def test_native_move_while_the_tool_runs_leaves_it_intact_for_a_retry(bundle_factory, tmp_path):
    executable, _ = _native_fixture()
    managed = _managed_fixture(PREVIOUS_KEY, MOVED_KEY)
    root, manifest = bundle_factory(1)
    archive, _ = publish_assets(root, manifest, tmp_path / "first")
    current = _production_install_wrapper(tmp_path / "current.ps1", reported=True)
    storage = tmp_path / "existing"
    data = tmp_path / "siteops"
    tool = _seed_previous_installation(archive, storage, managed, data)
    settings = dict(
        TEST_UV=executable, TEST_DATA=data, UV_PYTHON_INSTALL_DIR=managed, TEST_ARCHIVE=archive,
        UV_TOOL_DIR=storage / "tools", UV_TOOL_BIN_DIR=storage / "bin", TEST_REPLACE="",
    )
    before = {path: path.read_bytes() for path in sorted(tool.rglob("*")) if path.is_file()}
    # A running interpreter from the tool holds its files open, as a running siteops command does. It writes no
    # bytecode, so the tool's files stay as they were.
    job = WindowsJob()
    running = subprocess.Popen(
        [str(tool / "Scripts" / "python.exe"), "-B", "-c", "import time; time.sleep(300)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=_CREATE_SUSPENDED,
    )
    try:
        job.assign_and_resume(running)
        time.sleep(2)
        locked = _run(current, tmp_path, **settings, TEST_DOWNLOAD=tmp_path / "download-locked")
    finally:
        job.stop(running)
        job.close()
    # The helper finds the held files before uv changes the tool, so the tool stays as it was.
    assert locked.returncode != 0
    assert (
        "FAIL: A running siteops command holds the Site Ops tool. Close every running siteops command, then run "
        "this command again." in locked.stdout
    ), locked.stdout + locked.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" not in locked.stdout and "Keep: CPython" not in locked.stdout
    assert {path: path.read_bytes() for path in sorted(tool.rglob("*")) if path.is_file()} == before
    assert _runtime_binding(tool) == (PREVIOUS_PYTHON, managed / PREVIOUS_KEY)
    # Once the command ends, the same command moves the tool, with no removal first.
    retry = _run(current, tmp_path, **settings, TEST_DOWNLOAD=tmp_path / "download-retry")
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert "PRODUCTION_INSTALL_ACCEPTED" in retry.stdout
    assert _runtime_binding(tool) == (MOVED_PYTHON, managed / MOVED_KEY)


@pytest.mark.parametrize(
    ("fault", "expected"),
    [("library", "RUNTIME_ACL"), ("directory", "RUNTIME_ACL"), ("junction", "RUNTIME_TYPE")],
)
def test_native_python_inventory_does_not_execute_before_runtime_admission(
    tmp_path, fault, expected
):
    managed = tmp_path / "managed"
    concrete = managed / MANAGED_KEY
    concrete.mkdir(parents=True)
    shutil.copy2(shutil.which("where.exe"), concrete / "python.exe")
    library_directory = concrete / "DLLs"
    library_directory.mkdir()
    library = library_directory / LIBRARY
    library.write_bytes(b"synthetic library")
    unsafe = library if fault == "library" else library_directory
    if fault == "junction":
        outside = tmp_path / "outside"
        outside.mkdir()
        junction = concrete / "redirected"
        subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-Command",
                "New-Item -ItemType Junction -Path $env:TEST_JUNCTION "
                "-Target $env:TEST_OUTSIDE -ErrorAction Stop | Out-Null",
            ],
            env={**os.environ, "TEST_JUNCTION": str(junction), "TEST_OUTSIDE": str(outside)},
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
    else:
        subprocess.run(
            [
                "icacls.exe", str(unsafe), "/grant",
                "*S-1-5-32-545:(OI)(CI)M" if fault == "directory" else "*S-1-5-32-545:M",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
    wrapper = tmp_path / "inventory.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython"
        )
        + """
function Stage([string]$message) { }
function Invoke-Uv([string]$tool, [string[]]$arguments) {
    if ($arguments -contains 'list') {
        [IO.File]::WriteAllText($env:TEST_MARKER, 'interpreter inventory executed')
        return $env:TEST_RECORD
    }
    throw 'Unexpected uv operation.'
}
Select-ManagedPython 'unused' $env:TEST_MANAGED $null $null
""",
        encoding="utf-8",
    )
    record = RUNTIME_RECORD
    marker = tmp_path / "unadmitted-inventory"
    try:
        result = _run(
            wrapper,
            tmp_path,
            TEST_MANAGED=managed,
            TEST_TOOLS=tmp_path / "tools",
            TEST_MARKER=marker,
            TEST_RECORD=json.dumps([record]),
        )
        assert result.returncode != 0
        assert expected in result.stderr
        assert not marker.exists()
    finally:
        if fault == "junction":
            junction.rmdir()
            assert outside.is_dir()
        else:
            subprocess.run(
                ["icacls.exe", str(unsafe), "/remove:g", "*S-1-5-32-545"],
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )


@pytest.mark.parametrize("bound", [MANAGED_PYTHON, PREVIOUS_PYTHON], ids=["current", "moving"])
@pytest.mark.parametrize(
    "previous", [
        "external", "writable-interpreter", "writable-library", "other-command", "missing-command",
        "missing-exposed", "safe",
    ],
)
def test_native_replacement_admits_previous_tool_before_uv(tmp_path, previous, bound):
    bound_key = f"cpython-{bound}-windows-x86_64-none"
    managed = _managed_fixture(PREVIOUS_KEY, MOVED_KEY)
    concrete = managed / bound_key
    tool_directory = tmp_path / "tools"
    tool = tool_directory / "siteops"
    scripts = tool / "Scripts"
    scripts.mkdir(parents=True)
    interpreter = scripts / "python.exe"
    shutil.copy2(shutil.which("where.exe"), interpreter)
    library = scripts / LIBRARY
    library.write_bytes(b"synthetic library")
    # A rebuild that did not finish can leave the tool without its own command.
    if previous != "missing-command":
        shutil.copy2(shutil.which("where.exe"), scripts / "siteops.exe")
    # The exposed command must be the tool's own copy before anything reads or changes the tool.
    command = tmp_path / "bin" / "siteops.exe"
    command.parent.mkdir()
    if previous == "other-command":
        command.write_bytes(b"another installation's command")
    elif previous != "missing-exposed":
        shutil.copy2(shutil.which("where.exe"), command)
    home = concrete if previous != "external" else tmp_path / "external"
    (tool / "pyvenv.cfg").write_text(
        f"version_info = {bound}\nhome = {home}\n", encoding="utf-8"
    )
    unsafe = {
        "writable-interpreter": interpreter,
        "writable-library": library,
    }.get(previous)
    if unsafe:
        subprocess.run(
            ["icacls.exe", str(unsafe), "/grant", "*S-1-5-32-545:M"],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
    source = SCRIPT.read_text(encoding="utf-8")
    callsite = source.split("    $bound = Select-BoundRuntime $pythonDirectory $toolDirectory\n", 1)[1].split(
        "    $version = $installed.version", 1
    )[0]
    wrapper = tmp_path / "replacement.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Select-ManagedPython"
        )
        + """
function Stage([string]$message) { Write-Host $message }
function Invoke-Uv { throw 'Unexpected uv operation.' }
function Confirm-Selection([string]$Python, [string]$Tools, [switch]$Replace) {
    [IO.File]::WriteAllText($env:TEST_GATE, "$Python|$Replace")
}
function Check-Payload([string[]]$arguments) {
    [IO.File]::WriteAllText($env:TEST_MARKER, ($arguments -join '|'))
    return [pscustomobject]@{ version = '1.0.0'; wheel = 'wheels/siteops-1.0.0.whl' }
}
$uv = 'unused'
$pythonDirectory = $env:TEST_MANAGED
$toolDirectory = $env:TEST_TOOLS
$toolHome = Join-Path $toolDirectory 'siteops'
$expectedCommand = $env:TEST_COMMAND
$Replace = $true
$archive = 'unused'
$bundle = 'unused'
$bundleStaging = 'bundle-staging-run'
$Repository = 'example/publisher'
$engineCommit = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
$engineRef = 'refs/heads/main'
    $bound = Select-BoundRuntime $pythonDirectory $toolDirectory
"""
        + callsite
        + "\n'REPLACEMENT_ACCEPTED'\n",
        encoding="utf-8",
    )
    marker = tmp_path / "native-install"
    gate = tmp_path / "selection-gate"
    try:
        result = _run(
            wrapper,
            tmp_path,
            TEST_MANAGED=managed,
            TEST_TOOLS=tool_directory,
            TEST_MARKER=marker,
            TEST_GATE=gate,
            TEST_COMMAND=command,
        )
        if previous == "safe" or (previous in {"missing-command", "missing-exposed"} and bound == MANAGED_PYTHON):
            assert result.returncode == 0, result.stdout + result.stderr
            arguments = marker.read_text(encoding="utf-8").split("|")
            # The helper takes the earlier runtime, then the bundle staging the bootstrap created.
            assert arguments[-1] == "bundle-staging-run"
            if bound == PREVIOUS_PYTHON:
                assert gate.read_text(encoding="utf-8") == f"{concrete / 'python.exe'}|True"
                assert (
                    f"Moving the existing Site Ops installation from CPython {PREVIOUS_PYTHON} to {MOVED_PYTHON}."
                    in result.stdout
                )
                assert arguments[-2] == str(home)
            else:
                assert not gate.exists() and "Moving" not in result.stdout
                assert arguments[-2] == "-"
        else:
            # The tool and its runtime are refused before the selection gate and before uv.
            assert result.returncode != 0
            expected = {
                "external": "not an available uv-managed Python",
                "writable-interpreter": "TOOL_ACL",
                # The tool's own files are named as the tool's, not as a Python runtime.
                "writable-library": f"TOOL_ACL: The Site Ops tool in {tool} is writable by another user.",
                "other-command": "The exposed command belongs to another installation.",
                # Before the move downloads a runtime for it.
                "missing-command": " is incomplete. Close every running siteops command",
                "missing-exposed": " is incomplete. Close every running siteops command",
            }[previous]
            # Windows PowerShell wraps a long error at the console width, inside a word too.
            assert "".join(expected.split()) in "".join(result.stderr.split()), result.stderr
            assert not marker.exists() and not gate.exists()
            assert "Moving" not in result.stdout and "Provisioning" not in result.stdout
    finally:
        if unsafe:
            subprocess.run(
                ["icacls.exe", str(unsafe), "/remove:g", "*S-1-5-32-545"],
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )


# The selected uv is the pinned tooling copy, whatever occupies an explicit maintenance location.
@pytest.mark.parametrize("tamper", [False, True])
def test_native_maintenance_copy_is_never_selected(tmp_path, tamper):
    executable, archive = _native_fixture()
    data = tmp_path / "siteops"
    profile = tmp_path / "profile"
    profile.mkdir()
    bin_directory = tmp_path / "override-bin"
    bin_directory.mkdir(parents=True)
    maintenance = bin_directory / "uv.exe"
    shutil.copy2(shutil.which("where.exe") if tamper else executable, maintenance)
    wrapper = tmp_path / "maintenance.ps1"
    wrapper.write_text(
        _functions(
            "Require-PrivateDataRoot", "Ensure-UvStorage", "Require-PrivateExecutablePath",
            "Assert-UvArchive", "Assert-PinnedUv", "Select-Uv",
        )
        + """
function Native([string]$name) { return $null }
function Stage([string]$message) { Write-Host $message }
$env:USERPROFILE = $env:TEST_PROFILE
$data = $env:TEST_DATA
Require-PrivateDataRoot $data
$cache = Join-Path $data 'tools\\uv\\0.13.14'
Ensure-UvStorage $cache
Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $cache 'uv-windows.zip')
Copy-Item -LiteralPath $env:TEST_QUALIFIED -Destination (Join-Path $cache 'uv.exe')
$selected = Select-Uv $data $env:TEST_DATA $null
if ($selected -cne (Join-Path $cache 'uv.exe')) { throw 'The maintenance command was selected.' }
$commandDirectory = if ($env:UV_TOOL_BIN_DIR) { $env:UV_TOOL_BIN_DIR } else { Join-Path $env:USERPROFILE '.local\\bin' }
Ensure-UvStorage $commandDirectory
if (-not $script:UvOnPath) { Expose-MaintenanceUv $selected $commandDirectory }
'PINNED_CACHE_SELECTED'
""",
        encoding="utf-8",
    )
    before = maintenance.read_bytes()
    result = _run(
        wrapper,
        tmp_path,
        TEST_PROFILE=profile,
        TEST_DATA=data,
        TEST_ARCHIVE=archive,
        TEST_QUALIFIED=executable,
        UV_TOOL_BIN_DIR=bin_directory,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PINNED_CACHE_SELECTED" in result.stdout
    assert (_ANOTHER_UV in result.stdout) is tamper
    assert _OCCUPIED_UV not in result.stdout
    assert maintenance.read_bytes() == before


def test_native_first_exposure_honors_explicit_uv_tool_bin_dir(tmp_path):
    executable, archive = _native_fixture()
    data = tmp_path / "siteops"
    profile = tmp_path / "profile"
    profile.mkdir()
    bin_directory = tmp_path / "override-bin"
    wrapper = tmp_path / "expose.ps1"
    wrapper.write_text(
        _functions(
            "Require-PrivateDataRoot", "Ensure-UvStorage", "Require-PrivateExecutablePath",
            "Assert-UvArchive", "Assert-PinnedUv", "Select-Uv",
        )
        + """
function Native([string]$name) { return $null }
function Stage([string]$message) { Write-Host $message }
$env:USERPROFILE = $env:TEST_PROFILE
$data = $env:TEST_DATA
Require-PrivateDataRoot $data
$cache = Join-Path $data 'tools\\uv\\0.13.14'
Ensure-UvStorage $cache
Copy-Item -LiteralPath $env:TEST_ARCHIVE -Destination (Join-Path $cache 'uv-windows.zip')
Copy-Item -LiteralPath $env:TEST_QUALIFIED -Destination (Join-Path $cache 'uv.exe')
$selected = Select-Uv $data $env:TEST_DATA $null
if ($selected -cne (Join-Path $data 'tools\\uv\\0.13.14\\uv.exe')) {
    throw 'Wrong native uv selected.'
}
$commandDirectory = if ($env:UV_TOOL_BIN_DIR) { $env:UV_TOOL_BIN_DIR } else { Join-Path $env:USERPROFILE '.local\\bin' }
Ensure-UvStorage $commandDirectory
if (-not $script:UvOnPath) { Expose-MaintenanceUv $selected $commandDirectory }
'EXPOSURE_ACCEPTED'
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper, tmp_path, TEST_PROFILE=profile, TEST_DATA=data, UV_TOOL_BIN_DIR=bin_directory,
        TEST_ARCHIVE=archive, TEST_QUALIFIED=executable,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXPOSURE_ACCEPTED" in result.stdout
    assert (bin_directory / "uv.exe").read_bytes() == executable.read_bytes()
    assert not (profile / ".local" / "bin" / "uv.exe").exists()


# Long failures wrap differently in each edition's error view, so wrappers report them on stdout.
_REPORTED_FAIL = "function Fail([string]$message) { Write-Host ('FAIL: ' + $message); exit 1 }\n"


_GH_OUTCOMES = {
    "accepted": "GH_SELECTED",
    "missing": "FAIL: GitHub CLI 2.95 or newer is required. Install it from https://cli.github.com, then retry.",
    "old": "FAIL: GitHub CLI 2.95 or newer is required. Install it from https://cli.github.com, then retry.",
    "writable": (
        "FAIL: The GitHub CLI executable must be owned by an administrator or the current user "
        "and protected from other users."
    ),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("case", sorted(_GH_OUTCOMES))
def test_native_github_cli_is_an_admitted_prerequisite(tmp_path, shell, case):
    program = _shell(shell)
    tools = tmp_path / "gh"
    tools.mkdir()
    gh = tools / "gh.cmd"
    gh.write_text(
        "@echo off\n"
        'echo ran>"%TEST_MARKER%"\n'
        f"echo gh version {'2.94.1' if case == 'old' else '2.95.0'} (fixture)\n",
        encoding="ascii",
    )
    wrapper = tmp_path / "gh.ps1"
    wrapper.write_text(
        _functions("Require-PrivateExecutablePath", "Select-GitHubCli")
        + "\n" + _REPORTED_FAIL
        + """
function Native([string]$name) {
    if ($name -cne 'gh.exe') { throw 'Unexpected native command.' }
    if ($env:TEST_GH) { return $env:TEST_GH }
    return $null
}
$selected = Select-GitHubCli
if ($selected -cne $env:TEST_GH) { throw 'The admitted GitHub CLI path was not returned.' }
'GH_SELECTED'
""",
        encoding="utf-8",
    )
    if case == "writable":
        grant = subprocess.run(
            ["icacls.exe", str(tools), "/grant", "*S-1-5-32-545:(OI)(CI)M"],
            capture_output=True, text=True, timeout=20,
        )
        if grant.returncode:
            pytest.skip("The test user cannot change the synthetic GitHub CLI ACL.")
    marker = tmp_path / "executed"
    try:
        result = _run(
            wrapper, tmp_path, program=program,
            TEST_GH="" if case == "missing" else gh, TEST_MARKER=marker,
        )
    finally:
        if case == "writable":
            subprocess.run(
                ["icacls.exe", str(tools), "/remove:g", "*S-1-5-32-545"],
                capture_output=True, text=True, check=True, timeout=20,
            )
    assert (result.returncode == 0) is (case == "accepted"), result.stdout + result.stderr
    assert _GH_OUTCOMES[case] in result.stdout
    # The version probe runs only after the file and its directories pass admission.
    assert marker.exists() is (case in {"accepted", "old"})


# Each case selects bin\tool.exe beneath its own folder with one spelling of the private root.
_ORDINAL_ROOTS = {
    "exact": ("{bin}", "ADMITTED"),
    "letter-case": ("{upper}", "ADMITTED"),
    # Culture comparisons ignore U+00AD, although it names another file or directory.
    "soft-hyphen-file": ("{bin}\\too\u00adl.exe", "TOOL_PATH"),
    "soft-hyphen-root": ("{folder}\\b\u00adin", "TOOL_PATH"),
    "dotless-i": ("{folder}\\b\u0131n", "TOOL_PATH"),
    "dotted-i": ("{folder}\\B\u0130N", "TOOL_PATH"),
    # The root folder takes the stricter rights of the tool root, whatever its letter case.
    "writable-root": ("{upper}", "TOOL_ACL"),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("culture", ["en-US", "tr-TR"])
def test_native_executable_root_is_compared_ordinally(tmp_path, shell, culture):
    program = _shell(shell)
    cases = []
    for name, (root, _) in _ORDINAL_ROOTS.items():
        directory = tmp_path / name / "bin"
        directory.mkdir(parents=True)
        (directory / "tool.exe").write_bytes(b"inert")
        cases.append(
            {
                "name": name,
                "tool": str(directory / "tool.exe"),
                "root": root.format(
                    bin=directory, upper=str(directory).upper(), folder=directory.parent
                ),
            }
        )
    writable = tmp_path / "writable-root" / "bin"
    # Users may add files to this folder only, which matters only inside a tool root.
    grant = subprocess.run(
        ["icacls.exe", str(writable), "/grant", "*S-1-5-32-545:(WD)"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if grant.returncode:
        pytest.skip("The test user cannot change the synthetic tool root ACL.")
    wrapper = tmp_path / "roots.ps1"
    wrapper.write_text(
        _functions("Require-PrivateExecutablePath")
        + r"""
$culture = [Globalization.CultureInfo]::new($env:TEST_CULTURE)
[Threading.Thread]::CurrentThread.CurrentCulture = $culture
[Threading.Thread]::CurrentThread.CurrentUICulture = $culture
'UPPER_I=' + [int][char]'i'.ToUpper()
$cases = $env:TEST_CASES | ConvertFrom-Json
foreach ($case in $cases) {
    $result = try {
        Require-PrivateExecutablePath $case.tool $case.root
        'ADMITTED'
    } catch {
        [regex]::Match("$_", 'TOOL_[A-Z]+').Value
    }
    $case.name + '=' + $result
}
""",
        encoding="utf-8",
    )
    try:
        result = _run(
            wrapper, tmp_path, program=program, TEST_CULTURE=culture, TEST_CASES=json.dumps(cases)
        )
    finally:
        subprocess.run(
            ["icacls.exe", str(writable), "/remove:g", "*S-1-5-32-545"],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    # Turkish uppercases i to U+0130, so this shows the culture applies.
    assert lines[0] == f"UPPER_I={0x130 if culture == 'tr-TR' else ord('I')}"
    assert dict(line.split("=", 1) for line in lines[1:]) == {
        name: expected for name, (_, expected) in _ORDINAL_ROOTS.items()
    }


def _hold_install_lock(data: Path):
    """Hold the install lock open, and return its release.

    The handle lets others read and write, so only an installation that asks for the file alone is refused.
    """
    import _winapi

    handle = _winapi.CreateFile(
        str(data / "install.lock"), _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 3, 0,
        _winapi.OPEN_EXISTING, 0, 0,
    )
    return lambda: _winapi.CloseHandle(handle)


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_staging_is_private_per_run_and_replaces_temporary_storage(tmp_path, shell):
    program = _shell(shell)
    source = SCRIPT.read_text(encoding="utf-8")
    prefix = "# One installation runs at a time for each data root."
    # The lock and staging setup end where source discovery begins.
    setup = prefix + source.split(prefix, 1)[1].split("    if (-not $commitSupplied) {\n", 1)[0]
    # The cleanup ends where the installation function does.
    cleanup = "finally {\n" + source.split("\nfinally {\n", 1)[1].split("\n}\n}\n", 1)[0] + "\n}\n"
    wrapper = tmp_path / "staging.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + "\n$data = $env:TEST_DATA\nRequire-PrivateDataRoot $data\n"
        + setup
        + """
    $acl = Read-NodeAcl $download -Directory
    'RUN=' + $download
    'RUN_OWNED=' + ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ceq
        [Security.Principal.WindowsIdentity]::GetCurrent().User.Value)
    'RUN_PROTECTED=' + $acl.AreAccessRulesProtected
    'TEMP=' + $env:TEMP
    'TMP=' + $env:TMP
    'TMPDIR=' + $env:TMPDIR
    [IO.File]::WriteAllText((Join-Path $env:TEMP 'scratch'), 'private')
}
"""
        + cleanup
        + "\n'AFTER_TEMP=' + $env:TEMP\n'AFTER_TMPDIR=' + $env:TMPDIR\n",
        encoding="utf-8",
    )
    data = tmp_path / "siteops"
    environment = {"TEST_DATA": data, "TEMP": tmp_path, "TMP": tmp_path, "TMPDIR": "caller-tmpdir"}
    first = _run(wrapper, tmp_path, program=program, **environment)
    assert first.returncode == 0, first.stdout + first.stderr

    staging = data / "install-staging"
    # A second installation refuses before it changes anything while another holds the lock.
    left = staging / "left-by-the-holder"
    left.mkdir()
    release = _hold_install_lock(data)
    try:
        held = _run(wrapper, tmp_path, program=program, **environment)
    finally:
        release()
    assert held.returncode != 0
    assert (
        "Another Site Ops installation is running for this account. Wait for it to finish, then run this "
        "command again." in " ".join((held.stdout + held.stderr).split())
    )
    assert "RUN=" not in held.stdout and left.is_dir()
    bundles = data / "bundles"
    bundles.mkdir()
    kept = bundles / ("a" * 64)
    kept.mkdir()
    scratch = [bundles / "uv-install-left", bundles / "bundle-staging-left"]
    for directory in scratch:
        (directory / "partial").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="ascii")
    stale = staging / "stale-plain"
    stale.mkdir()
    (stale / "partial.zip").write_bytes(b"partial")
    linked = staging / "stale-linked"
    (linked / "nested").mkdir(parents=True)
    subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(linked / "nested" / "link"), str(outside)],
        capture_output=True, text=True, check=True, timeout=20,
    )
    stale_file = staging / "stale-file"
    stale_file.write_bytes(b"partial")
    fresh = staging / "fresh"
    fresh.mkdir()
    expired = time.time() - 2 * 86400
    for path in (stale, linked, stale_file):
        os.utime(path, (expired, expired))

    second = _run(wrapper, tmp_path, program=program, **environment)
    assert second.returncode == 0, second.stdout + second.stderr
    values = dict(line.split("=", 1) for line in second.stdout.splitlines() if "=" in line)
    run = Path(values["RUN"])
    assert run.parent == staging
    assert values["RUN_OWNED"] == "True" and values["RUN_PROTECTED"] == "True"
    assert values["TEMP"] == values["TMP"] == values["TMPDIR"] == str(run / "temp")
    assert values["AFTER_TEMP"] == str(tmp_path) and values["AFTER_TMPDIR"] == "caller-tmpdir"
    assert not run.exists()
    # Under the lock, no other run uses staging or helper scratch, whatever its age.
    assert not any(path.exists() for path in (stale, stale_file, fresh, left, *scratch))
    assert kept.is_dir()
    # Removing a stale entry never follows a link out of private staging.
    assert (outside / "keep.txt").read_text(encoding="ascii") == "keep"
    assert (data / "install.lock").is_file()
    # A staging file that cannot be removed never replaces the installation's own error.
    failing = tmp_path / "failing.ps1"
    failing.write_text(
        wrapper.read_text(encoding="utf-8").replace(
            "    [IO.File]::WriteAllText((Join-Path $env:TEMP 'scratch'), 'private')\n",
            "    $held = [IO.File]::Open((Join-Path $env:TEMP 'held'), 'Create', 'ReadWrite', 'None')\n"
            "    throw 'ORIGINAL_FAILURE'\n",
        ),
        encoding="utf-8",
    )
    failed = _run(failing, tmp_path, program=program, **environment)
    assert failed.returncode != 0
    assert "ORIGINAL_FAILURE" in failed.stdout + failed.stderr
    leftover = [path for path in staging.iterdir() if path.name != "stale-linked"]
    assert len(leftover) == 1 and (leftover[0] / "temp" / "held").is_file()
    # A bundle store that cannot be listed is refused with its category before the scan reads it.
    shutil.rmtree(leftover[0], ignore_errors=True)
    admission = "    $root = Join-Path $data 'bundles'\n    Require-PrivateDataRoot $root\n"
    assert source.count(admission) == 1
    admitted = tmp_path / "admitted.ps1"
    admitted.write_text(
        _functions("Require-PrivateDataRoot")
        + "\n$data = $env:TEST_DATA\nRequire-PrivateDataRoot $data\n"
        + setup
        + admission
        + "    'ADMITTED'\n}\n"
        + cleanup,
        encoding="utf-8",
    )
    subprocess.run(["icacls.exe", str(bundles), "/deny", "*S-1-1-0:(RD)"], capture_output=True, check=True, timeout=20)
    try:
        unlisted = _run(admitted, tmp_path, program=program, **environment)
    finally:
        subprocess.run(["icacls.exe", str(bundles), "/remove:d", "*S-1-1-0"], capture_output=True, check=True, timeout=20)
    output = "".join((unlisted.stdout + unlisted.stderr).split())
    assert unlisted.returncode != 0 and "ADMITTED" not in unlisted.stdout
    assert "ConfigureaprivateSiteOpsdataroot.ROOT_DATA_ACL" in output, unlisted.stdout + unlisted.stderr
    assert "Accesstothepath" not in output and kept.is_dir()


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_a_stopped_installation_releases_the_lock_for_the_next_run(tmp_path, shell):
    program = _shell(shell)
    source = SCRIPT.read_text(encoding="utf-8")
    prefix = "# One installation runs at a time for each data root."
    setup = prefix + source.split(prefix, 1)[1].split("    if (-not $commitSupplied) {\n", 1)[0]
    cleanup = "finally {\n" + source.split("\nfinally {\n", 1)[1].split("\n}\n}\n", 1)[0] + "\n}\n"
    wrapper = tmp_path / "held.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + "\n$data = $env:TEST_DATA\nRequire-PrivateDataRoot $data\n"
        + setup
        + """
    'RUN=' + $download
    if ($env:TEST_READY) {
        [IO.File]::WriteAllText($env:TEST_READY, $download)
        Start-Sleep -Seconds 120
    }
}
"""
        + cleanup,
        encoding="utf-8",
    )
    data = tmp_path / "siteops"
    environment = {
        key: item for key, item in os.environ.items() if not key.upper().startswith(("UV_", "PYTHON"))
    }
    ready = tmp_path / "ready"
    environment.update(TEST_DATA=str(data), TEMP=str(tmp_path), TMP=str(tmp_path), TEST_READY=str(ready))
    # The first installation holds the lock and its staging until it is stopped, as Stop-Process or a
    # closed console stops it, so neither its finally block nor its cleanup runs.
    holder = subprocess.Popen(
        [program, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        cwd=tmp_path, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.is_file() and holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert ready.is_file(), "The first installation did not take the lock."
        held_run = Path(ready.read_text(encoding="utf-8"))
        waiting = _run(wrapper, tmp_path, program=program, TEST_DATA=data, TEMP=tmp_path, TMP=tmp_path)
    finally:
        holder.kill()
        holder.wait(timeout=30)
    assert waiting.returncode != 0
    assert "Another Site Ops installation is running for this account." in " ".join(
        (waiting.stdout + waiting.stderr).split()
    )
    assert held_run.is_dir()
    # Windows closes the stopped process's handle, so the next run takes the lock and removes that staging.
    after = _run(wrapper, tmp_path, program=program, TEST_DATA=data, TEMP=tmp_path, TMP=tmp_path)
    assert after.returncode == 0, after.stdout + after.stderr
    assert "RUN=" in after.stdout
    assert not held_run.exists()
    assert list((data / "install-staging").iterdir()) == []


@pytest.mark.parametrize("kind", ["file-link", "junction"])
def test_native_install_lock_is_never_a_link(tmp_path, kind):
    source = SCRIPT.read_text(encoding="utf-8")
    prefix = "# One installation runs at a time for each data root."
    setup = prefix + source.split(prefix, 1)[1].split("    if (-not $commitSupplied) {\n", 1)[0]
    cleanup = "finally {\n" + source.split("\nfinally {\n", 1)[1].split("\n}\n}\n", 1)[0] + "\n}\n"
    wrapper = tmp_path / "linked-lock.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + "\n$data = $env:TEST_DATA\nRequire-PrivateDataRoot $data\n"
        + setup
        + "\n    'RUN=' + $download\n}\n"
        + cleanup,
        encoding="utf-8",
    )
    data = tmp_path / "siteops"
    first = _run(wrapper, tmp_path, TEST_DATA=data, TEMP=tmp_path, TMP=tmp_path)
    assert first.returncode == 0, first.stdout + first.stderr
    lock = data / "install.lock"
    lock.unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "kept.txt"
    target.write_text("unchanged", encoding="ascii")
    if kind == "file-link":
        try:
            lock.symlink_to(target)
        except OSError as error:
            if error.winerror == 1314 and os.environ.get("SITEOPS_REQUIRE_WINDOWS_SYMLINK_REJECTION") != "1":
                pytest.skip("This host cannot create the required file link.")
            raise
    else:
        subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(lock), str(outside)],
            capture_output=True, text=True, check=True, timeout=20,
        )
    result = _run(wrapper, tmp_path, TEST_DATA=data, TEMP=tmp_path, TMP=tmp_path)
    assert result.returncode != 0
    # Windows PowerShell wraps the message at the console width.
    expected = "".join(f"The installation lock in {data} could not be opened.".split())
    assert expected in "".join((result.stdout + result.stderr).split())
    assert "RUN=" not in result.stdout
    assert target.read_text(encoding="ascii") == "unchanged"
    assert [path.name for path in outside.iterdir()] == ["kept.txt"]


@pytest.mark.parametrize("occupied", [False, True, "partial"])
def test_native_retained_downloads_move_into_new_private_caches(tmp_path, occupied):
    source = SCRIPT.read_text(encoding="utf-8")
    start = "    # Retained files are kept before enrollment, so a failed enrollment leaves a complete installation.\n"
    retain = start + source.split(start, 1)[1].split('    Stage "Command directory: $commandDirectory."\n', 1)[0]
    wrapper = tmp_path / "retain.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Publish-Retained")
        + "\n" + _REPORTED_FAIL
        + """
function Stage([string]$message) { Write-Host $message }
$data = $env:TEST_DATA
Require-PrivateDataRoot $data
$download = Join-Path $data 'staging'
Require-PrivateDataRoot $download
$referenceDownload = Join-Path $download 'reference'
Require-PrivateDataRoot $referenceDownload
foreach ($name in @('siteops-install.zip', 'siteops-install.zip.attestation.jsonl')) {
    [IO.File]::WriteAllText((Join-Path $download $name), $name)
}
foreach ($name in @('siteops-engine.json', 'siteops-engine.json.attestation.jsonl')) {
    [IO.File]::WriteAllText((Join-Path $referenceDownload $name), $name)
}
$assets = $download
$cache = Join-Path $data 'release'
$referenceCache = Join-Path $data 'reference'
# An empty directory holds nothing to keep, so only one with content is occupied.
Require-PrivateDataRoot $cache
if ($env:TEST_OCCUPIED -eq '1') { [IO.File]::WriteAllText((Join-Path $cache 'other'), 'other') }
# A move that fails partway, as an interrupted run would, publishes no cache.
if ($env:TEST_OCCUPIED -eq 'partial') { Remove-Item -LiteralPath (Join-Path $download 'siteops-install.zip.attestation.jsonl') }
"""
        + _retention_admission()
        + retain
        + "\n'RETAINED'\n",
        encoding="utf-8",
    )
    data = tmp_path / "siteops"
    result = _run(wrapper, tmp_path, TEST_DATA=data, TEST_OCCUPIED={False: "", True: "1"}.get(occupied, occupied))
    bundle = ("siteops-install.zip", "siteops-install.zip.attestation.jsonl")
    reference = ("siteops-engine.json", "siteops-engine.json.attestation.jsonl")
    # The installation still succeeds, and the next run downloads what this one could not keep.
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RETAINED" in result.stdout
    missed = "The release download was not retained, so the next run downloads it again."
    assert (missed in result.stdout) is bool(occupied)
    if occupied == "partial":
        assert not (data / "release").exists()
    elif occupied:
        assert [item.name for item in (data / "release").iterdir()] == ["other"]
        assert all((data / "staging" / name).is_file() for name in bundle)
    for cache, staged, names in (
        *([] if occupied else [(data / "release", data / "staging", bundle)]),
        (data / "reference", data / "staging" / "reference", reference),
    ):
        assert sorted(item.name for item in cache.iterdir()) == sorted(names)
        assert all((cache / name).read_text(encoding="ascii") == name for name in names)
        assert not any((staged / name).exists() for name in names)


# The stubs model the saved user PATH as its registry kind and raw text. The uv stub
# writes the way uv 0.12.20 through 0.13.14 does: it prepends the raw text and always saves REG_EXPAND_SZ.
_PATH_STUBS = r"""
function Stage([string]$message) { Write-Host "STAGE $message" }
$script:userPath = $env:TEST_USER_PATH
$script:userKind = if ($env:TEST_USER_KIND) { $env:TEST_USER_KIND } else { 'ExpandString' }
$script:uvCalls = 0
function Read-SavedPath([string]$Scope) {
    if ($Scope -ceq 'Machine') { return $env:TEST_MACHINE_PATH }
    if ($script:userKind -ceq 'Binary') { return $null }
    $value = $script:userPath
    if ($script:userKind -ceq 'ExpandString') { $value = [Environment]::ExpandEnvironmentVariables($value) }
    # Another installation saves the directory right after the first read.
    if ($env:TEST_RACE -and -not $script:raced) {
        $script:raced = $true
        $script:userPath = $env:TEST_DIRECTORY + ';' + $script:userPath
    }
    return $value
}
function Read-RawUserPath() {
    if ($script:userKind -ceq 'Binary') { return $null }
    return @{ Kind = $script:userKind; Value = $script:userPath }
}
function Invoke-Uv([string]$Executable, [string[]]$Arguments) {
    $script:uvCalls++
    if ($Executable -cne $env:TEST_UV -or ($Arguments -join ' ') -cne 'tool update-shell') {
        throw 'Unexpected uv call.'
    }
    $tail = $script:userPath
    switch -CaseSensitive ($env:TEST_UV_RESULT) {
        'fail' { throw 'Site Ops installation failed: uv' }
        'unchanged' { return }
        'plain' { $script:userKind = 'String' }
        'expand' { $script:userKind = 'ExpandString'; $tail = [Environment]::ExpandEnvironmentVariables($tail) }
        default { $script:userKind = 'ExpandString' }
    }
    $script:userPath = if ($tail) { $env:TEST_DIRECTORY + ';' + $tail } else { $env:TEST_DIRECTORY }
}
"""

# Console code pages differ, so wrappers print characters outside printable ASCII as \uXXXX.
_SHOW_TEXT = r"""
function Show-Text([string]$text) {
    return [regex]::Replace($text, '[^ -~]', { param($found) '\u{0:X4}' -f [int][char]$found.Value })
}
"""


def _shown(text):
    return "".join(character if " " <= character <= "~" else f"\\u{ord(character):04X}" for character in text)


@pytest.mark.parametrize(
    ("case", "kind", "saved", "uv_result", "state", "calls"),
    [
        ("absent", "ExpandString", "C:\\Tools;{other}", "prepend", "added", 1),
        ("plain-text", "String", "C:\\Tools;{other}", "prepend", "added", 1),
        ("no-value", "None", "", "prepend", "added", 1),
        ("expandable-names", "ExpandString", "%SystemRoot%\\Tools;C:\\Tools", "prepend", "added", 1),
        ("literal-names", "String", "%SystemRoot%\\Tools;C:\\Tools", "prepend", "literal", 0),
        ("named-directory", "ExpandString", "C:\\Tools", "prepend", "directory", 0),
        ("present", "ExpandString", "C:\\Tools;{directory}", "fail", "present", 0),
        ("present-variant", "String", "C:\\Tools;{upper}\\", "fail", "present", 0),
        ("present-by-name", "ExpandString", "%TEST_HOME%\\.local\\bin", "fail", "present", 0),
        ("present-forward-slashes", "ExpandString", "C:\\Tools;{slashes}", "fail", "present", 0),
        ("present-unc", "ExpandString", "C:\\Tools;{unc}", "fail", "present", 0),
        # Entries relative to the current drive depend on where a terminal starts, so the absolute one is added.
        ("root-relative", "ExpandString", "C:\\Tools;{root_relative}", "prepend", "added", 1),
        ("drive-relative", "ExpandString", "C:\\Tools;{drive_relative}", "prepend", "added", 1),
        # Command discovery skips these spellings, and uv adds the directory when its text is absent.
        ("soft-hyphen", "ExpandString", "C:\\Tools;{soft_hyphen}", "prepend", "added", 1),
        ("byte-order-mark", "String", "C:\\Tools;{byte_order_mark}", "prepend", "added", 1),
        # uv treats the directory as present when its text appears anywhere in the value.
        ("substring", "ExpandString", "{directory}2", "unchanged", "unchanged", 1),
        ("substring-plain-text", "String", "C:\\Tools;{directory}2", "unchanged", "unchanged", 1),
        ("quoted", "String", 'C:\\Tools;"{directory}"', "unchanged", "unchanged", 1),
        ("trailing-space", "ExpandString", "C:\\Tools;{directory} ", "unchanged", "unchanged", 1),
        ("uv-fails", "ExpandString", "C:\\Tools", "fail", "failed", 1),
        ("binary", "Binary", "", "prepend", "failed", 0),
        ("saved-as-plain-text", "ExpandString", "C:\\Tools", "plain", "failed", 1),
        ("other-entries-changed", "ExpandString", "%SystemRoot%\\Tools;C:\\Tools", "expand", "failed", 1),
        ("separator", "ExpandString", "C:\\Tools", "prepend", "separator", 0),
        # uv saves nothing when another installation saved the directory first.
        ("raced", "ExpandString", "C:\\Tools", "unchanged", "present", 1),
        # Saving the directory must not change which other command a user entry runs today.
        ("shadowed", "ExpandString", "C:\\Tools;{other_uv}", "prepend", "shadowed", 0),
        # PATHEXT names its extensions in any letter case.
        ("shadowed-lowercase", "ExpandString", "C:\\Tools;{other_uv}", "prepend", "shadowed", 0),
        # A machine entry comes before the saved directory, and this siteops is meant to replace another one.
        ("machine-entry", "ExpandString", "C:\\Tools", "prepend", "added", 1),
        # No uv runs today, but the directory holds a uv that this run refused to run.
        ("refused-uv", "ExpandString", "C:\\Tools", "prepend", "refused-uv", 0),
        ("other-siteops", "ExpandString", "C:\\Tools;{other_siteops}", "prepend", "added", 1),
    ],
)
def test_native_command_directory_is_saved_once_through_uv(tmp_path, case, kind, saved, uv_result, state, calls):
    home = tmp_path / {"named-directory": "a%TEST_HOME%b", "separator": "a;b"}.get(case, "home")
    directory = home / ".local" / "bin"
    directory.mkdir(parents=True)
    (directory / "siteops.exe").write_bytes(b"inert")
    (directory / "uv.exe").write_bytes(b"maintenance")
    for folder, name in ((tmp_path / "other-uv", "uv.exe"), (tmp_path / "other-siteops", "siteops.exe")):
        folder.mkdir()
        (folder / name).write_bytes(b"another command")
    # The administrative share names this folder through the server on this host.
    unc = PureWindowsPath(f"\\\\localhost\\{directory.drive[0]}$", *directory.parts[1:])
    if case == "present-unc" and not Path(unc, "siteops.exe").is_file():
        pytest.skip("This host offers no administrative share for a UNC spelling of the folder.")
    wrapper = tmp_path / "save-path.ps1"
    wrapper.write_text(
        _functions(
            "Test-QualifiedPath", "Get-SearchedFolder", "Get-FileIdentity", "Test-SameDirectory",
            "Get-CommandExtensions", "Get-CommandFileNames", "Find-SavedCommand", "Find-ShadowedCommand", "Save-CommandDirectory",
        )
        + _PATH_STUBS
        + _SHOW_TEXT
        + "$script:RefusedMaintenanceUv = [bool]$env:TEST_REFUSED_UV\n"
        + "$state = Save-CommandDirectory $env:TEST_UV $env:TEST_DIRECTORY\n"
        + "\"SHADOWED=$($script:ShadowedCommand.Name)\"\n"
        + "\"STATE=$state CALLS=$script:uvCalls\"\n"
        + "\"KIND=$script:userKind\"\n"
        + "\"USER=$(Show-Text $script:userPath)\"\n",
        encoding="utf-8",
    )
    user_path = saved.format(
        directory=directory, upper=str(directory).upper(), other=tmp_path / "other",
        slashes=directory.as_posix(), root_relative=str(directory)[len(directory.drive):],
        drive_relative=directory.drive + str(directory.relative_to(tmp_path)) if case == "drive-relative" else "",
        soft_hyphen=directory.parent / "b\u00adin", byte_order_mark=directory.parent / "b\ufeffin", unc=unc,
        other_siteops=tmp_path / "other-siteops", other_uv=tmp_path / "other-uv",
    )
    result = _run(
        wrapper, tmp_path, TEST_UV="C:\\uv\\uv.exe", TEST_DIRECTORY=directory, TEST_HOME=home,
        TEST_USER_PATH=user_path, TEST_USER_KIND=kind, TEST_UV_RESULT=uv_result,
        TEST_MACHINE_PATH=tmp_path / "other-uv" if case == "machine-entry" else "",
        TEST_RACE="1" if case == "raced" else "", TEST_REFUSED_UV="1" if case == "refused-uv" else "",
        **({"PATHEXT": ".com;.exe;.bat;.cmd"} if case == "shadowed-lowercase" else {}),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"STATE={state} CALLS={calls}\n" in result.stdout
    if state == "shadowed":
        assert "SHADOWED=uv\n" in result.stdout
    if state == "added":
        expected = f"{directory};{user_path}" if user_path else str(directory)
        assert f"KIND=ExpandString\nUSER={_shown(expected)}\n" in result.stdout
    elif state == "unchanged" or not calls:
        assert f"KIND={kind}\nUSER={_shown(user_path)}\n" in result.stdout


# Each spelling names the command directory σbin. Its sibling ςbin holds another siteops.exe. Final sigma and
# sigma differ in NTFS names, although the ordinal comparison of .NET 10 treats them as one letter in two cases.
# Each spelling lists what Windows PowerShell and PowerShell 7.6 or earlier find through it.
_SEARCHED_SPELLINGS = {
    "exact": ("{directory}", "ours"),
    "letter-case": ("{upper}", "ours"),
    "trailing-separator": ("{directory}\\", "ours"),
    "forward-slashes": ("{slashes}", "ours"),
    "leading-space": (" {directory}", "ours"),
    "trailing-dot": ("{directory}.", "ours"),
    "dot-segment": ("{directory}\\.", "ours"),
    "parent-segment": ("{directory}\\..\\\u03c3bin", "ours"),
    "doubled-separator": ("{parent}\\\\\u03c3bin", "ours"),
    "quoted": ('"{directory}"', "none"),
    "trailing-space": ("{directory} ", "none"),
    "soft-hyphen": ("{parent}\\\u03c3b\u00adin", "none"),
    "byte-order-mark": ("{parent}\\\u03c3b\ufeffin", "none"),
    "final-sigma": ("{parent}\\\u03c2bin", "other"),
}
# PowerShell 7.7 and later also ignore white space after an entry, so they find these commands instead.
_SEARCHED_FROM_7_7 = {"trailing-space": "ours"}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_counted_command_directory_is_one_discovery_searches(tmp_path, shell):
    program = _shell(shell)
    directory = tmp_path / "home" / ".local" / "\u03c3bin"
    directory.mkdir(parents=True)
    # Discovery only reads the command. Nothing runs it.
    (directory / "siteops.exe").write_text("ours", encoding="ascii")
    (directory.parent / "\u03c2bin").mkdir()
    (directory.parent / "\u03c2bin" / "siteops.exe").write_text("other", encoding="ascii")
    entries = {
        name: spelling.format(
            directory=directory,
            upper=str(directory).upper(),
            slashes=directory.as_posix(),
            parent=directory.parent,
        )
        for name, (spelling, _) in _SEARCHED_SPELLINGS.items()
    }
    wrapper = tmp_path / "discovery.ps1"
    wrapper.write_text(
        _functions(
            "Test-QualifiedPath",
            "Get-SearchedFolder",
            "Get-FileIdentity",
            "Test-SameDirectory",
            "Get-CommandExtensions",
            "Get-CommandFileNames",
            "Find-SavedCommand",
            "Find-ShadowedCommand",
            "Save-CommandDirectory",
        )
        + _PATH_STUBS
        + r"""
"$($PSVersionTable.PSVersion.Major).$($PSVersionTable.PSVersion.Minor)"
$entries = $env:TEST_ENTRIES | ConvertFrom-Json
foreach ($name in $entries.PSObject.Properties.Name) {
    $script:userPath = $entries.$name
    $script:userKind = 'String'
    $script:uvCalls = 0
    $state = Save-CommandDirectory $env:TEST_UV $env:TEST_DIRECTORY
    $env:PATH = $entries.$name
    $command = Get-Command 'siteops.exe' -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    $found = if ($command) { [IO.File]::ReadAllText($command.Source) } else { 'none' }
    "$name=$state $script:uvCalls $found"
}
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        program=program,
        TEST_ENTRIES=json.dumps(entries),
        TEST_DIRECTORY=directory,
        TEST_UV="C:\\uv\\uv.exe",
        TEST_UV_RESULT="unchanged",
        TEST_MACHINE_PATH="",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    version, *lines = result.stdout.splitlines()
    # The command that discovery finds depends on the release of this shell.
    later = _SEARCHED_FROM_7_7 if tuple(map(int, version.split("."))) >= (7, 7) else {}
    expected = {}
    for name, (_, found) in _SEARCHED_SPELLINGS.items():
        # The saver counts an entry, and asks uv for nothing, exactly when every PowerShell release finds this
        # command through it.
        counted = found == _SEARCHED_FROM_7_7.get(name, found) == "ours"
        expected[name] = ("present 0 " if counted else "unchanged 1 ") + later.get(name, found)
    assert dict(line.split("=", 1) for line in lines) == expected


@pytest.mark.parametrize(
    ("state", "reason", "uv_step"),
    [
        ("literal", "Your user PATH is unchanged because it is saved as plain text that contains %", False),
        ("directory", "Your user PATH is unchanged because the command directory contains %", False),
        ("unchanged", "Your user PATH is unchanged because uv found the directory text inside another entry", False),
        ("separator", "Your user PATH is unchanged because the command directory contains ;", False),
        ("refused-uv", "Your user PATH is unchanged because saving the command directory would make ", False),
        ("shadowed", "Your user PATH is unchanged because adding ", False),
        ("shadowed-unknown", "Your user PATH is unchanged because adding ", False),
        ("failed", "Your user PATH could not be updated.", True),
        ("kept", "Your saved PATH is unchanged.", True),
        # A refused maintenance uv also keeps the steps for adding the directory yourself from being printed.
        ("kept-refused", "Your saved PATH is unchanged.", False),
        ("failed-refused", "Your user PATH could not be updated.", False),
        # -NoModifyPath and a failed or unchecked save skip the checks that saving makes, so the report checks the
        # directory itself: a ; splits it, and uv would save a % to expand.
        ("kept-semicolon", "Your saved PATH is unchanged.", False),
        ("failed-semicolon", "Your user PATH could not be updated.", False),
        ("unchecked-semicolon", "Your user PATH could not be checked.", False),
        ("kept-percent", "Your saved PATH is unchanged.", False),
        # A directory named for another line's opening words changes no advice, since the skill reads each line by
        # its own opening words.
        ("kept-collision", "Your saved PATH is unchanged.", True),
        ("refused-uv-collision", "Your user PATH is unchanged because saving the command directory would make ", False),
    ],
)
def test_native_unchanged_user_path_names_the_reason_and_safe_steps(tmp_path, state, reason, uv_step):
    source = SCRIPT.read_text(encoding="utf-8")
    block = re.search(
        r"(?ms)^    \$pathState = if \(\$NoModifyPath\).*?(?=^    \$earlier = \$null)", source,
    )
    assert block, "The production PATH report is missing."
    wrapper = tmp_path / "report.ps1"
    wrapper.write_text(
        _functions("Write-PathSteps")
        + _PATH_STUBS
        + "function Save-CommandDirectory([string]$Uv, [string]$Directory) {\n"
        + "    $script:ShadowedCommand = [pscustomobject]@{\n"
        + "        Name = 'uv'; Path = 'C:\\Other\\uv.exe'; Unknown = $env:TEST_STATE -ceq 'shadowed-unknown' }\n"
        + "    return $env:TEST_STATE -replace '-(unknown|refused|semicolon|percent|collision)$', ''\n}\n"
        + "$NoModifyPath = $env:TEST_STATE -clike 'kept*'\n"
        + "$script:RefusedMaintenanceUv = $env:TEST_STATE -cin @(\n"
        + "    'refused-uv', 'kept-refused', 'failed-refused', 'refused-uv-collision')\n"
        + "$uv = $env:TEST_UV\n$commandDirectory = $env:TEST_DIRECTORY\n"
        + "$expectedCommand = Join-Path $commandDirectory 'siteops.exe'\n"
        + block.group(),
        encoding="utf-8",
    )
    directory = tmp_path / {
        "kept-semicolon": "semi;bin", "failed-semicolon": "semi;bin", "unchecked-semicolon": "semi;bin",
        "kept-percent": "a%TEMP%b", "kept-collision": REFUSAL,
        "refused-uv-collision": "Saved the command directory to your user PATH",
    }.get(state, "bin")
    result = _run(wrapper, tmp_path, TEST_STATE=state, TEST_UV="C:\\uv\\uv.exe", TEST_DIRECTORY=directory)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [line.removeprefix("STAGE ") for line in result.stdout.splitlines()]
    assert lines[0].startswith(reason)
    exact = f"To run siteops, use its full path, for example: & '{directory / 'siteops.exe'}' --version"
    # Every state that prints the full path keeps Copilot on it, and every other state shows its own steps.
    refused = state in {"separator", "refused-uv", "refused-uv-collision"} or state.endswith(("-refused", "-semicolon"))
    assert path_advice(lines) == ([REFUSAL] if refused or state.startswith("shadowed") else ["Your saved PATH"])
    if state.endswith("-semicolon"):
        assert lines[1:] == ["The command directory contains ;, which separates PATH entries.", exact]
        return
    if state == "separator":
        # A directory that contains ; cannot be a PATH entry, so the only step runs siteops by its full path.
        assert lines[1:] == [exact]
        return
    if state.startswith("refused-uv"):
        # New terminals would run the uv that this run refused, so siteops runs by its full path.
        assert lines == [
            f"Your user PATH is unchanged because saving the command directory would make {directory / 'uv.exe'}, "
            "which this installation did not run, the uv in new terminals. Inspect or remove that file, then run the "
            "bootstrap again.",
            exact,
        ]
        return
    if state.endswith("-refused"):
        assert lines[1:] == [
            f"Adding the command directory to PATH would make {directory / 'uv.exe'}, which this installation "
            "did not run, the uv in new terminals. Inspect or remove that file before you add the directory.",
            exact,
        ]
        return
    if state.startswith("shadowed"):
        # Saving the directory would, or could, change which uv runs, so the line says which.
        change = "could" if state == "shadowed-unknown" else "would"
        assert lines[0] == (
            f"Your user PATH is unchanged because adding {directory} {change} change which uv runs. "
            "Today C:\\Other\\uv.exe runs."
        )
        # Adding the directory to this session would change which uv runs here, so siteops runs by its full path,
        # and new terminals keep today's uv when the directory follows its entry.
        assert lines[1:] == [
            exact,
            "For new terminals, add the directory to the end of your user PATH (after C:\\Other) yourself, for example "
            "in Edit environment variables for your account.",
        ]
        return
    assert lines[1] == f"To use siteops in this terminal, run: $env:Path = '{directory};' + $env:Path"
    assert ("tool update-shell" in lines[2]) is uv_step
    assert len(lines) == 3


# Each case names the registry read that fails, the -NoModifyPath choice, the saved user PATH and the lines after
# the command directory. STEPS stands for the two printed PATH commands, and OTHER for the other siteops.exe.
_ADVISORY_CASES = {
    "saved": ("", False, "other", ["Saved the command directory to your user PATH."]),
    "kept": (
        "",
        True,
        "other",
        ["Your saved PATH is unchanged.", "STEPS", "Warning: new terminals run OTHER"],
    ),
    "saved-path-read": (
        "saved",
        False,
        "other",
        [
            "Your user PATH could not be checked.",
            "STEPS",
            "Your saved PATH could not be checked for another siteops",
        ],
    ),
    "kept-saved-path-read": (
        "saved",
        True,
        "other",
        [
            "Your saved PATH is unchanged.",
            "STEPS",
            "Your saved PATH could not be checked for another siteops",
        ],
    ),
    "raw-read-before-uv": (
        "raw-before",
        False,
        "other",
        ["Your user PATH could not be checked.", "STEPS", "Warning: new terminals run OTHER"],
    ),
    "raw-read-after-uv": (
        "raw-after",
        False,
        "other",
        ["Your user PATH could not be checked.", "STEPS"],
    ),
}
# When the file identity helper cannot be compiled or used, only the exact command directory text counts as this
# installation, and no other command can be told apart from it.
_BLOCKED_CASES = {
    "saved": ("", False, "other", ["Saved the command directory to your user PATH."]),
    "present": ("", False, "ours", ["Your user PATH already includes the command directory."]),
    "kept": ("", True, "other", ["Your saved PATH is unchanged.", "STEPS"]),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("compiler", ["available", "blocked", "mismatched"])
def test_native_path_steps_report_failures_and_continue(tmp_path, shell, compiler):
    program = _shell(shell)
    cases = _ADVISORY_CASES if compiler == "available" else _BLOCKED_CASES
    directory = tmp_path / "bin"
    other = tmp_path / "other"
    for folder in (directory, other):
        folder.mkdir()
        (folder / "siteops.exe").write_bytes(folder.name.encode("ascii"))
    source = SCRIPT.read_text(encoding="utf-8")
    block = re.search(
        r"(?ms)^    Stage \"Command directory: \$commandDirectory\.\"\n.*?"
        r"^    Stage \"To remove Site Ops, run: \$\(Get-RemovalCommand \$uv\)\"\n",
        source.replace("\r\n", "\n"),
    )
    assert block, "The production PATH report is missing."
    wrapper = tmp_path / "advisory.ps1"
    wrapper.write_text(
        _functions(
            "Test-QualifiedPath",
            "Get-SearchedFolder",
            "Get-FileIdentity",
            "Test-SameDirectory",
            "Get-CommandExtensions",
            "Get-CommandFileNames",
            "Find-SavedCommand",
            "Find-ShadowedCommand",
            "Save-CommandDirectory",
            "Find-EarlierSiteOps",
            "Write-PathSteps",
        )
        + r"""
function Stage([string]$message) { Write-Host "STAGE $message" }
$data = 'C:\data'
function Denied { throw [Security.SecurityException]::new('Registry read is denied.') }
function Read-SavedPath([string]$Scope) {
    if ($case.fault -ceq 'saved') { Denied }
    if ($Scope -ceq 'Machine') { return '' }
    return $script:userPath
}
function Read-RawUserPath() {
    $script:rawReads++
    if (($case.fault -ceq 'raw-before' -and $script:rawReads -eq 1) -or
        ($case.fault -ceq 'raw-after' -and $script:rawReads -eq 2)) { Denied }
    return @{ Kind = 'ExpandString'; Value = $script:userPath }
}
# uv prepends the command directory to the saved user PATH.
function Invoke-Uv([string]$Executable, [string[]]$Arguments) {
    $script:userPath = $commandDirectory + ';' + $script:userPath
}
if ($env:TEST_COMPILER -ceq 'blocked') {
    function Add-Type { throw 'Compiling is blocked on this host.' }
} elseif ($env:TEST_COMPILER -ceq 'mismatched') {
    # An earlier helper with the same name in this session has no Of method.
    Add-Type -TypeDefinition 'public static class SiteOpsFileIdentity { }'
}
$uv = 'C:\uv\uv.exe'
$toolDirectory = 'C:\uv\tools'
$commandDirectory = $env:TEST_DIRECTORY
foreach ($case in ($env:TEST_CASES | ConvertFrom-Json)) {
    Write-Host "CASE $($case.name)"
    $NoModifyPath = $case.kept
    $script:userPath = if ($case.user -ceq 'ours') { $commandDirectory } else { $env:TEST_OTHER }
    $script:rawReads = 0
"""
        + block.group()
        + """
    Write-Host 'CONTINUED'
}
""",
        encoding="utf-8",
    )
    tests = [
        {"name": name, "fault": fault, "kept": kept, "user": user}
        for name, (fault, kept, user, _) in cases.items()
    ]
    result = _run(
        wrapper,
        tmp_path,
        program=program,
        TEST_CASES=json.dumps(tests),
        TEST_DIRECTORY=directory,
        TEST_OTHER=other,
        TEST_COMPILER=compiler,
        PATHEXT=".COM;.EXE;.BAT;.CMD",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reported = {}
    for line in result.stdout.splitlines():
        if line.startswith("CASE "):
            name = line.removeprefix("CASE ")
            reported[name] = []
        elif line.startswith("STAGE ") and not line.startswith("STAGE Command directory:"):
            reported[name].append(line.removeprefix("STAGE "))
        elif line == "CONTINUED":
            reported[name].append(line)
    steps = (
        "To use siteops in this terminal, run: ",
        "For new terminals, add the directory to your user PATH",
    )
    removal = _removal_command("C:\\uv\\uv.exe", "C:\\uv\\tools", directory)
    outcome = [
        "Retained files: install-downloads, engine-references, bundles and tools in C:\\data, reused by the next run.",
        f"To remove Site Ops, run: {removal}",
        "CONTINUED",
    ]
    for name, (_, _, _, expected) in cases.items():
        lines = reported[name]
        assert lines[-3:] == outcome, name
        prefixes = []
        for line in expected:
            if line == "STEPS":
                prefixes += steps
            else:
                prefixes.append(line.replace("OTHER", str(other / "siteops.exe")))
        assert len(lines) == len(prefixes) + 3, (name, lines)
        assert all(line.startswith(prefix) for line, prefix in zip(lines, prefixes)), (name, lines)


_EARLIER_CASES = {
    "machine-first": ("{machine}", "{ours};{later}", {"machine": "siteops.exe"}, "machine"),
    "user-before": ("", "{before};{ours}", {"before": "siteops.cmd"}, "before"),
    "ours-first": ("", "{ours};{later}", {"later": "siteops.exe"}, None),
    "ours-in-machine": (
        "{ours};{machine}",
        "{before}",
        {"machine": "siteops.exe", "before": "siteops.exe"},
        None,
    ),
    "absent": ("", "{later}", {"later": "siteops.exe"}, "later"),
    "relative": (".;{ours}", "", {".": "siteops.exe"}, None),
    "directory": ("{before};{ours}", "", {"before": "siteops.exe/"}, None),
    # A new terminal on this drive runs this installation through the entry relative to the drive root.
    "ours-root-relative": ("", "{ours_root_relative};{later}", {"later": "siteops.exe"}, None),
    "ours-trailing-dot": ("", "{ours}.;{later}", {"later": "siteops.exe"}, None),
    # Discovery skips a quoted entry, so a later command runs instead of this installation.
    "ours-quoted": ("", '"{ours}";{later}', {"later": "siteops.exe"}, "later"),
    "ours-quoted-only": ("", '"{ours}"', {}, None),
    # For the same reason, another installation behind a quoted entry never runs first.
    "before-quoted": ("", '"{before}";{ours}', {"before": "siteops.cmd"}, None),
    "machine-quoted": ('"{machine}"', "{ours}", {"machine": "siteops.exe"}, None),
    # Windows PowerShell and PowerShell 7.6 or earlier skip an entry with white space after it, so a later command
    # runs there.
    "ours-trailing-space": ("", "{ours} ;{later}", {"later": "siteops.exe"}, "later"),
    # PowerShell 7.7 and later search that entry, so another installation in it runs first there.
    "before-trailing-space": ("", "{before} ;{ours}", {"before": "siteops.cmd"}, "before"),
    # Those releases run this installation first, and earlier releases find no siteops.
    "trailing-space-ours-first": ("", "{ours} ;{later} ", {"later": "siteops.exe"}, None),
    # Discovery ignores spaces before an entry, so that installation runs first.
    "before-leading-space": ("", " {before};{ours}", {"before": "siteops.cmd"}, "before"),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_earlier_siteops_follows_new_terminal_order(tmp_path, shell):
    program = _shell(shell)
    cases, expected = [], {}
    for case, (machine, user, files, found) in _EARLIER_CASES.items():
        folders = {name: tmp_path / case / name for name in ("machine", "before", "ours", "later")}
        # A relative entry names the folder where the wrapper runs.
        folders["."] = tmp_path
        for folder in folders.values():
            folder.mkdir(parents=True, exist_ok=True)
        (folders["ours"] / "siteops.exe").write_bytes(b"selected")
        for name, filename in files.items():
            target = folders[name] / filename.rstrip("/")
            if filename.endswith("/"):
                target.mkdir()
            else:
                target.write_bytes(b"other")
        values = {key: str(value) for key, value in folders.items() if key != "."}
        values["ours_root_relative"] = values["ours"][len(folders["ours"].drive) :]
        cases.append(
            {
                "name": case,
                "directory": values["ours"],
                "machine": machine.format(**values),
                "user": user.format(**values),
            }
        )
        expected[case] = "" if found is None else str(folders[found] / files[found])
    wrapper = tmp_path / "earlier.ps1"
    wrapper.write_text(
        _functions("Get-SearchedFolder", "Get-FileIdentity", "Get-CommandExtensions", "Get-CommandFileNames", "Find-SavedCommand",
                   "Find-EarlierSiteOps")
        + _PATH_STUBS
        + r"""
foreach ($case in ($env:TEST_CASES | ConvertFrom-Json)) {
    $env:TEST_MACHINE_PATH = $case.machine
    $script:userPath = $case.user
    $found = Find-EarlierSiteOps $case.directory
    $case.name + '=' + $found
}
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        program=program,
        TEST_CASES=json.dumps(cases),
        TEST_UV="unused",
        PATHEXT=".COM;.EXE;.BAT;.CMD",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == expected


# Each case lists the machine and user entries, the files in each folder beyond the command directory's own, PATHEXT,
# and the command that saving the directory would change with the file that runs it today. The command directory
# holds uv.exe and siteops.exe.
_STANDARD_EXTENSIONS = ".COM;.EXE;.BAT;.CMD"
_SHADOW_CASES = {
    # A user entry provides uv today.
    "name": ("", "{user}", {"user": ["uv.exe"]}, _STANDARD_EXTENSIONS, ("uv", "uv.exe")),
    # uv still runs uv.cmd from a machine entry, which stays first, but uv.exe runs from a user entry today.
    "whole-file-name": (
        "{machine}", "{user}", {"machine": ["uv.cmd"], "user": ["uv.exe"]}, _STANDARD_EXTENSIONS, ("uv.exe", "uv.exe"),
    ),
    # uv.exe finds uv.exe.ps1 when no folder before it holds uv.exe.
    "added-extension": ("", "{user}", {"user": ["uv.exe.ps1"]}, _STANDARD_EXTENSIONS, ("uv.exe", "uv.exe.ps1")),
    # A whole file name is found whatever PATHEXT names.
    "outside-pathext": ("", "{user}", {"user": ["uv.exe"]}, ".CMD", ("uv.exe", "uv.exe")),
    # uv finds a file without an extension after every extension.
    "bare-name": ("", "{user}", {"user": ["uv"]}, _STANDARD_EXTENSIONS, ("uv", "uv")),
    # Any file in the command directory is found by its whole file name.
    "any-extension": (
        "", "{user}", {"ours": ["notes.txt"], "user": ["notes.txt"]}, _STANDARD_EXTENSIONS, ("notes.txt", "notes.txt"),
    ),
    # A user entry provides only other commands.
    "other-commands": ("", "{user}", {"user": ["uvx.exe", "uv.txt"]}, _STANDARD_EXTENSIONS, None),
    # A machine entry provides both, and it stays first.
    "machine": ("{machine}", "{user}", {"machine": ["uv.exe"], "user": ["uv.exe"]}, _STANDARD_EXTENSIONS, None),
    # Another spelling of the command directory provides the same files.
    "same-files": ("", "{ours}\\", {}, _STANDARD_EXTENSIONS, None),
    # New terminals are meant to run this siteops, by either name.
    "siteops": (
        "{machine}", "{user}", {"machine": ["siteops.cmd"], "user": ["siteops.exe"]}, _STANDARD_EXTENSIONS, None,
    ),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_shadowed_command_is_found_by_name_and_whole_file_name(tmp_path, shell):
    # Each case also asks the shell's own command discovery which file each name finds before and after the
    # directory is saved, so the guard follows what new terminals run.
    program = _shell(shell)
    cases, expected = [], {}
    for case, (machine, user, files, extensions, shadowed) in _SHADOW_CASES.items():
        folders = {name: tmp_path / case / name for name in ("ours", "machine", "user")}
        for folder in folders.values():
            folder.mkdir(parents=True)
        for filename in ("uv.exe", "siteops.exe"):
            (folders["ours"] / filename).write_bytes(b"ours " + filename.encode("ascii"))
        for name, filenames in files.items():
            for filename in filenames:
                (folders[name] / filename).write_bytes(name.encode("ascii") + b" " + filename.encode("ascii"))
        values = {name: str(folder) for name, folder in folders.items()}
        cases.append({
            "name": case, "directory": values["ours"], "machine": machine.format(**values),
            "user": user.format(**values), "extensions": extensions,
        })
        found = "" if shadowed is None else f"{shadowed[0]}|{folders['user'] / shadowed[1]}"
        expected[case] = f"{found}#{found}"
    wrapper = tmp_path / "shadowed.ps1"
    wrapper.write_text(
        _functions("Get-SearchedFolder", "Get-FileIdentity", "Get-CommandExtensions", "Get-CommandFileNames",
                   "Find-SavedCommand", "Find-ShadowedCommand")
        + _PATH_STUBS
        + r"""
function Find-NativeCommand([string]$Name, [string[]]$Folders) {
    $env:PATH = @($Folders | Where-Object { $_ }) -join ';'
    $command = Get-Command -Name $Name -CommandType Application, ExternalScript -ErrorAction Ignore |
        Select-Object -First 1
    if ($command) { return [IO.Path]::GetFullPath($command.Source) }
}
$path = $env:PATH
foreach ($case in ($env:TEST_CASES | ConvertFrom-Json)) {
    $env:PATHEXT = $case.extensions
    $env:TEST_MACHINE_PATH = $case.machine
    $script:userPath = $case.user
    $found = Find-ShadowedCommand $case.directory
    $native = ''
    $names = Get-ChildItem -LiteralPath $case.directory -File | ForEach-Object { $_.BaseName; $_.Name } |
        Sort-Object -Unique
    foreach ($name in $names) {
        $before = Find-NativeCommand $name @($case.machine, $case.user)
        $after = Find-NativeCommand $name @($case.machine, $case.directory, $case.user)
        if ($before -and $before -cne $after -and [IO.Path]::GetFileNameWithoutExtension($after) -cne 'siteops') {
            $native = $name + '|' + $before
            break
        }
    }
    $env:PATH = $path
    $case.name + '=' + $(if ($found) { $found.Name + '|' + $found.Path }) + '#' + $native
}
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, program=program, TEST_CASES=json.dumps(cases), TEST_UV="unused")
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == expected


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_shadowed_command_counts_an_unknown_identity(tmp_path, shell):
    # Windows does not report the identity of one of the two uv.exe files, so saving the directory could replace the
    # one that runs today, and the PATH stays unchanged.
    program = _shell(shell)
    cases, expected = [], {}
    for case in ("ours", "found", "both", "none"):
        folders = {name: tmp_path / case / name for name in ("ours", "user")}
        for name, folder in folders.items():
            folder.mkdir(parents=True)
            (folder / "uv.exe").write_bytes(name.encode("ascii"))
        values = {name: str(folder) for name, folder in folders.items()}
        cases.append({"name": case, "directory": values["ours"], "user": values["user"], "unknown": case})
        expected[case] = f"uv|{folders['user'] / 'uv.exe'}|{case != 'none'}"
    wrapper = tmp_path / "unknown-shadowed.ps1"
    wrapper.write_text(
        _functions("Get-SearchedFolder", "Get-FileIdentity", "Get-CommandExtensions", "Get-CommandFileNames", "Find-SavedCommand",
                   "Find-ShadowedCommand")
        + _PATH_STUBS
        + r"""
${function:Get-KnownFileIdentity} = ${function:Get-FileIdentity}
function Get-FileIdentity([string]$Path) {
    $ours = $Path.StartsWith($case.directory + '\', [StringComparison]::OrdinalIgnoreCase)
    if ($case.unknown -ceq 'both' -or ($case.unknown -ceq 'ours' -and $ours) -or ($case.unknown -ceq 'found' -and -not $ours)) {
        return ''
    }
    return Get-KnownFileIdentity $Path
}
$env:TEST_MACHINE_PATH = ''
foreach ($case in ($env:TEST_CASES | ConvertFrom-Json)) {
    $script:userPath = $case.user
    $found = Find-ShadowedCommand $case.directory
    $case.name + '=' + $(if ($found) { $found.Name + '|' + $found.Path + '|' + $found.Unknown })
}
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper, tmp_path, program=program, TEST_CASES=json.dumps(cases), TEST_UV="unused",
        PATHEXT=".COM;.EXE;.BAT;.CMD",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == expected


# Each case lists the saved user PATH and which file identity Windows does not report.
_UNKNOWN_IDENTITIES = {
    "installed-unknown": ("{ours}", "installed", None),
    "found-unknown": ("{ours}", "found", None),
    "other-installed-unknown": ("{other};{ours}", "installed", None),
    "other-found-unknown": ("{other};{ours}", "found", None),
    "other-known": ("{other};{ours}", "", "other"),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_earlier_siteops_needs_both_identities(tmp_path, shell):
    program = _shell(shell)
    cases, expected = [], {}
    for case, (user, unknown, found) in _UNKNOWN_IDENTITIES.items():
        folders = {name: tmp_path / case / name for name in ("ours", "other")}
        for name, folder in folders.items():
            folder.mkdir(parents=True)
            (folder / "siteops.exe").write_bytes(name.encode("ascii"))
        values = {name: str(folder) for name, folder in folders.items()}
        cases.append(
            {
                "name": case,
                "directory": values["ours"],
                "user": user.format(**values),
                "unknown": unknown,
            }
        )
        expected[case] = "" if found is None else str(folders[found] / "siteops.exe")
    wrapper = tmp_path / "unknown.ps1"
    wrapper.write_text(
        _functions("Get-SearchedFolder", "Get-FileIdentity", "Get-CommandExtensions", "Get-CommandFileNames", "Find-SavedCommand",
                   "Find-EarlierSiteOps")
        + _PATH_STUBS
        + r"""
${function:Get-KnownFileIdentity} = ${function:Get-FileIdentity}
function Get-FileIdentity([string]$Path) {
    $script:identities++
    # The search identifies the installed command before any command it finds.
    $installed = $script:identities -eq 1
    if (($case.unknown -ceq 'installed' -and $installed) -or ($case.unknown -ceq 'found' -and -not $installed)) {
        return ''
    }
    return Get-KnownFileIdentity $Path
}
$env:TEST_MACHINE_PATH = ''
foreach ($case in ($env:TEST_CASES | ConvertFrom-Json)) {
    $script:userPath = $case.user
    $script:identities = 0
    $found = Find-EarlierSiteOps $case.directory
    $case.name + '=' + $found
}
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        program=program,
        TEST_CASES=json.dumps(cases),
        TEST_UV="unused",
        PATHEXT=".COM;.EXE;.BAT;.CMD",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Only a different installation with a known identity is named.
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == expected


# Each case lists the saved user PATH and the files beyond this installation's siteops.exe.
_SCRIPT_CASES = {
    "script-before": ("{before};{ours}", {"before": ["siteops.ps1"]}),
    "script-before-command": ("{before};{ours}", {"before": ["siteops.cmd", "siteops.ps1"]}),
    "script-beside-ours": ("{ours}", {"ours": ["siteops.ps1"]}),
    "script-after": ("{ours};{later}", {"later": ["siteops.ps1"]}),
    "script-quoted": ('"{before}";{ours}', {"before": ["siteops.ps1"]}),
    "command-before": ("{before};{ours}", {"before": ["siteops.cmd"]}),
}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_earlier_siteops_script_follows_discovery(tmp_path, shell):
    program = _shell(shell)
    cases = []
    for case, (user, files) in _SCRIPT_CASES.items():
        folders = {name: tmp_path / case / name for name in ("before", "ours", "later")}
        for folder in folders.values():
            folder.mkdir(parents=True)
        (folders["ours"] / "siteops.exe").write_bytes(b"ours")
        for name, filenames in files.items():
            for filename in filenames:
                # Discovery only resolves the script. Nothing runs it.
                (folders[name] / filename).write_text("exit 1\n", encoding="ascii")
        values = {name: str(folder) for name, folder in folders.items()}
        cases.append({"name": case, "directory": values["ours"], "user": user.format(**values)})
    wrapper = tmp_path / "script.ps1"
    wrapper.write_text(
        _functions("Get-SearchedFolder", "Get-FileIdentity", "Get-CommandExtensions", "Get-CommandFileNames", "Find-SavedCommand",
                   "Find-EarlierSiteOps")
        + _PATH_STUBS
        + r"""
$env:TEST_MACHINE_PATH = ''
foreach ($case in ($env:TEST_CASES | ConvertFrom-Json)) {
    $script:userPath = $case.user
    $found = Find-EarlierSiteOps $case.directory
    $env:PATH = $case.user
    $runs = (Get-Command siteops -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    $case.name + '=' + $found + '|' + $runs
}
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper,
        tmp_path,
        program=program,
        TEST_CASES=json.dumps(cases),
        TEST_UV="unused",
        PATHEXT=".COM;.EXE;.BAT;.CMD",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reported = dict(line.split("=", 1) for line in result.stdout.splitlines())
    expected = {
        "script-before": "before\\siteops.ps1",
        "script-before-command": "before\\siteops.ps1",
        "script-beside-ours": "ours\\siteops.ps1",
        "script-after": "",
        "script-quoted": "",
        "command-before": "before\\siteops.cmd",
    }
    for case in _SCRIPT_CASES:
        found, runs = reported[case].split("|")
        ours = str(tmp_path / case / "ours" / "siteops.exe")
        # The warning names exactly the command a new terminal runs instead of this installation.
        assert found == ("" if runs == ours else runs), case
        assert found == (str(tmp_path / case / expected[case]) if expected[case] else ""), case


def test_native_saved_path_reader_matches_the_windows_environment(tmp_path):
    wrapper = tmp_path / "reader.ps1"
    wrapper.write_text(
        _functions("Read-SavedPath")
        + """
foreach ($scope in @('Machine', 'User')) {
    $expected = [Environment]::GetEnvironmentVariable('Path', $scope)
    if ($null -eq $expected) { $expected = '' }
    if ((Read-SavedPath $scope) -cne $expected) { throw "The $scope reader differs." }
}
'READER_MATCHES'
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "READER_MATCHES" in result.stdout


def test_native_raw_user_path_reader_keeps_names_unexpanded(tmp_path):
    import winreg

    output = tmp_path / "raw.json"
    wrapper = tmp_path / "raw-reader.ps1"
    wrapper.write_text(
        _functions("Read-RawPath", "Read-RawUserPath")
        + "$raw = Read-RawUserPath\n"
        + "$text = if ($null -eq $raw) { 'null' } else { $raw | ConvertTo-Json -Compress }\n"
        + "[IO.File]::WriteAllText($env:TEST_OUTPUT, $text, (New-Object Text.UTF8Encoding $false))\n",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_OUTPUT=output)
    assert result.returncode == 0, result.stdout + result.stderr
    kinds = {winreg.REG_SZ: "String", winreg.REG_EXPAND_SZ: "ExpandString"}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, kind = winreg.QueryValueEx(key, "Path")
    except FileNotFoundError:
        expected = {"Kind": "None", "Value": ""}
    else:
        expected = {"Kind": kinds[kind], "Value": value} if kind in kinds else None
    assert json.loads(output.read_text(encoding="utf-8")) == expected


@pytest.mark.parametrize(
    ("names", "kind", "expected"),
    [
        ("Path", "ExpandString", "KIND=ExpandString VALUE=%TEST_NAME%\\Tools;C:\\Tools"),
        ("PATH", "String", "KIND=String VALUE=%TEST_NAME%\\Tools;C:\\Tools"),
        ("Other", "String", "KIND=None VALUE="),
        ("Path", "MultiString", "NOT_TEXT"),
    ],
)
def test_native_raw_path_reader_asks_for_unexpanded_names(tmp_path, names, kind, expected):
    wrapper = tmp_path / "raw-path.ps1"
    wrapper.write_text(
        _functions("Read-RawPath")
        + r"""
$script:disposed = $false
$key = New-Object PSObject
$key | Add-Member ScriptMethod GetValueNames { , @($env:TEST_NAMES) }
$key | Add-Member ScriptMethod GetValueKind { param($name) [Microsoft.Win32.RegistryValueKind]$env:TEST_KIND }
$key | Add-Member ScriptMethod GetValue {
    param($name, $default, $options)
    $raw = '%TEST_NAME%\Tools;C:\Tools'
    # A registry key expands REG_EXPAND_SZ names unless the caller asks for the raw text.
    if ($options -ne [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames) {
        return [Environment]::ExpandEnvironmentVariables($raw)
    }
    return $raw
}
$key | Add-Member ScriptMethod Dispose { $script:disposed = $true }
$raw = Read-RawPath $key
if (-not $script:disposed) { throw 'The key stayed open.' }
if ($null -eq $raw) { 'NOT_TEXT' } else { "KIND=$($raw.Kind) VALUE=$($raw.Value)" }
""",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_NAMES=names, TEST_KIND=kind, TEST_NAME="C:\\Expanded")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == expected


_STEPS_CHECK = r"""
Invoke-Expression $env:TEST_SESSION
if ($env:Path.Split(';')[0] -cne $env:TEST_DIRECTORY) { throw 'The session command added another directory.' }
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput($env:TEST_SAVED, [ref]$null, [ref]$errors)
if ($errors) { throw 'The saved PATH command does not parse.' }
# It runs the admitted uv once, with the printed directory as UV_TOOL_BIN_DIR, which uv saves.
$calls = @($ast.FindAll({
    $args[0] -is [Management.Automation.Language.CommandAst] -and $args[0].InvocationOperator -eq 'Ampersand' -and
        $args[0].CommandElements[0] -is [Management.Automation.Language.StringConstantExpressionAst]
}, $true))
$words = @($calls | ForEach-Object { $_.CommandElements | ForEach-Object { $_.Value } })
if ($calls.Count -ne 1 -or ($words -join '|') -cne ($env:TEST_UV + '|tool|update-shell')) {
    throw 'The saved PATH command runs something else.'
}
$bin = @($ast.FindAll({
    $args[0] -is [Management.Automation.Language.AssignmentStatementAst] -and
        $args[0].Left.Extent.Text -ceq '$env:UV_TOOL_BIN_DIR' -and
        $args[0].Right.Expression -is [Management.Automation.Language.StringConstantExpressionAst]
}, $true))
if ($bin.Count -ne 1 -or $bin[0].Right.Expression.Value -cne $env:TEST_DIRECTORY) {
    throw 'The saved PATH command saves another directory.'
}
'STEPS_RUN'
"""


@pytest.mark.parametrize(("folder", "tool"), [
    ("it's bin", "o'tool"),
    # PowerShell also ends a single quoted string at U+2018 to U+201B.
    ("O\u2019Brien \u2018bin\u201b", "o\u201atool"),
])
def test_native_manual_path_steps_run_as_printed(tmp_path, folder, tool):
    directory = tmp_path / folder
    uv = tmp_path / tool / "uv.exe"
    printed = tmp_path / "steps.txt"
    wrapper = tmp_path / "steps.ps1"
    wrapper.write_text(
        _functions("Write-PathSteps")
        + _PATH_STUBS
        # Keep the printed text exact, whatever the console code page.
        + "function Stage([string]$message) {\n"
        + "    [IO.File]::AppendAllText($env:TEST_PRINTED, $message + \"`n\", (New-Object Text.UTF8Encoding $false))\n"
        + "}\n"
        + "Write-PathSteps $env:TEST_UV $env:TEST_DIRECTORY\n",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_UV=uv, TEST_DIRECTORY=directory, TEST_PRINTED=printed)
    assert result.returncode == 0, result.stdout + result.stderr
    session, saved = printed.read_text(encoding="utf-8").splitlines()
    session_prefix = "To use siteops in this terminal, run: "
    saved_prefix = "For new terminals, add the directory to your user PATH, for example with: "
    assert session.startswith(session_prefix) and saved.startswith(saved_prefix)
    check = tmp_path / "check.ps1"
    check.write_text(_STEPS_CHECK, encoding="utf-8")
    applied = _run(
        check, tmp_path, TEST_SESSION=session.removeprefix(session_prefix),
        TEST_SAVED=saved.removeprefix(saved_prefix), TEST_UV=uv, TEST_DIRECTORY=directory,
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "STEPS_RUN" in applied.stdout


def _gate_wrapper(tmp_path: Path) -> Path:
    wrapper = tmp_path / "gate.ps1"
    wrapper.write_text(
        _functions("Confirm-Selection")
        + _REPORTED_FAIL
        + """
$installerHelper = $env:TEST_HELPER
$archive = $env:TEST_ARCHIVE
$bundle = $env:TEST_BUNDLE
$bundleStaging = $env:TEST_BUNDLE_STAGING
$toolDirectory = $env:TEST_TOOLS
$commandDirectory = 'C:\\uv\\bin'
$toolHome = Join-Path $toolDirectory 'siteops'
$uv = 'C:\\uv\\uv.exe'
$download = $env:TEST_DOWNLOAD
$Repository = 'example/publisher'
$engineCommit = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
$engineRef = 'refs/heads/main'
# A Python that fails to start must not pass on an earlier command's exit code.
$global:LASTEXITCODE = 0
Confirm-Selection $env:TEST_PYTHON $env:TEST_TOOLS -Replace:($env:TEST_REPLACE -eq '1')
'GATE_PASSED'
""",
        encoding="utf-8",
    )
    return wrapper


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize(("code", "replace", "expected"), [
    pytest.param(0, False, None, id="same"),
    pytest.param(2, False, "Another Site Ops selection is installed. Use -Replace after review.", id="other"),
    pytest.param(2, True, None, id="other-replace"),
    pytest.param(4, False, "The Site Ops tool in {tools}\\siteops has Python startup files that its uv release does "
                 "not write. Review it, then run {removal} and run this command again.",
                 id="startup"),
    pytest.param(4, True, "The Site Ops tool in {tools}\\siteops has Python startup files that its uv release does "
                 "not write.", id="startup-replace"),
    pytest.param(5, True, "The Site Ops tool in {tools}\\siteops is incomplete. Close every running siteops command, "
                 "run {removal}, then run this command again.", id="incomplete-replace"),
    # Only a tool that a qualified uv built can be checked, so -Replace does not rebuild another.
    pytest.param(7, True, "The Site Ops tool in {tools}\\siteops was built by a uv release that this installer does "
                 "not recognize. Run {removal}, then run this command again.",
                 id="unrecognized-replace"),
    # An older helper refuses the selection operation, so it never reaches uv.
    pytest.param(1, True, "The bundle or installed payload failed validation.", id="older-helper-replace"),
    pytest.param("text", True, "Refused by the helper.", id="helper-refusal"),
    # Both editions stop on an interpreter that cannot start, so the gate never passes on an older exit code.
    pytest.param("launch", False, "", id="launch-failure"),
])
def test_windows_selection_gate_reads_the_tool_before_any_download(tmp_path, shell, code, replace, expected):
    program = _shell(shell)
    helper = tmp_path / "helper.py"
    helper.write_text(
        "import json, os, sys\n"
        "open(os.environ['TEST_RECORD'], 'w').write(json.dumps(sys.argv[1:]))\n"
        "print('HELPER_STDOUT')\n"
        + ("sys.stderr.write('Refused by the helper.\\n'); raise SystemExit(1)\n" if code == "text" else "")
        + f"raise SystemExit({0 if code in ('launch', 'text') else code})\n",
        encoding="utf-8",
    )
    python = tmp_path / "missing" / "python.exe" if code == "launch" else Path(sys.executable)
    record = tmp_path / "record.json"
    result = _run(
        _gate_wrapper(tmp_path), tmp_path, program=program, TEST_HELPER=helper, TEST_PYTHON=python,
        TEST_TOOLS=tmp_path / "tools", TEST_ARCHIVE=tmp_path / "siteops-install.zip",
        TEST_BUNDLE=tmp_path / "bundle", TEST_RECORD=record, TEST_REPLACE="1" if replace else "",
        TEST_DOWNLOAD=tmp_path / "run", TEST_BUNDLE_STAGING=tmp_path / "bundle-staging-run",
    )
    assert "HELPER_STDOUT" not in result.stdout + result.stderr
    if expected:
        removal = _removal_command("C:\\uv\\uv.exe", tmp_path / "tools", "C:\\uv\\bin")
        expected = expected.format(tools=tmp_path / "tools", removal=removal)
    if expected is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "GATE_PASSED" in result.stdout
    elif code == "launch":
        assert result.returncode != 0 and "GATE_PASSED" not in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"FAIL: {expected}" in result.stdout
        assert "GATE_PASSED" not in result.stdout
    if code != "launch":
        assert json.loads(record.read_text(encoding="utf-8")) == [
            "selection", str(tmp_path / "siteops-install.zip"), str(tmp_path / "bundle"),
            "example/publisher", "a" * 40, "refs/heads/main", str(tmp_path / "tools"),
            str(tmp_path / "bundle-staging-run"),
        ]


def test_windows_move_is_upward_to_the_table_patch_only(tmp_path):
    source = SCRIPT.read_text(encoding="utf-8")
    lines = [line for line in source.splitlines() if line.startswith(("    $target = if ($bound)", "    $moving = "))]
    assert len(lines) == 2
    wrapper = tmp_path / "upward.ps1"
    wrapper.write_text(
        _functions("Get-RuntimePatch")
        + """
foreach ($version in $env:TEST_VERSIONS.Split(',')) {
    $bound = [pscustomobject]@{ Version = $version; Minor = ($version.Split('.')[0..1] -join '.') }
"""
        + "\n".join(lines)
        + """
    Write-Host "$version $([bool]$moving) $target"
}
""",
        encoding="utf-8",
    )
    cases = {
        "3.11.9": "True 3.11.18", "3.11.16": "True 3.11.18", "3.11.18": "False 3.11.18",
        "3.12.1": "True 3.12.16", "3.13.18": "False 3.13.18", "3.14.7": "True 3.14.10",
        "3.14.11": "False 3.14.10", "3.15.0": "True 3.15.2",
        # Site Ops needs Python 3.11 or newer, so 3.10 moves to the pinned runtime.
        "3.10.20": "True 3.14.10",
    }
    result = _run(wrapper, tmp_path, TEST_VERSIONS=",".join(cases))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [f"{version} {outcome}" for version, outcome in cases.items()]


_REMOVAL = "{removal}"
_TOOL_REVIEW = "Review it, then run " + _REMOVAL + " and run this command again."


@pytest.mark.parametrize(("case", "expected"), [
    ("absent", "NO_TOOL"),
    ("dangling", "ROOT_DATA"),
    ("missing-configuration", "The Site Ops tool in {tool} is incomplete. Close every running siteops command, run "
     + _REMOVAL + ", then run this command again."),
    ("directory-configuration",
     "The Site Ops tool in {tool} has a runtime configuration that this installer cannot read safely. " + _TOOL_REVIEW),
    ("oversized",
     "The Site Ops tool in {tool} has a runtime configuration that this installer cannot read safely. " + _TOOL_REVIEW),
    ("unknown-version",
     "The Site Ops tool in {tool} uses a runtime that is not an available uv-managed Python. " + _TOOL_REVIEW),
    ("other-home",
     "The Site Ops tool in {tool} uses a runtime that is not an available uv-managed Python. " + _TOOL_REVIEW),
])
def test_windows_bound_runtime_is_read_and_admitted_before_it_runs(tmp_path, case, expected):
    tools = tmp_path / "tools"
    tools.mkdir()
    managed = tmp_path / "managed"
    previous = managed / PREVIOUS_KEY
    previous.mkdir(parents=True)
    shutil.copy2(shutil.which("where.exe"), previous / "python.exe")
    tool = tools / "siteops"
    if case == "dangling":
        target = tmp_path / "removed"
        target.mkdir()
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(tool), str(target)], capture_output=True, check=True)
        target.rmdir()
    elif case != "absent":
        tool.mkdir()
        configuration = tool / "pyvenv.cfg"
        if case == "directory-configuration":
            configuration.mkdir()
        elif case != "missing-configuration":
            version = "3.9.18" if case == "unknown-version" else PREVIOUS_PYTHON
            home = tmp_path / "elsewhere" if case == "other-home" else previous
            padding = "# x\n" * 20000 if case == "oversized" else ""
            configuration.write_text(f"{padding}version_info = {version}\nhome = {home}\n", encoding="utf-8")
    wrapper = tmp_path / "bound.ps1"
    wrapper.write_text(
        _runtime_functions("Require-PrivateDataRoot", "Require-PrivateExecutablePath")
        + _REPORTED_FAIL
        + """
function Require-ManagedRuntime([string]$Directory, [string]$Version, [string]$Python) {
    [IO.File]::WriteAllText($env:TEST_MARKER, 'admitted')
}
$uv = 'C:\\uv\\uv.exe'
$toolDirectory = $env:TEST_TOOLS
$commandDirectory = 'C:\\uv\\bin'
$bound = Select-BoundRuntime $env:TEST_MANAGED $env:TEST_TOOLS
if (-not $bound) { 'NO_TOOL' }
""",
        encoding="utf-8",
    )
    marker = tmp_path / "admitted"
    try:
        result = _run(wrapper, tmp_path, TEST_MANAGED=managed, TEST_TOOLS=tools, TEST_MARKER=marker)
    finally:
        if case == "dangling":
            tool.rmdir()
    if case == "absent":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "NO_TOOL" in result.stdout
        return
    assert result.returncode != 0
    removal = _removal_command("C:\\uv\\uv.exe", tools, "C:\\uv\\bin")
    assert expected.format(tool=tool, removal=removal) in result.stdout + result.stderr
    assert "NO_TOOL" not in result.stdout
    assert not marker.exists()


_MOVED_REMEDY = (
    "Allow uv's runtime source, set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, or prepare the runtime "
    "yourself, then retry. To prepare it, run: {command}"
)


def _move_wrapper(tmp_path: Path) -> Path:
    wrapper = tmp_path / "move.ps1"
    wrapper.write_text(
        _runtime_functions(
            "Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Invoke-Uv", "Select-ManagedPython",
        )
        + _REPORTED_FAIL
        + """
function Stage([string]$message) { Write-Host "STAGE $message" }
$bound = [pscustomobject]@{
    Version = $env:TEST_BOUND; Minor = ($env:TEST_BOUND.Split('.')[0..1] -join '.'); Home = $env:TEST_BOUND_HOME
    Python = (Join-Path $env:TEST_BOUND_HOME 'python.exe')
}
$pythonDirectory = $env:TEST_PYTHON_DIR
$python = Select-ManagedPython $env:TEST_UV $pythonDirectory $bound $env:TEST_TARGET
Write-Host "SELECTED $python"
""",
        encoding="utf-8",
    )
    return wrapper


def _uv_double(tmp_path: Path, script: str) -> Path:
    uv = tmp_path / "uv.cmd"
    uv.write_text("@echo off\r\necho called>\"%TEST_UV_CALLED%\"\r\n" + script, encoding="ascii")
    return uv


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize(("report", "code", "expected"), [
    pytest.param(
        f"Downloading {MOVED_KEY} (download) (21.3MiB)\nerror: Failed to install {MOVED_KEY}\n"
        f"  cause: Hash mismatch for `{MOVED_KEY}`\n\n         Expected:\n         {'b' * 64}\n",
        1,
        f"The downloaded CPython {MOVED_PYTHON} archive did not match its expected digest and was not used. "
        "Check the runtime source, mirror or proxy that served it, including UV_PYTHON_INSTALL_MIRROR if it is set.",
        id="digest",
    ),
    pytest.param(
        f"error: Failed to install {MOVED_KEY}\n"
        "  cause: Failed to download https://private.example.invalid/python/cpython.tar.gz\n",
        2,
        f"CPython {MOVED_PYTHON} could not be downloaded. Its runtime source, mirror or proxy could not be "
        f"reached or refused the request. {_MOVED_REMEDY}",
        id="unreachable",
    ),
    pytest.param("", 2, f"CPython {MOVED_PYTHON} could not be provisioned through uv. {_MOVED_REMEDY}", id="silent"),
    pytest.param(
        "x" * 70000 + "\n  cause: Failed to download https://private.example.invalid/python/cpython.tar.gz\n",
        1,
        f"CPython {MOVED_PYTHON} could not be provisioned through uv. {_MOVED_REMEDY}",
        id="beyond-bound",
    ),
])
def test_windows_move_keeps_the_bound_runtime_when_provisioning_fails(tmp_path, shell, report, code, expected):
    program = _shell(shell)
    directory = tmp_path / "python"
    bound_home = directory / PREVIOUS_KEY
    bound_home.mkdir(parents=True)
    (tmp_path / "report.txt").write_text(report, encoding="utf-8")
    uv = _uv_double(tmp_path, f'type "%TEST_REPORT%" 1>&2\r\nexit /b {code}\r\n')
    result = _run(
        _move_wrapper(tmp_path), tmp_path, program=program, TEST_UV=uv, TEST_UV_CALLED=tmp_path / "called",
        TEST_REPORT=tmp_path / "report.txt", TEST_PYTHON_DIR=directory, TEST_BOUND=PREVIOUS_PYTHON,
        TEST_BOUND_HOME=bound_home, TEST_TARGET=MOVED_PYTHON,
        UV_PYTHON_INSTALL_MIRROR="https://private.example.invalid/python",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    # The remedy runs the admitted uv with the runtime directory that this run resolved, for that command alone, also
    # when no setting chose it.
    expected = expected.replace("{command}", _uv_command(
        uv, f"python install {MOVED_PYTHON} --no-bin --no-registry --no-config --system-certs",
        UV_PYTHON_INSTALL_DIR=directory,
    ))
    lines = [" ".join(line.split()) for line in result.stdout.splitlines()]
    assert lines == [
        f"STAGE Provisioning uv-managed CPython {MOVED_PYTHON} without command aliases or registry changes.",
        f"STAGE Keep: CPython {PREVIOUS_PYTHON} for the existing Site Ops installation.",
        f"STAGE {expected}",
        f"SELECTED {bound_home / 'python.exe'}",
    ]
    if "To prepare it, run: " in expected:
        # A new terminal without the setting gets the same runtime directory and policy.
        assert _replay_runtime_command(program, expected, uv, tmp_path) == [
            f"ARGS=python install {MOVED_PYTHON} --no-bin --no-registry --no-config --system-certs", f"DIR={directory}",
        ]
    for detail in ("private.example.invalid", "b" * 64, "cause:"):
        assert detail not in output
    assert not (directory / MOVED_KEY).exists()


@pytest.mark.parametrize("setting", [
    {"UV_INSECURE_HOST": "127.0.0.1"},
    {"UV_PYTHON_DOWNLOADS_JSON_URL": "https://127.0.0.1:9/catalog.json"},
    {"UV_INSECURE_NO_ZIP_VALIDATION": "1"},
    {"UV_PYTHON_INSTALL_MIRROR": "http://127.0.0.1:9/python"},
], ids=["insecure-host", "catalog", "zip-validation", "http-mirror"])
def test_windows_move_keeps_no_runtime_after_a_policy_refusal(tmp_path, setting):
    directory = tmp_path / "python"
    bound_home = directory / PREVIOUS_KEY
    bound_home.mkdir(parents=True)
    called = tmp_path / "called"
    uv = _uv_double(tmp_path, "exit /b 2\r\n")
    wrapper = _move_wrapper(tmp_path)
    # _run removes UV_* settings, so the wrapper sets the refused one itself.
    name, value = next(iter(setting.items()))
    wrapper.write_text(f"$env:{name} = '{value}'\n" + wrapper.read_text(encoding="utf-8"), encoding="utf-8")
    result = _run(
        wrapper, tmp_path, TEST_UV=uv, TEST_UV_CALLED=called, TEST_PYTHON_DIR=directory,
        TEST_BOUND=PREVIOUS_PYTHON, TEST_BOUND_HOME=bound_home, TEST_TARGET=MOVED_PYTHON,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL: " in result.stdout
    assert "Keep:" not in result.stdout and "SELECTED" not in result.stdout
    assert not called.exists()


@pytest.mark.parametrize(("output", "expected"), [
    ("stdout", "FAIL: The selected uv-managed Python is unavailable."),
    ("oversized", "FAIL: The uv observation exceeds its byte limit."),
])
def test_windows_move_keeps_a_runtime_only_after_a_failed_install(tmp_path, output, expected):
    directory = tmp_path / "python"
    bound_home = directory / PREVIOUS_KEY
    bound_home.mkdir(parents=True)
    lines = tmp_path / "lines.txt"
    lines.write_text(("y" * 1023 + "\n") * (1 if output == "stdout" else 1100), encoding="ascii")
    uv = _uv_double(tmp_path, 'type "%TEST_LINES%"\r\nexit /b 0\r\n')
    result = _run(
        _move_wrapper(tmp_path), tmp_path, TEST_UV=uv, TEST_UV_CALLED=tmp_path / "called", TEST_LINES=lines,
        TEST_PYTHON_DIR=directory, TEST_BOUND=PREVIOUS_PYTHON, TEST_BOUND_HOME=bound_home,
        TEST_TARGET=MOVED_PYTHON,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert expected in result.stdout
    assert "Keep:" not in result.stdout and "Moving" not in result.stdout


@pytest.mark.parametrize("target", ["present", "incomplete", "junction"])
def test_windows_move_reuses_only_an_admitted_target(tmp_path, target):
    fixture = _managed_fixture(PREVIOUS_KEY, MOVED_KEY) if target != "incomplete" else None
    if target == "present":
        directory = fixture
    else:
        directory = tmp_path / "python"
        (directory / PREVIOUS_KEY).mkdir(parents=True)
        if target == "incomplete":
            (directory / MOVED_KEY).mkdir()
            (directory / MOVED_KEY / "operator-file").write_text("unchanged", encoding="ascii")
        else:
            subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(directory / MOVED_KEY), str(fixture / MOVED_KEY)],
                capture_output=True, check=True,
            )
    called = tmp_path / "called"
    uv = _uv_double(tmp_path, "exit /b 2\r\n")
    try:
        result = _run(
            _move_wrapper(tmp_path), tmp_path, TEST_UV=uv, TEST_UV_CALLED=called, TEST_PYTHON_DIR=directory,
            TEST_BOUND=PREVIOUS_PYTHON, TEST_BOUND_HOME=directory / PREVIOUS_KEY, TEST_TARGET=MOVED_PYTHON,
        )
    finally:
        if target == "junction":
            (directory / MOVED_KEY).rmdir()
    assert not called.exists()
    assert "Provisioning" not in result.stdout and "Keep:" not in result.stdout
    if target == "present":
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == [
            f"STAGE Moving the existing Site Ops installation from CPython {PREVIOUS_PYTHON} to {MOVED_PYTHON}.",
            f"SELECTED {directory / MOVED_KEY / 'python.exe'}",
        ]
        return
    assert result.returncode != 0
    assert "Moving" not in result.stdout and "SELECTED" not in result.stdout
    if target == "incomplete":
        assert "FAIL: The uv-managed Python installation is incomplete." in result.stdout
        assert (directory / MOVED_KEY / "operator-file").read_text(encoding="ascii") == "unchanged"


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_windows_end_of_life_runtime_moves_or_stops_with_the_remedy(tmp_path, shell):
    program = _shell(shell)
    directory = tmp_path / "python"
    bound_home = directory / "cpython-3.10.20-windows-x86_64-none"
    bound_home.mkdir(parents=True)
    (tmp_path / "report.txt").write_text(
        f"error: Failed to install {MANAGED_KEY}\n  cause: Failed to download https://private.example.invalid/x\n",
        encoding="utf-8",
    )
    uv = _uv_double(tmp_path, 'type "%TEST_REPORT%" 1>&2\r\nexit /b 2\r\n')
    result = _run(
        _move_wrapper(tmp_path), tmp_path, program=program, TEST_UV=uv, TEST_UV_CALLED=tmp_path / "called",
        TEST_REPORT=tmp_path / "report.txt", TEST_PYTHON_DIR=directory, TEST_BOUND="3.10.20",
        TEST_BOUND_HOME=bound_home, TEST_TARGET=MANAGED_PYTHON,
    )
    # The installation cannot stay on 3.10, so a failed provision stops instead of keeping it.
    assert result.returncode == 1, result.stdout + result.stderr
    output = " ".join(result.stdout.split())
    assert (
        f"FAIL: Site Ops needs Python 3.11 or newer, so the existing Site Ops installation must move to CPython "
        f"{MANAGED_PYTHON}. It stays unchanged until then. CPython {MANAGED_PYTHON} could not be downloaded."
    ) in output
    assert "Keep:" not in output and "SELECTED" not in output and "private.example.invalid" not in output


def test_windows_kept_runtime_needs_its_version(tmp_path):
    called = tmp_path / "called"
    uv = _uv_double(tmp_path, "exit /b 2\r\n")
    wrapper = tmp_path / "keep.ps1"
    wrapper.write_text(
        _runtime_functions("Invoke-Uv")
        + _REPORTED_FAIL
        + "$null = Invoke-Uv $env:TEST_UV @('python', 'install', '3.11.18') -KeepRuntime\n'RETURNED'\n",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_UV=uv, TEST_UV_CALLED=called)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAIL: A kept runtime needs its CPython version." in result.stdout
    assert "RETURNED" not in result.stdout and not called.exists()


# The installation takes the common parameters that only add or record output, such as -Verbose and -Debug. It
# refuses -InformationAction, which could hide its consent preview, by any name that selects it, and an -ErrorAction
# value that would hide or ignore errors, in PowerShell's own words. A name that several common parameters share is
# ambiguous to binding, while the installation's own abbreviations still bind first.
_ERROR_ACTIONS = {"powershell.exe": "Stop,Continue,Inquire", "pwsh": "Stop,Continue,Inquire,Break"}


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("launch", ["-Command", "-File"])
@pytest.mark.parametrize(("options", "expected"), [
    pytest.param("-Verbose -Debug -D", ["Debug", "Verbose"], id="verbose-debug"),
    pytest.param("-ea Stop -wa SilentlyContinue -ev errors -iv information -ov output -D",
                 ["ErrorAction", "ErrorVariable", "InformationVariable", "OutVariable", "WarningAction"],
                 id="recording"),
    pytest.param("-ErrorA Inquire -D", ["ErrorAction"], id="error-action-prefix"),
    pytest.param("-ErrorAction:Continue -D", ["ErrorAction"], id="error-action-colon"),
    pytest.param("-InformationAction Continue", "A parameter cannot be found that matches parameter name "
                 "'InformationAction'.", id="information-action"),
    pytest.param("-infa Ignore", "A parameter cannot be found that matches parameter name 'infa'.",
                 id="information-alias"),
    pytest.param("-InformationA SilentlyContinue", "A parameter cannot be found that matches parameter name "
                 "'InformationA'.", id="information-prefix"),
    pytest.param("-ea SilentlyContinue -ErrorAction:Stop", "SilentlyContinue", id="silently-continue"),
    pytest.param("-ErrorAction Ignore", "Ignore", id="ignore"),
    pytest.param("-ErrorAction:Ignore", "Ignore", id="ignore-colon"),
    pytest.param("-ea 0", "0", id="silently-continue-number"),
    pytest.param("-ErrorA Suspend", "Suspend", id="suspend-prefix"),
    # A prefix that several common parameters share, as -ErrorAction and -ErrorVariable do.
    pytest.param("-Error Stop", "Parameter cannot be processed because the parameter name 'Error' is ambiguous.",
                 id="ambiguous-error"),
    pytest.param("-Info Ignore", "Parameter cannot be processed because the parameter name 'Info' is ambiguous.",
                 id="ambiguous-information"),
    pytest.param("-I Ignore", "Parameter cannot be processed because the parameter name 'I' is ambiguous.",
                 id="ambiguous-i"),
    pytest.param("-D -E official", [], id="own-abbreviations"),
])
def test_native_common_parameters_bind_unless_they_could_hide_the_preview_or_errors(
    tmp_path, shell, launch, options, expected,
):
    entry, out = _bound_entry(tmp_path), tmp_path / "bound.json"
    command = (
        ["-Command", f"& $env:TEST_ENTRY {options}"] if launch == "-Command"
        else ["-File", str(entry), *options.split()]
    )
    result = subprocess.run(
        [_shell(shell), "-NoProfile", "-ExecutionPolicy", "Bypass", *command],
        env={**os.environ, "TEST_ENTRY": str(entry), "TEST_OUT": str(out)},
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    if isinstance(expected, list):
        assert result.returncode == 0, result.stdout + result.stderr
        enrolled = {"EnrollSource": "official"} if "-E official" in options else {}
        assert json.loads(out.read_text(encoding="utf-8")) == {
            **_UNSET, "DryRun": True, **enrolled, "Common": expected,
        }
        return
    assert result.returncode == 1 and not out.exists(), result.stdout + result.stderr
    if " " not in expected:
        # The refused value, as binding reports one outside a ValidateSet.
        expected = (
            f"Cannot validate argument on parameter 'ErrorAction'. The argument \"{expected}\" does not belong to "
            f"the set \"{_ERROR_ACTIONS[shell]}\" specified by the ValidateSet attribute. Supply an argument that "
            "is in the set and then try the command again."
        )
    # PowerShell 7 colors an error and wraps it at the console width inside a frame of | characters.
    shown = "".join(re.sub(r"\x1b\[[0-9;]*m|\|", "", result.stderr).split())
    assert "".join(expected.split()) in shown, result.stderr


@pytest.mark.parametrize(("planted", "expected"), [
    pytest.param(None, "BUNDLE_ADMITTED", id="private"),
    pytest.param("writable", "FAIL: BUNDLE_ACL: A retained bundle is writable by another user.", id="writable"),
    pytest.param("junction", "FAIL: BUNDLE_TYPE: A retained bundle contains a redirected entry.", id="junction"),
])
def test_native_reused_bundle_is_private_to_its_last_file(tmp_path, planted, expected):
    source = SCRIPT.read_text(encoding="utf-8")
    walk = [line for line in source.splitlines() if line.strip().startswith("Require-PrivateDescendants $bundle")]
    assert len(walk) == 1
    wrapper = tmp_path / "bundle.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot")
        + _REPORTED_FAIL
        + r"""
$root = Join-Path $env:TEST_HOME 'bundles'
Require-PrivateDataRoot $root
$bundle = Join-Path $root 'selected'
Require-PrivateDataRoot $bundle
$wheels = Join-Path $bundle 'wheels'
[void][IO.Directory]::CreateDirectory($wheels)
[IO.File]::WriteAllText((Join-Path $wheels 'siteops.whl'), 'wheel')
if ($env:TEST_PLANTED -ceq 'writable') {
    & "$env:SystemRoot\System32\icacls.exe" (Join-Path $wheels 'siteops.whl') /grant '*S-1-1-0:(W)' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'The fixture access rule was not added.' }
} elseif ($env:TEST_PLANTED -ceq 'junction') {
    New-Item -ItemType Junction -Path (Join-Path $bundle 'linked') -Target $env:TEST_HOME | Out-Null
}
"""
        + walk[0].strip()
        + "\n'BUNDLE_ADMITTED'\n",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_HOME=tmp_path, TEST_PLANTED=planted or "")
    assert (result.returncode == 0) is (planted is None), result.stdout + result.stderr
    assert expected in result.stdout


@pytest.mark.parametrize("interpreter", [True, False])
def test_native_tool_without_its_interpreter_is_incomplete(tmp_path, interpreter):
    source = SCRIPT.read_text(encoding="utf-8")
    start = "    # The existing tool and its runtime are admitted before the helper reads them or any download.\n"
    block = start + source.split(start, 1)[1].split("    $target = if ($bound)", 1)[0]
    wrapper = tmp_path / "interpreter.ps1"
    wrapper.write_text(
        _functions("Require-PrivateDataRoot", "Require-PrivateExecutablePath", "Require-PrivateRuntimeTree")
        + r"""
function Select-BoundRuntime([string]$Directory, [string]$Tools) { return [pscustomobject]@{ Version = '3.11.16' } }
$toolDirectory = Join-Path $env:TEST_HOME 'tools'
Require-PrivateDataRoot $toolDirectory
$toolHome = Join-Path $toolDirectory 'siteops'
Require-PrivateDataRoot $toolHome
[void][IO.Directory]::CreateDirectory((Join-Path $toolHome 'Scripts'))
[IO.File]::WriteAllText((Join-Path $toolHome 'pyvenv.cfg'), "home = C:\runtime`n")
# A rebuild that did not finish can remove the interpreter and leave the configuration.
if ($env:TEST_INTERPRETER) { [IO.File]::WriteAllText((Join-Path $toolHome 'Scripts\python.exe'), 'inert') }
$pythonDirectory = Join-Path $env:TEST_HOME 'python'
$commandDirectory = Join-Path $env:TEST_HOME 'bin'
$expectedCommand = Join-Path $commandDirectory 'siteops.exe'
$uv = 'C:\uv\uv.exe'
"""
        + block
        + "\n'TOOL_ADMITTED'\n",
        encoding="utf-8",
    )
    result = _run(wrapper, tmp_path, TEST_HOME=tmp_path, TEST_INTERPRETER="1" if interpreter else "")
    if interpreter:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "TOOL_ADMITTED" in result.stdout
    else:
        assert result.returncode != 0
        expected = _incomplete_tool(tmp_path / "tools" / "siteops", "C:\\uv\\uv.exe", tmp_path / "bin")
        assert "".join(expected.split()) in "".join((result.stdout + result.stderr).split())


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_native_removal_command_runs_as_printed(tmp_path, shell):
    # Each value stays one single-quoted word, including a quote of its own. The run had no uv storage settings, so
    # uv chose both directories, which the command still names.
    tools = tmp_path / "it's tools"
    commands = tmp_path / "bin dir"
    wrapper = tmp_path / "removal.ps1"
    wrapper.write_text(
        _functions()
        + r"""
$toolDirectory = $env:TEST_TOOLS
$commandDirectory = $env:TEST_COMMANDS
$printed = Get-RemovalCommand $env:TEST_UV
Write-Host "PRINTED $printed"
function TestUv { Write-Host "RAN $args TOOLS=$env:UV_TOOL_DIR BIN=$env:UV_TOOL_BIN_DIR" }
# The terminal that runs the command has its own value for one setting and none for the other.
$env:UV_TOOL_DIR = 'terminal-value'
Remove-Item Env:UV_TOOL_BIN_DIR -ErrorAction SilentlyContinue
Invoke-Expression ($printed -replace "& '(?:[^']|'')*'", 'TestUv')
Write-Host "AFTER TOOLS=$env:UV_TOOL_DIR BIN=$([string]::IsNullOrEmpty($env:UV_TOOL_BIN_DIR))"
""",
        encoding="utf-8",
    )
    result = _run(
        wrapper, tmp_path, program=_shell(shell), TEST_UV="C:\\Program Files\\o'uv\\uv.exe",
        TEST_TOOLS=tools, TEST_COMMANDS=commands,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    quoted = str(tools).replace("'", "''")
    assert (
        f"PRINTED & {{ $saved = $env:UV_TOOL_DIR, $env:UV_TOOL_BIN_DIR; $env:UV_TOOL_DIR = '{quoted}'; "
        f"$env:UV_TOOL_BIN_DIR = '{commands}'; try {{ & 'C:\\Program Files\\o''uv\\uv.exe' tool uninstall siteops }} "
        "finally { $env:UV_TOOL_DIR, $env:UV_TOOL_BIN_DIR = $saved } }"
    ) in result.stdout
    assert f"RAN tool uninstall siteops TOOLS={tools} BIN={commands}" in result.stdout
    # The settings applied to the command alone.
    assert "AFTER TOOLS=terminal-value BIN=True" in result.stdout
