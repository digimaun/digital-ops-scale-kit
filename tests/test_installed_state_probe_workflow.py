"""The opt in installed state probe steps in the E2E workflow."""

import json
import re
import sys
import time
from pathlib import Path

import pytest

from siteops.compilation import MINIMUM_AZURE_CLI_VERSION
from tests.actions_expressions import dispatch_inputs, evaluate, truthy
from tests.shell_helpers import bash_path, run_script, write_executable
from tests.test_published_e2e_workflow import _parse_inputs
from tests.yaml_documents import cached_safe_load

ROOT = Path(__file__).parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "e2e-test.yaml"
TARGET = "Select the installed AIO instance for the state probe"
PLAN = "Plan the state probe legs within the job budget"
UPLOAD = "Retain the installed state probe reports"
RESTORE = "Sign in again as the main E2E identity after the state probe"
REMOVE_RECORDS = "Remove deployment records left by the state probe"
SUMMARY = "Summarize the installed state probe"
TESTS = "Run E2E integration tests"
FLOOR_PYTHON = "Set up Python for the Azure CLI floor of the state probe"
FLOOR_INSTALL = "Install the Azure CLI floor for the state probe"
FLOOR_LOGIN = "Sign in with the Azure CLI floor as the deploy identity"
FLOOR_PROBE = "Probe installed state with the Azure CLI floor as the deploy identity"
IDENTITIES = {
    "reader": (
        "Sign in as the reader identity for the state probe",
        "Probe installed state as the reader identity",
        "E2E_READER_CLIENT_ID",
    ),
    "deploy": (
        "Sign in as the deploy identity for the state probe",
        "Probe installed state as the deploy identity",
        "E2E_DEPLOY_CLIENT_ID",
    ),
}
LEGS = {
    "reader": [IDENTITIES["reader"][0], IDENTITIES["reader"][1]],
    "deploy": [IDENTITIES["deploy"][0], IDENTITIES["deploy"][1]],
    "floor": [FLOOR_PYTHON, FLOOR_INSTALL, FLOOR_LOGIN, FLOOR_PROBE],
}
PRIVATE = "$RUNNER_TEMP/installed-state-probe-private"
SUB = "11111111-2222-3333-4444-555555555555"
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJyZXBvOmRpZ2ltYXVuIn0.c2lnbmF0dXJlLXZhbHVl"


def _workflow() -> dict:
    return cached_safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"]["e2e"]["steps"]


def _step(name: str) -> dict:
    return next(step for step in _steps() if step.get("name") == name)


