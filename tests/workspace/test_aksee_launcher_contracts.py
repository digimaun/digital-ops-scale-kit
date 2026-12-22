"""Static contracts for AKS Edge Essentials host launchers."""

import json
import os
import re
import shutil
import subprocess
import sys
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
    # Each wait names the subscription in the command that its timeout gives the operator to run.
    waits = _phase_3_waits()
    assert waits and all(" -Subscription $sub" in call for call in waits), waits


def _phase_3_waits() -> list[str]:
    """Each call that Phase 3 makes to wait for the Arc cluster, in order."""
    phase = _function(_read(BOOTSTRAP / "scripts" / "worker.ps1"), "Invoke-Phase3")
    return re.findall(r"Wait-ArcClusterReady [^\n]*", phase)


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
@pytest.mark.parametrize(("ready_on", "reported"), [
    # v1.0.0b7 allowed 60 reads and did not count their time, so its waits succeeded here after 605 seconds.
    pytest.param(41, ["ready at 605", "ready at 605", "within 600s"], id="ready-after-ten-minutes"),
    pytest.param(1000, ["within 1200s", "within 1200s", "within 600s"], id="never-ready"),
])
def test_each_phase_3_wait_has_its_own_limit_when_reads_take_five_seconds(tmp_path, shell, ready_on, reported) -> None:
    """The waits before the last change to the cluster keep succeeding where they did in v1.0.0b7. The wait for the
    cluster to settle after enabling features is new, and ends at 10 minutes."""
    path = shutil.which(shell)
    if path is None:
        pytest.skip(f"{shell} is unavailable.")
    issuer, connected, settled = _phase_3_waits()
    assert "-WaitForIssuerUrl" in issuer and "-WaitForIssuerUrl" not in connected + settled
    worker = _read(BOOTSTRAP / "scripts" / "worker.ps1")
    ready = {
        "connectivityStatus": "Connected", "provisioningState": "Succeeded",
        "oidcIssuerProfile": {"issuerUrl": "https://oidc.example.test/plant/"},
        "arcAgentProfile": {"agentState": "Succeeded"}, "securityProfile": {"workloadIdentity": {"enabled": True}},
    }
    script = "\n".join([
        "Set-StrictMode -Version Latest",
        "$ErrorActionPreference = 'Stop'",
        "$cluster = 'plant-arc'; $rg = 'rg-plant'; $sub = 'sub'",
        "function Write-Log { param($Message) }",
        "function Get-MonotonicSeconds { return $script:clock }",
        "function Start-Sleep { param($Seconds) $script:clock += $Seconds }",
        "function az {",
        "  $global:LASTEXITCODE = 0; $script:calls++; $script:clock += 5",
        f"  if ($script:calls -ge {ready_on}) {{ return '{json.dumps(ready)}' }}",
        f"  return '{json.dumps({**ready, 'provisioningState': 'Updating'})}'",
        "}",
        _function(worker, "Get-Prop"),
        _function(worker, "Wait-ArcClusterReady"),
        *(f"$script:calls = 0; $script:clock = 0\ntry {{ $null = {call}\n  Write-Output \"ready at $script:clock\" }} "
          "catch { Write-Output $_.Exception.Message }" for call in (issuer, connected, settled)),
    ])
    (tmp_path / "waits.ps1").write_text(script, encoding="utf-8")
    result = subprocess.run(
        [path, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(tmp_path / "waits.ps1")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 3 and all(text in line for text, line in zip(reported, lines)), lines


@pytest.mark.parametrize(
    ("observations", "limit", "outcome"),
    [
        pytest.param([("Connected", "Updating"), ("Connected", "Succeeded")], 50, "ready after 2", id="settles"),
        pytest.param([("Connected", "Updating")] * 3, 30, "not ready", id="stays-updating"),
        pytest.param([("Offline", "Succeeded")] * 3, 30, "not ready", id="offline"),
    ],
)
def test_powershell_bootstrap_waits_for_connected_and_succeeded(tmp_path, observations, limit, outcome) -> None:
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
        "$script:clock = 0",
        "function Write-Log { param($Message) }",
        "function Get-MonotonicSeconds { return $script:clock }",
        "function Start-Sleep { param($Seconds) $script:clock += $Seconds }",
        "function az { $global:LASTEXITCODE = 0; $script:calls++; return $script:replies[$script:calls - 1] }",
        _function(worker, "Get-Prop"),
        _function(worker, "Wait-ArcClusterReady"),
        "try {",
        f"  Wait-ArcClusterReady -ClusterName plant-arc -ResourceGroup rg-plant -TimeoutSeconds {limit}",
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


# A stand-in for the Azure CLI as a native command, so its error reaches the worker on a real stderr pipe.
NATIVE_AZ = """
import json, pathlib, sys, time
folder = pathlib.Path(sys.argv[1])
replies = json.loads((folder / "replies.json").read_text(encoding="utf-8"))
counter = folder / "calls"
calls = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(calls + 1))
reply = replies[min(calls, len(replies) - 1)]
clock = folder / "clock"
clock.write_text(str(int(clock.read_text()) + reply.pop("takes", 0)))
time.sleep(reply.pop("sleeps", 0))
if "error" in reply:
    sys.stderr.write(reply["error"] + "\\n")
    sys.exit(1)
sys.stdout.write(json.dumps(reply) + "\\n")
"""
READ_ERROR = "ERROR: (ResourceNotFound) The Resource 'plant-arc' was not found."
SUBSCRIPTION = "00000000-0000-0000-0000-0000000000ab"
NEXT_STEP = (
    f"Inspect it with 'az connectedk8s show --subscription {SUBSCRIPTION} --name plant-arc --resource-group rg-plant', "
    "wait for any operation on it to finish or repair its Arc connection, then run the bootstrap again."
)


def _wait(folder: Path, shell: str, replies: list[dict], *, cluster: str = "plant-arc", group: str = "rg-plant",
          subscription: str = SUBSCRIPTION, limit: int | None = None, retry_seconds: int = 10,
          real_clock: bool = False) -> str:
    """Run the worker's wait for the Arc cluster in a shell, against a native Azure CLI stand-in that gives each
    reply in turn and then repeats the last, and return what it reports. No limit takes the default one. The clock
    counts the seconds that each pause and each reply's `takes` add, unless the test asks for the worker's clock."""
    path = shutil.which(shell)
    if path is None:
        pytest.skip(f"{shell} is unavailable.")
    double = folder / "az.py"
    double.write_text(NATIVE_AZ, encoding="utf-8")
    (folder / "replies.json").write_text(json.dumps(replies), encoding="utf-8")
    clock = folder / "clock"
    clock.write_text("0", encoding="utf-8")
    if os.name == "nt":
        (folder / "az.cmd").write_text(f'@"{sys.executable}" "{double}" "{folder}" %*\r\n@exit /b %errorlevel%\r\n',
                                       encoding="ascii")
    else:
        posix = folder / "az"
        posix.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{double}" "{folder}" "$@"\n', encoding="utf-8")
        posix.chmod(0o755)
    worker = _read(BOOTSTRAP / "scripts" / "worker.ps1")
    script = "\n".join([
        "Set-StrictMode -Version Latest",
        "$ErrorActionPreference = 'Stop'",
        "function Write-Log { param($Message) }",
        *([_function(worker, "Get-MonotonicSeconds")] if real_clock else [
            f"function Get-MonotonicSeconds {{ return [int](Get-Content -LiteralPath '{clock}') }}",
            "function Start-Sleep { param([int]$Seconds) "
            f"Set-Content -LiteralPath '{clock}' -Value ((Get-MonotonicSeconds) + $Seconds) }}",
        ]),
        _function(worker, "Get-Prop"),
        _function(worker, "Wait-ArcClusterReady"),
        f"$calls = '{folder / 'calls'}'",
        "try {",
        f"  Wait-ArcClusterReady -ClusterName '{cluster}' -ResourceGroup '{group}' -Subscription '{subscription}' "
        f"-RetrySeconds {retry_seconds}" + ("" if limit is None else f" -TimeoutSeconds {limit}"),
        "  Write-Output \"ready after $(Get-Content -LiteralPath $calls)\"",
        "} catch { Write-Output \"not ready after $(Get-Content -LiteralPath $calls): $($_.Exception.Message)\" }",
    ])
    (folder / "wait.ps1").write_text(script, encoding="utf-8")
    environment = {**os.environ, "PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"}
    result = subprocess.run(
        [path, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(folder / "wait.ps1")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=120,
        env=environment,
    )
    assert result.returncode == 0, result.stderr
    return " ".join(result.stdout.split())


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
@pytest.mark.parametrize(
    ("replies", "outcome"),
    [
        pytest.param([{"error": READ_ERROR}, {"connectivityStatus": "Connected", "provisioningState": "Succeeded"}],
                     "ready after 2", id="read-error-then-ready"),
        pytest.param([{"error": READ_ERROR}], (
            "not ready after 2: Cluster plant-arc did not reach connected + provisioned status within 20s. Last read: "
            f"read error (exit 1): {READ_ERROR} {NEXT_STEP}"
        ), id="read-error-until-timeout"),
        pytest.param([{"connectivityStatus": "Connected", "provisioningState": "Updating"}], (
            "not ready after 2: Cluster plant-arc did not reach connected + provisioned status within 20s. Last read: "
            f"connectivity=Connected provisioning=Updating. {NEXT_STEP}"
        ), id="updating-until-timeout"),
    ],
)
def test_the_bootstrap_wait_retries_a_failed_read_and_reports_the_last_one(tmp_path, shell, replies, outcome) -> None:
    """The worker runs under Windows PowerShell with ErrorActionPreference Stop, where a native command's stderr
    is a terminating error. A failed read of the cluster is retried, and a timeout names the last states or the
    last read error, and what to do next."""
    assert _wait(tmp_path, shell, replies, limit=20) == outcome


UPDATING = {"connectivityStatus": "Connected", "provisioningState": "Updating"}
READY = {"connectivityStatus": "Connected", "provisioningState": "Succeeded"}


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
@pytest.mark.parametrize(
    ("replies", "outcome", "ended"),
    [
        # Reads start every 55 seconds, the last at 550, and the pause after it is cut to the 5 seconds left.
        pytest.param([{**UPDATING, "takes": 45}], "not ready after 11", 600, id="slow-reads"),
        pytest.param([{**UPDATING, "takes": 350}], "not ready after 2", 710, id="read-in-progress-at-the-limit"),
        pytest.param([{**UPDATING, "takes": 350}, {**READY, "takes": 350}], "ready after 2", 710,
                     id="ready-on-the-read-in-progress"),
    ],
)
def test_the_bootstrap_wait_counts_slow_reads_toward_its_limit(tmp_path, shell, replies, outcome, ended) -> None:
    """The default limit, which the last wait of Phase 3 takes, is 600 seconds of elapsed time. No read or pause starts after it, and a read in
    progress when it passes finishes and counts."""
    reported = _wait(tmp_path, shell, replies)
    assert reported.split(":")[0] == outcome
    assert ("within 600s." in reported) is outcome.startswith("not ready")
    assert int((tmp_path / "clock").read_text(encoding="utf-8-sig")) == ended


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_the_bootstrap_wait_measures_a_slow_read_on_its_own_clock(tmp_path, shell) -> None:
    """One read outlasts the limit in real time, so no second read starts."""
    reported = _wait(tmp_path, shell, [{**UPDATING, "sleeps": 2.5}], limit=2, retry_seconds=1, real_clock=True)
    assert reported.startswith("not ready after 1: ") and "within 2s." in reported, reported


@pytest.mark.parametrize(("guide", "cluster", "group", "subscription"), [
    ("docs/migrating.md", "munich-dev-arc", "rg-iot-munich-dev", "<subscription-ID>"),
    ("workspaces/iot-operations/manifests/aksee-bootstrap/README.md", "my-aksee-cluster", "my-rg", "<subscription-ID>"),
])
def test_the_guides_quote_the_bootstrap_timeout_as_the_worker_words_it(tmp_path, guide, cluster, group,
                                                                       subscription) -> None:
    text = (WORKSPACE.parents[1] / guide).read_text(encoding="utf-8")
    (quote,) = [line for line in text.splitlines() if " did not reach connected + provisioned status " in line]
    shell = "pwsh" if shutil.which("pwsh") else "powershell"
    replies = [{"connectivityStatus": "Connected", "provisioningState": "Updating"}]
    reported = _wait(tmp_path, shell, replies, cluster=cluster, group=group, subscription=subscription,
                     retry_seconds=300)
    assert reported == f"not ready after 2: {quote}"


@pytest.mark.parametrize(
    "launcher",
    [
        BOOTSTRAP / "scripts" / "Install-AksEeBootstrap.min.ps1",
        UPGRADE / "scripts" / "Install-AksEeUpgrade.min.ps1",
    ],
)
def test_minified_launcher_fits_inline_delivery(launcher: Path) -> None:
    assert launcher.stat().st_size <= MAX_INLINE_SCRIPT_BYTES
