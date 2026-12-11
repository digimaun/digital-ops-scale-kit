"""A Site key close to a setting the content declares warns once templates compile."""

import json
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from siteops import cli
from siteops.compilation import TemplateCompilationSession
from siteops.diagnostics import REGISTRY, SITE_PATH_NEAR_MISS, public_entry, recording_warnings
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanIntent, PlanStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "interface-workspace"


def _site(name="plant-a", **fields):
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": name,
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": f"rg-{name}",
        "location": "eastus", "labels": {"environment": "dev"}, **fields,
    }


def _write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    shutil.copytree(FIXTURE, workspace)
    return workspace


def _near_misses(root, caplog, intent=PlanIntent.EXECUTABLE):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="siteops"):
        result = Orchestrator(root).build_plan(root / "manifests" / "widget.yaml", intent=intent)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    return [record.getMessage() for record in caplog.records if "Did you mean" in record.getMessage()]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("key,suggestion", [
    ("skipAllWidgetGrant", "parameters.skipAllWidgetGrants"),
    ("skipAlWidgetGrant", "parameters.skipAllWidgetGrants"),
    ("SKIPALLWIDGETGRANTS", "parameters.skipAllWidgetGrants"),
    ("skipVaultWidgetGrants", "parameters.skipVaultWidgetGrant"),
    ("skipvaultwidgetgrants", "parameters.skipVaultWidgetGrant"),
    ("skipWidgetGrants", "parameters.skipVaultWidgetGrant"),
])
def test_a_close_key_warns_with_the_declared_name(root, caplog, key, suggestion):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={key: True}))
    assert _near_misses(root, caplog) == [
        f"Site 'plant-a' sets parameters.{key}, which no template accepts. Did you mean {suggestion}?",
    ]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("parameters,properties", [
    pytest.param({"skipAlWidgtGrant": True}, {}, id="distance three"),
    pytest.param({}, {"skipAllWidgetGrant": True}, id="another container"),
    pytest.param({"skipAllWidgetGrants": True, "skipVaultWidgetGrant": False}, {}, id="listed names"),
    pytest.param({"skipWidgetGrant": True}, {}, id="renamed name"),
    pytest.param({"widgetSize": 2, "widgetName": "x"}, {}, id="unrelated accepted keys"),
])
def test_other_keys_stay_quiet(root, caplog, parameters, properties):
    fields = {"parameters": parameters, "properties": properties}
    if parameters.get("skipAllWidgetGrants"):
        fields["requiredFeatures"] = ["example.widget-control/v1"]
    _write(root / "sites" / "plant-a.yaml", _site(**fields))
    assert _near_misses(root, caplog) == []


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_key_that_a_template_accepts_stays_quiet(root, caplog):
    template = root / "templates" / "widget.template.json"
    document = json.loads(template.read_text(encoding="utf-8"))
    document["parameters"]["skipAllWidgetGrant"] = {"type": "bool", "defaultValue": False}
    template.write_text(json.dumps(document), encoding="utf-8")
    _write(root / "sites" / "plant-a.yaml", _site(parameters={"skipAllWidgetGrant": True}))
    assert _near_misses(root, caplog) == []


@pytest.mark.usefixtures("deterministic_local_tools")
def test_validation_and_a_description_never_warn(root, caplog):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={"skipAllWidgetGrant": True}))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert Orchestrator(root).validate(root / "manifests" / "widget.yaml").diagnostics == ()
    assert "Did you mean" not in caplog.text
    assert _near_misses(root, caplog, PlanIntent.DESCRIBE) == []


@pytest.mark.usefixtures("deterministic_local_tools")
def test_each_site_and_key_warns_once(root):
    _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate",
                                           "parameters": {"skipAllWidgetGrant": True}})
    for name in ("plant-a", "plant-b"):
        _write(root / "sites" / f"{name}.yaml", _site(name, inherits="fleet.yaml",
                                                      parameters={"skipAllWidgetGrant": False}))
    with recording_warnings() as recorder:
        orchestrator = Orchestrator(root)
        result = orchestrator.build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert [(item["code"], item.get("occurrences")) for item in recorder.documents()] == [(SITE_PATH_NEAR_MISS, 2)]