def _python_shim(tmp_path: Path) -> None:
    """Put a python3 on the step's PATH that runs this interpreter."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    write_executable(bin_dir / "python3", f'#!/usr/bin/env bash\nexec "{bash_path(Path(sys.executable))}" "$@"\n')


def test_probe_is_an_opt_in_dispatch_input():
    workflow = _workflow()
    inputs = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["probe-installed-state"]["type"] == "boolean"
    assert inputs["probe-installed-state"]["default"] is False
    assert dispatch_inputs(workflow)["probe-installed-state"] is False


@pytest.mark.parametrize(("probe", "scenario", "published", "candidate", "expected"), [
    pytest.param(True, "aio", "false", "false", True, id="source-aio"),
    pytest.param(False, "aio", "false", "false", False, id="not-requested"),
    pytest.param(True, "release-acceptance", "false", "false", False, id="release-acceptance"),
    pytest.param(True, "aio", "true", "false", False, id="published"),
    pytest.param(True, "aio", "false", "true", False, id="candidate"),
])
def test_probe_runs_only_for_a_requested_source_aio_cell(probe, scenario, published, candidate, expected):
    workflow = _workflow()
    contexts = {
        "inputs": dispatch_inputs(workflow, {"probe-installed-state": probe, "scenario": scenario}),
        "env": {"CANDIDATE_MODE": candidate},
        "needs": {"prep": {"outputs": {"published-mode": published}}},
    }
    assert truthy(evaluate(_step(TARGET)["if"], contexts)) is expected
    # The summary reports every leg even when the install tests failed and the probe never started.
    assert truthy(evaluate(_step(SUMMARY)["if"], contexts)) is expected
    assert _step(SUMMARY)["if"].startswith("always() && ")


def test_probe_runs_after_the_install_tests_and_before_upgrade_and_teardown():
    names = [step.get("name") for step in _steps()]
    order = [
        TESTS,
        TARGET,
        PLAN,
        *(name for leg in LEGS.values() for name in leg),
        UPLOAD,
        RESTORE,
        REMOVE_RECORDS,
        SUMMARY,
        "Re-render E2E site at upgrade-to",
        "Teardown (ephemeral mode, delete RG)",
        "Teardown (persistent mode, delta cleanup, keep RG)",
    ]
    positions = [names.index(name) for name in order]
    assert positions == sorted(positions)


def test_each_probe_identity_reads_from_its_own_azure_cli_folder():
    steps = _steps()
    main_login = next(step for step in steps if step.get("uses", "").startswith("azure/login@"))
    assert main_login["with"]["client-id"] == "${{ secrets.AZURE_CLIENT_ID }}"
    folders = set()
    for label, (login_name, probe_name, secret) in IDENTITIES.items():
        login, probe = _step(login_name), _step(probe_name)
        assert login["uses"] == main_login["uses"]
        assert login["with"] == {
            "client-id": f"${{{{ secrets.{secret} }}}}",
            "tenant-id": "${{ secrets.AZURE_TENANT_ID }}",
            "subscription-id": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
        }
        assert login["if"] == f"steps.probe-budget.outputs.{label} == 'true'"
        assert probe["if"] == f"steps.{login['id']}.outcome == 'success'"
        assert login["env"]["AZURE_CONFIG_DIR"] == probe["env"]["AZURE_CONFIG_DIR"]
        folders.add(probe["env"]["AZURE_CONFIG_DIR"])
        assert login["continue-on-error"] is True and probe["continue-on-error"] is True
        assert probe["env"]["PROBE_IDENTITY"] == label
        assert '--transport az --public-report --max-seconds "$MAX_SECONDS"' in probe["run"]
        assert ("--capture-fail" in probe["run"]) is (label == "deploy")
        assert "--transport http" not in probe["run"]
        assert "python -I tests/e2e/installed_state_probe.py" in probe["run"]
        assert "${{" not in probe["run"]
    assert len(folders) == 2
    assert all(folder.startswith("${{ runner.temp }}/") for folder in folders)
    # The refresh loop signs the main identity in again, so it must keep the default folder.
    assert "AZURE_CONFIG_DIR" not in _step("Start OIDC token refresh service").get("env", {})
    restore = _step(RESTORE)
    assert restore["uses"] == main_login["uses"]
    assert restore["with"] == main_login["with"]
    assert "env" not in restore and restore["continue-on-error"] is True
    upload = _step(UPLOAD)
    assert upload["with"]["path"] == "${{ runner.temp }}/installed-state-probe/"
    assert upload["continue-on-error"] is True


# Budget ----------------------------------------------------------------------------


def _expression(value: str) -> str:
    return re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", value.strip()).group(1)


def test_probe_legs_fit_their_budgets_and_keep_the_teardown_reserve():
    plan = _step(PLAN)
    environment = plan["env"]
    job = _workflow()["jobs"]["e2e"]
    assert _expression(environment["JOB_BUDGET_MIN"]) == _expression(job["timeout-minutes"])
    hold = _step("Keep cluster alive (pre-teardown hold)")
    assert re.search(r"RESERVE_MIN=(\d+)", hold["run"]).group(1) == "20"
    # The reserve keeps the teardown's 20 minutes plus every step that runs after the legs.
    after = sum(int(_step(name)["timeout-minutes"]) for name in (UPLOAD, RESTORE, REMOVE_RECORDS, SUMMARY))
    assert int(environment["RESERVE_MIN"]) >= 20 + after
    for leg, names in LEGS.items():
        steps = [_step(name) for name in names]
        assert all("timeout-minutes" in step for step in steps), leg
        assert sum(int(step["timeout-minutes"]) for step in steps) <= int(environment[f"{leg.upper()}_MIN"])
        probe = steps[-1]
        assert int(probe["env"]["MAX_SECONDS"]) + 60 <= int(probe["timeout-minutes"]) * 60
        assert '--max-seconds "$MAX_SECONDS"' in probe["run"]
    assert [_step(name)["if"] for name in (LEGS["reader"][0], LEGS["deploy"][0], LEGS["floor"][0])] == [
        "steps.probe-budget.outputs.reader == 'true'",
        "steps.probe-budget.outputs.deploy == 'true'",
        "steps.probe-budget.outputs.floor == 'true'",
    ]


@pytest.mark.parametrize(("reader", "expected"), [("true", True), ("false", False), ("", False)])
def test_the_main_identity_signs_in_again_only_after_a_probe_leg_ran(reader, expected):
    contexts = {"steps": {"probe-budget": {"outputs": {"reader": reader}}, "probe-target": {"outcome": "success"}}}
    assert truthy(evaluate(_step(RESTORE)["if"], contexts)) is expected


# Minutes before the probe starts: k3s, Arc and the aio-install tests, estimated at 60 to 90.
INSTALL_ALLOWANCE_MIN = 120


@pytest.mark.parametrize(("probe", "keep_alive", "upgrade_to", "candidate", "expected"), [
    pytest.param(True, 0, "", "false", 240, id="probe"),
    pytest.param(True, 30, "", "false", 360, id="probe-keep-alive"),
    pytest.param(False, 0, "", "false", 180, id="regular"),
    pytest.param(False, 30, "", "false", 360, id="keep-alive"),
    pytest.param(False, 0, "2610", "false", 360, id="upgrade"),
    pytest.param(False, 0, "", "true", 240, id="candidate"),
])
def test_a_probe_cell_gets_time_for_every_leg_and_other_cells_keep_their_limit(
    probe, keep_alive, upgrade_to, candidate, expected,
):
    workflow = _workflow()
    contexts = {
        "inputs": dispatch_inputs(workflow, {
            "probe-installed-state": probe, "keep-cluster-alive-minutes": keep_alive, "upgrade-to": upgrade_to,
        }),
        "needs": {"prep": {"outputs": {"candidate-mode": candidate}}},
    }
    job_limit = evaluate(_expression(workflow["jobs"]["e2e"]["timeout-minutes"]), contexts)
    assert job_limit == expected
    environment = _step(PLAN)["env"]
    assert evaluate(_expression(environment["JOB_BUDGET_MIN"]), contexts) == job_limit
    if probe:
        legs = sum(int(environment[f"{leg.upper()}_MIN"]) for leg in LEGS)
        assert job_limit - int(environment["RESERVE_MIN"]) - legs >= INSTALL_ALLOWANCE_MIN


@pytest.mark.parametrize(("left", "expected"), [
    pytest.param(70, ("true", "true", "true"), id="all-legs"),
    pytest.param(40, ("true", "true", "false"), id="floor-first"),
    pytest.param(15, ("true", "false", "false"), id="reader-only"),
    pytest.param(5, ("false", "false", "false"), id="none"),
])
def test_plan_skips_the_azure_cli_floor_leg_first(tmp_path, left, expected):
    environment = _step(PLAN)["env"]
    budget, reserve = 240, int(environment["RESERVE_MIN"])
    github_output = tmp_path / "github-output"
    started = int(time.time()) - (budget - reserve - left) * 60 + 30
    result = run_script(_step(PLAN)["run"], tmp_path, {
        **{key: str(value) for key, value in environment.items() if key.endswith("_MIN")},
        "JOB_BUDGET_MIN": str(budget),
        "JOB_START_EPOCH": str(started),
        "RUN_ID": "41544427301",
        "RUN_ATTEMPT": "2",
        "CELL": "2609-disabled-Sta ble/x",
        "GITHUB_OUTPUT": bash_path(github_output),
    })
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = dict(line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines())
    assert (outputs["reader"], outputs["deploy"], outputs["floor"]) == expected
    assert outputs["capture-id"] == "41544427301-2-2609-disabled-Sta-ble-x"
    assert result.stdout.count("::notice::") == list(expected).count("false")


# Deployment record ownership ---------------------------------------------------------


def test_capture_names_are_bound_to_the_run_attempt_cell_and_leg():
    plan = _step(PLAN)
    assert plan["env"]["RUN_ID"] == "${{ github.run_id }}"
    assert plan["env"]["RUN_ATTEMPT"] == "${{ github.run_attempt }}"
    assert plan["env"]["CELL"] == "${{ matrix.aio-release }}-${{ matrix.secret-sync-mode }}-${{ matrix.opcua-mode }}"
    assert 'echo "capture-id=$RUN_ID-$RUN_ATTEMPT-$cell"' in plan["run"]
    for name, leg in ((IDENTITIES["deploy"][1], "deploy"), (FLOOR_PROBE, "floor")):
        probe = _step(name)
        assert probe["env"]["CAPTURE_ID"] == f"${{{{ steps.probe-budget.outputs.capture-id }}}}-{leg}"
        assert '--capture-fail --fail-capture-id "$CAPTURE_ID"' in probe["run"]
        assert f'--fail-ledger "{PRIVATE}/{leg}-ledger.jsonl"' in probe["run"]
    assert not PRIVATE.startswith(_step(UPLOAD)["with"]["path"].replace("${{ runner.temp }}", "$RUNNER_TEMP"))
    remove = _step(REMOVE_RECORDS)
    assert remove["env"]["CAPTURE_ID"] == "${{ steps.probe-budget.outputs.capture-id }}"
    assert remove["if"] == "always() && steps.probe-budget.outcome == 'success'"
    assert "deployment group list" not in remove["run"]


FAKE_AZ_DELETE = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
name="" previous=""
for argument in "$@"; do
  [[ "$previous" == "--name" ]] && name="$argument"
  previous="$argument"
done
if [[ "$1 $2 $3" == "deployment group show" ]]; then
  count=$(( $(cat "$FAKE_DIR/$name.shows" 2>/dev/null || echo 0) + 1 ))
  echo "$count" > "$FAKE_DIR/$name.shows"
  if [[ "$name" == "$LATE_NAME" ]] && (( count < 2 )); then
    echo "ERROR: (DeploymentNotFound) Deployment '$name' could not be found." >&2
    exit 3
  fi
  exit 0
fi
if [[ "$name" == "$FAIL_NAME" ]]; then
  echo "ERROR: (AuthorizationFailed) The client 'svc-deploy' cannot delete /subscriptions/$AZURE_SUBSCRIPTION_ID/resourceGroups/$RG" >&2
  exit 1
fi
"""
BASE = "isp-41544427301-2-2609-disabled-Stable"


