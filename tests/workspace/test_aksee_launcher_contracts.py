"""Static contracts for AKS Edge Essentials host launchers."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WORKSPACE = Path(__file__).parents[2] / "workspaces" / "iot-operations"
BOOTSTRAP = WORKSPACE / "templates" / "host-bootstrap" / "aksee"
UPGRADE = WORKSPACE / "templates" / "host-ops" / "aksee-upgrade"
MAX_INLINE_SCRIPT_BYTES = 38_000


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def test_bootstrap_bicep_passes_operation_identity() -> None:
    template = _read(BOOTSTRAP / "template.bicep")

    assert "param runId string = utcNow()" in template
    assert "{ name: 'MachineName',        value: machineName }" in template
    assert "{ name: 'RunId',              value: runId }" in template
    assert "output runId string = runId" in template


def test_bootstrap_launcher_revalidates_completed_state() -> None:
    launcher = _read(BOOTSTRAP / "scripts" / "launcher-template.ps1")

    assert "[Parameter(Mandatory)] [string]$MachineName" in launcher
    assert "[Parameter(Mandatory)] [string]$RunId" in launcher
    assert "$initialPhase = 3" in launcher
    assert "Set-RunningTag -Required:($initialPhase -eq 3)" in launcher
    assert "ALREADY-BOOTSTRAPPED" not in launcher
    assert launcher.index("Set-RunningTag -Required:") < launcher.index(
        "Start-ScheduledTask -TaskName"
    )


def test_bootstrap_worker_targets_configured_machine() -> None:
    worker = _read(BOOTSTRAP / "scripts" / "worker.ps1")

    assert "$name = [string](Get-Prop $config 'machineName' '')" in worker
    assert '"siteops.bootstrap.runId=$runId"' in worker
    assert "for ($attempt = 1; $attempt -le 3; $attempt++)" in worker
    assert "$name = $env:COMPUTERNAME" not in worker


def _function(source: str, name: str) -> str:
    """One function of a PowerShell script, from its definition to the next definition."""
    match = re.search(rf"^function {name} \{{.*?(?=^function |\Z)", source, re.MULTILINE | re.DOTALL)
    assert match, name
    return match.group(0)


def test_bootstrap_succeeds_only_after_the_cluster_settles_after_its_last_change() -> None:
    """enable-features is the bootstrap's last change to the Arc cluster, and AIO installation then
    refuses a cluster that is not Connected and Succeeded, so the worker waits for both before Phase 99."""
    phase = _function(_read(BOOTSTRAP / "scripts" / "worker.ps1"), "Invoke-Phase3")
    features = phase.index("$featuresOut = & az connectedk8s enable-features")
    assert phase.count("$featuresOut = & az connectedk8s enable-features") == 1
    final_wait = phase.index("Wait-ArcClusterReady -ClusterName $cluster -ResourceGroup $rg", features)
    assert features < final_wait < phase.index("Set-State -Phase 99")


@pytest.mark.parametrize(
    ("observations", "retries", "outcome"),
    [
        pytest.param([("Connected", "Updating"), ("Connected", "Succeeded")], 5, "ready after 2", id="settles"),
        pytest.param([("Connected", "Updating")] * 3, 3, "not ready", id="stays-updating"),
        pytest.param([("Offline", "Succeeded")] * 3, 3, "not ready", id="offline"),
    ],
)
def test_powershell_bootstrap_waits_for_connected_and_succeeded(tmp_path, observations, retries, outcome) -> None:
    path = shutil.which("pwsh") or shutil.which("powershell")
    if path is None:
        pytest.skip("PowerShell is unavailable.")
    worker = _read(BOOTSTRAP / "scripts" / "worker.ps1")
    replies = [json.dumps({"connectivityStatus": status, "provisioningState": state}) for status, state in observations]
    (tmp_path / "replies.json").write_text(json.dumps(replies), encoding="utf-8")
    script = "\n".join([
        "Set-StrictMode -Version Latest",
        "$ErrorActionPreference = 'Stop'",
        f"$script:replies = Get-Content -Raw -LiteralPath '{tmp_path / 'replies.json'}' | ConvertFrom-Json",
        "$script:calls = 0",
        "function Write-Log { param($Message) }",
        "function Start-Sleep { param($Seconds) }",
        "function az { $global:LASTEXITCODE = 0; $script:calls++; return $script:replies[$script:calls - 1] }",
        _function(worker, "Get-Prop"),
        _function(worker, "Wait-ArcClusterReady"),
        "try {",
        f"  Wait-ArcClusterReady -ClusterName plant-arc -ResourceGroup rg-plant -MaxRetries {retries}",
        "  Write-Output \"ready after $script:calls\"",
        "} catch { Write-Output \"not ready: $($_.Exception.Message)\" }",
    ])
    (tmp_path / "wait.ps1").write_text(script, encoding="utf-8")
    result = subprocess.run(
        [path, "-NoProfile", "-NonInteractive", "-File", str(tmp_path / "wait.ps1")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().startswith(outcome), result.stdout
    if outcome == "not ready":
        assert "did not reach connected + provisioned status" in result.stdout


@pytest.mark.parametrize(
    "launcher",
    [
        BOOTSTRAP / "scripts" / "Install-AksEeBootstrap.min.ps1",
        UPGRADE / "scripts" / "Install-AksEeUpgrade.min.ps1",
    ],
)
def test_minified_launcher_fits_inline_delivery(launcher: Path) -> None:
    assert launcher.stat().st_size <= MAX_INLINE_SCRIPT_BYTES