class _Bicep:
    """Compile Bicep through the injected command runner, failing a source that asks to."""

    def __call__(self, argv, timeout):
        if argv[1:] == ("version", "--output", "json"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"azure-cli": "2.87.0"}), stderr="")
        if argv[1:] == ("bicep", "version"):
            return subprocess.CompletedProcess(argv, 0, stdout="Bicep CLI version 0.45.15 (test)", stderr="")
        assert argv[1:3] == ("bicep", "build"), argv
        source = Path(argv[argv.index("--file") + 1]).read_text(encoding="utf-8")
        if "// fail" in source:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Error BCP000: fixture failure")
        parameters = {
            name: {"type": kind, "nullable": True}
            for name, kind in re.findall(r"^param\s+(\w+)\s+(\w+)", source, re.MULTILINE)
        }
        Path(argv[argv.index("--outfile") + 1]).write_text(json.dumps({
            "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
            "contentVersion": "1.0.0.0", "parameters": parameters, "resources": [],
        }), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


@pytest.fixture
def bicep(root, tmp_path, monkeypatch):
    session = TemplateCompilationSession(command_runner=_Bicep(), tool_resolver=lambda name: str(tmp_path / name))
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: session)
    manifest = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    manifest["steps"][0]["template"] = "templates/widget.bicep"
    _write(root / "manifests" / "widget.yaml", manifest)
    return root / "templates" / "widget.bicep"


def test_a_compiled_bicep_template_quiets_the_keys_it_accepts(root, bicep, caplog):
    bicep.write_text("param skipAllWidgetGrants bool\nparam skipAllWidgetGrant bool\n", encoding="utf-8")
    _write(root / "sites" / "plant-a.yaml", _site(parameters={"skipAllWidgetGrant": True, "skipVaultWidgetGrants": 1}))
    assert _near_misses(root, caplog) == [
        "Site 'plant-a' sets parameters.skipVaultWidgetGrants, which no template accepts. "
        "Did you mean parameters.skipVaultWidgetGrant?",
    ]


def test_a_site_whose_template_did_not_compile_is_not_checked(root, bicep, caplog):
    bicep.write_text("// fail\nparam skipAllWidgetGrants bool\n", encoding="utf-8")
    _write(root / "sites" / "plant-a.yaml", _site(parameters={"skipAllWidgetGrant": True}))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="siteops"):
        result = Orchestrator(root).build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.INVALID
    assert "Did you mean" not in caplog.text


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("marker", ["TF_BUILD", "GITHUB_ACTIONS"])
def test_the_published_warning_carries_registry_text_only(root, monkeypatch, capsys, caplog, marker):
    monkeypatch.delenv("SITEOPS_REDACT_OUTPUT", raising=False)
    monkeypatch.setenv(marker, "True")
    _write(root / "sites" / "FactoryBlue.yaml", _site("FactoryBlue", parameters={"skipAllWidgetGrant": True}))
    monkeypatch.setattr(sys, "argv", ["siteops", "-w", str(root), "plan", "manifests/widget.yaml", "--output", "json"])
    with caplog.at_level(logging.INFO, logger="siteops"), pytest.raises(SystemExit) as stopped:
        cli.main()
    captured = capsys.readouterr()
    assert stopped.value.code == 0, captured.err
    published = captured.out + captured.err + caplog.text
    assert "FactoryBlue" not in published and "skipAllWidgetGrant" not in published
    (record,) = [item for item in json.loads(captured.out)["diagnostics"] if item["code"] == SITE_PATH_NEAR_MISS]
    entry = public_entry(REGISTRY[SITE_PATH_NEAR_MISS].member, "site")
    assert (record["severity"], record["summary"], record["guidance"]) == ("warning", entry.summary, entry.guidance)