def _cleanup(tmp_path, ledgers, fail_name="none", late_name="none"):
    _python_shim(tmp_path)
    write_executable(tmp_path / "bin" / "az", FAKE_AZ_DELETE)
    private = tmp_path / "installed-state-probe-private"
    private.mkdir()
    for label, entries in ledgers.items():
        (private / f"{label}-ledger.jsonl").write_text(
            "\n".join(json.dumps(entry) for entry in entries) + "\nnot json\n", encoding="utf-8"
        )
    result = run_script(_step(REMOVE_RECORDS)["run"], tmp_path, {
        "AZURE_SUBSCRIPTION_ID": SUB,
        "RG": "rg-probe",
        "CAPTURE_ID": BASE.removeprefix("isp-"),
        "RETRY_ROUNDS": _step(REMOVE_RECORDS)["env"]["RETRY_ROUNDS"],
        "RETRY_SECONDS": "0",
        "RUNNER_TEMP": bash_path(tmp_path),
        "FAIL_NAME": fail_name,
        "LATE_NAME": late_name,
        "FAKE_DIR": bash_path(private),
        "FAKE_LOG": bash_path(tmp_path / "az.log"),
    })
    assert result.returncode == 0, result.stdout + result.stderr
    log = tmp_path / "az.log"
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, [" ".join(call.split()[:3] + [call.split("--name ")[1].split()[0]]) for call in calls]


def test_record_cleanup_handles_only_the_unconfirmed_names_this_attempt_recorded(tmp_path):
    confirmed, unconfirmed, floor = f"{BASE}-deploy-parameters", f"{BASE}-deploy-existing", f"{BASE}-floor-existing"
    result, calls = _cleanup(tmp_path, {
        "deploy": [
            {"name": confirmed, "state": "submitted"},
            {"name": confirmed, "state": "absent"},
            {"name": unconfirmed, "state": "submitted"},
            {"name": "isp-41544427301-1-2609-disabled-Stable-deploy-existing", "state": "submitted"},
            {"name": "isp-99999999999-2-2609-disabled-Stable-deploy-existing", "state": "submitted"},
            {"name": f"{BASE}-reader-existing", "state": "submitted"},
            {"name": f"{BASE}-deploy-existing; rm -rf /", "state": "submitted"},
        ],
        "floor": [{"name": floor, "state": "submitted"}],
    }, fail_name=floor)
    # A deletion that fails is retried in each of the three rounds.
    assert calls == [
        f"deployment group show {unconfirmed}", f"deployment group delete {unconfirmed}",
        *[call for _ in range(3) for call in (f"deployment group show {floor}", f"deployment group delete {floor}")],
    ]
    assert result.stdout.strip() == (
        "Deleted 1 recorded state probe deployment record(s). 1 recorded name(s) remain unconfirmed."
    )
    for value in (SUB, "rg-probe", "svc-deploy", BASE):
        assert value not in result.stdout + result.stderr


def test_record_cleanup_deletes_a_record_that_appears_after_the_first_check(tmp_path):
    late = f"{BASE}-deploy-parameters"
    result, calls = _cleanup(tmp_path, {"deploy": [{"name": late, "state": "submitted"}]}, late_name=late)
    assert calls == [
        f"deployment group show {late}", f"deployment group show {late}", f"deployment group delete {late}",
    ]
    assert result.stdout.strip() == (
        "Deleted 1 recorded state probe deployment record(s). 0 recorded name(s) remain unconfirmed."
    )


def test_record_cleanup_without_a_ledger_calls_nothing(tmp_path):
    result, calls = _cleanup(tmp_path, {})
    assert calls == []
    assert "Deleted 0 recorded" in result.stdout


# Public output -----------------------------------------------------------------------


FAKE_OIDC = r'''#!/usr/bin/env bash
printf '{"count": 1, "value": "%s"}' "$FAKE_JWT"
'''
FAKE_JQ = r'''#!/usr/bin/env bash
sed -E 's/.*"value": *"([^"]*)".*/\1/'
'''
FAKE_AZ_LOGIN = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
if [[ "$1" == "login" ]]; then
  cat > "$FAKE_STDIN"
  echo "ERROR: AADSTS700016: Application '$CLIENT_ID' was not found in '$TENANT_ID' for $(cat "$FAKE_STDIN")" >&2
  exit "$FAKE_LOGIN_STATUS"
fi
'''


@pytest.mark.parametrize("status", [0, 1], ids=["signed-in", "refused"])
def test_floor_login_masks_the_token_and_passes_it_on_stdin(tmp_path, status):
    step = _step(FLOOR_LOGIN)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_executable(bin_dir / "curl", FAKE_OIDC)
    write_executable(bin_dir / "jq", FAKE_JQ)
    write_executable(tmp_path / "az", FAKE_AZ_LOGIN)
    client, tenant = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb", "cccccccc-4444-5555-6666-dddddddddddd"
    result = run_script(step["run"], tmp_path, {
        "AZ": bash_path(tmp_path / "az"),
        "CLIENT_ID": client,
        "TENANT_ID": tenant,
        "AZURE_SUBSCRIPTION_ID": SUB,
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example/request?x=1",
        "RUNNER_TEMP": bash_path(tmp_path),
        "FAKE_JWT": JWT,
        "FAKE_LOG": bash_path(tmp_path / "az.log"),
        "FAKE_STDIN": bash_path(tmp_path / "stdin.log"),
        "FAKE_LOGIN_STATUS": str(status),
    })
    assert result.returncode == status, result.stdout + result.stderr
    output = result.stdout.splitlines()
    assert output[0] == f"::add-mask::{JWT}"
    assert JWT not in "\n".join(output[1:]) + result.stderr
    assert (tmp_path / "stdin.log").read_text(encoding="utf-8") == JWT
    calls = (tmp_path / "az.log").read_text(encoding="utf-8")
    assert JWT not in calls
    assert "--federated-token @- --output none --only-show-errors" in calls
    for value in (client, tenant, SUB, "AADSTS"):
        assert value not in result.stdout + result.stderr
    if status:
        assert "::warning::The Azure CLI floor leg could not sign in. Its output stays on the runner." in result.stdout
    assert step["run"].index('echo "::add-mask::$token"') < step["run"].index('"$AZ" login')


FAKE_PYTHON = r'''#!/usr/bin/env bash
[[ "$1 $2" == "-m venv" ]] || exit 9
mkdir -p "$3/bin"
cat > "$3/bin/python" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_LOG"
echo "pip error near https://pkgs.example/simple/ for $AZURE_SUBSCRIPTION_ID" >&2
exit "$FAKE_PIP_STATUS"
EOF
cat > "$3/bin/az" <<'EOF'
#!/usr/bin/env bash
printf 'az %s\n' "$*" >> "$FAKE_LOG"
printf '%s\n' "$FAKE_AZ_VERSION"
echo "WARNING: config in /home/runner/work/_temp for $AZURE_SUBSCRIPTION_ID" >&2
EOF
chmod +x "$3/bin/python" "$3/bin/az"
'''


@pytest.mark.parametrize(("pip_status", "installed", "status"), [
    pytest.param(0, MINIMUM_AZURE_CLI_VERSION, 0, id="floor"),
    pytest.param(0, "2.81.0", 1, id="other-version"),
    pytest.param(1, MINIMUM_AZURE_CLI_VERSION, 1, id="install-failed"),
])
def test_floor_install_requires_the_exact_version_and_keeps_its_output_private(
    tmp_path, pip_status, installed, status,
):
    python = tmp_path / "python"
    write_executable(python, FAKE_PYTHON)
    github_output = tmp_path / "github-output"
    result = run_script(_step(FLOOR_INSTALL)["run"], tmp_path, {
        "AZURE_CLI_FLOOR": MINIMUM_AZURE_CLI_VERSION,
        "AZURE_SUBSCRIPTION_ID": SUB,
        "PYTHON": bash_path(python),
        "RUNNER_TEMP": bash_path(tmp_path),
        "GITHUB_OUTPUT": bash_path(github_output),
        "FAKE_AZ_VERSION": installed,
        "FAKE_PIP_STATUS": str(pip_status),
        "FAKE_LOG": bash_path(tmp_path / "calls.log"),
    })
    assert result.returncode == status, result.stdout + result.stderr
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()
    assert calls[0] == f"-m pip install --disable-pip-version-check --no-input --quiet azure-cli=={MINIMUM_AZURE_CLI_VERSION}"
    for value in (SUB, "pkgs.example", "_temp", "2.81.0"):
        assert value not in result.stdout + result.stderr
    if status == 0:
        assert calls[1] == 'az version --query "azure-cli" --output tsv --only-show-errors'
        assert github_output.read_text(encoding="utf-8").strip() == f"az={bash_path(tmp_path)}/azure-cli-floor/bin/az"
    else:
        assert not github_output.exists()
        assert result.stdout.startswith("::warning::")


FAKE_PYTEST = rf'''#!/usr/bin/env bash
echo "E   AssertionError: '/subscriptions/{SUB}/resourceGroups/rg-probe' != 'principal 99999999-8888'"
exit 1
'''


@pytest.mark.parametrize("probe", [True, False], ids=["probe", "regular"])
def test_a_probe_run_keeps_pytest_output_on_the_runner(tmp_path, probe):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_executable(bin_dir / "pytest", FAKE_PYTEST)
    result = run_script(_step(TESTS)["run"], tmp_path, {
        "PROBE_INSTALLED_STATE": "true" if probe else "false",
        "PYTEST_PATHS": "tests/integration/test_aio_install_manifest.py",
        "AIO_RELEASE": "2609",
        "SECRET_SYNC_MODE": "disabled",
        "E2E_OPCUA_MODE": "Stable",
        "RUNNER_TEMP": bash_path(tmp_path),
    })
    assert result.returncode == 1
    assert (SUB in result.stdout) is not probe
    if probe:
        assert result.stdout.strip() == (
            "::error::The E2E integration tests failed. The probe summary names the failed tests."
        )
        assert SUB in (tmp_path / "installed-state-probe-private" / "pytest.log").read_text(encoding="utf-8")


def test_a_probe_run_uploads_no_junit():
    workflow = _workflow()
    uploads = [
        step for step in _steps()
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and str(step.get("with", {}).get("path", "")).startswith("e2e-results-")
    ]
    assert len(uploads) == 2
    for probe in (True, False):
        contexts = {
            "inputs": dispatch_inputs(workflow, {"probe-installed-state": probe}),
            "needs": {"prep": {"outputs": {"published-mode": "false", "upgrade-to": "2610"}}},
            "matrix": {"aio-release": "2609"},
        }
        assert [truthy(evaluate(step["if"], contexts)) for step in uploads] == [not probe, not probe]


@pytest.mark.parametrize(("probe", "refused"), [("true", True), ("false", False)])
def test_prep_refuses_a_probe_run_with_an_upgrade_phase(probe, refused):
    result = _parse_inputs(
        INPUT_PROBE_INSTALLED_STATE=probe, INPUT_RG="rg-probe", INPUT_UPGRADE_TO="2610",
        INPUT_TESTS="aio-install,aio-upgrade",
    )
    assert (result.returncode != 0) is refused, result.stdout + result.stderr
    assert ("probe-installed-state runs without an upgrade phase" in result.stderr) is refused


def test_the_summary_reports_each_leg_from_its_step_and_plan():
    summary = _step(SUMMARY)
    for label, (name, env) in {
        "reader": (IDENTITIES["reader"][1], "READER"),
        "deploy": (IDENTITIES["deploy"][1], "DEPLOY"),
        "floor": (FLOOR_PROBE, "FLOOR"),
    }.items():
        assert summary["env"][f"{env}_OUTCOME"] == f"${{{{ steps.{_step(name)['id']}.outcome }}}}"
        assert summary["env"][f"{env}_PLANNED"] == f"${{{{ steps.probe-budget.outputs.{label} }}}}"
    labels = re.findall(r'--leg (\S+) "\$(\w+)_OUTCOME" "\$\2_PLANNED"', summary["run"])
    assert [label for label, _ in labels] == ["reader", "deploy", "deploy-azure-cli-floor"]
    assert _step(FLOOR_PROBE)["env"]["PROBE_IDENTITY"] == "deploy-azure-cli-floor"
    assert '| tee -a "$GITHUB_STEP_SUMMARY"' in summary["run"]
    assert summary["continue-on-error"] is True


def test_the_floor_leg_probes_with_the_declared_minimum_azure_cli():
    python, install, login, probe = (_step(name) for name in LEGS["floor"])
    assert install["env"]["AZURE_CLI_FLOOR"] == MINIMUM_AZURE_CLI_VERSION
    assert python["uses"].startswith("actions/setup-python@")
    assert python["with"]["update-environment"] is False
    assert [step["if"] for step in (install, login, probe)] == [
        f"steps.{python['id']}.outcome == 'success'",
        f"steps.{install['id']}.outcome == 'success'",
        f"steps.{login['id']}.outcome == 'success'",
    ]
    assert all(step["continue-on-error"] is True for step in (python, install, login, probe))
    folder = install["env"]["AZURE_CONFIG_DIR"]
    assert folder.startswith("${{ runner.temp }}/")
    assert login["env"]["AZURE_CONFIG_DIR"] == probe["env"]["AZURE_CONFIG_DIR"] == folder
    assert folder not in {_step(probe_name)["env"]["AZURE_CONFIG_DIR"] for _, probe_name, _ in IDENTITIES.values()}
    assert login["env"]["CLIENT_ID"] == "${{ secrets.E2E_DEPLOY_CLIENT_ID }}"
    assert login["env"]["AZ"] == probe["env"]["AZ"] == f"${{{{ steps.{install['id']}.outputs.az }}}}"
    assert 'python -I tests/e2e/installed_state_probe.py --az "$AZ"' in probe["run"]


@pytest.mark.parametrize(("listed", "status", "output"), [
    pytest.param("aio-abc12\n", 0, "instance-name=aio-abc12", id="one"),
    pytest.param("", 1, None, id="none"),
    pytest.param("aio-one\naio-two\n", 1, None, id="two"),
    pytest.param("AIO_one\n", 1, None, id="not-a-dns-label"),
])
def test_probe_target_requires_one_instance_named_as_a_dns_label(tmp_path, listed, status, output):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_executable(
        bin_dir / "kubectl",
        '#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "$FAKE_KUBECTL_LOG"\nprintf "%s" "$FAKE_INSTANCES"\n',
    )
    github_output = tmp_path / "github-output"
    result = run_script(_step(TARGET)["run"], tmp_path, {
        "FAKE_INSTANCES": listed,
        "FAKE_KUBECTL_LOG": bash_path(tmp_path / "kubectl.log"),
        "GITHUB_OUTPUT": bash_path(github_output),
        "RUNNER_TEMP": bash_path(tmp_path),
    })
    assert result.returncode == status, result.stdout + result.stderr
    arguments = (tmp_path / "kubectl.log").read_text(encoding="utf-8")
    assert "get instance.iotoperations.azure.com --all-namespaces" in arguments
    assert "--kubeconfig /etc/rancher/k3s/k3s.yaml" in arguments
    if output:
        assert github_output.read_text(encoding="utf-8").strip() == output
        assert "::add-mask::aio-abc12" in result.stdout
    else:
        assert not github_output.exists()
        assert "::warning::" in result.stdout
