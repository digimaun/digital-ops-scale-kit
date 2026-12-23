# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Unit tests for the `type: read` step: its grammar, validation and features."""

import inspect
import io
import json
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from siteops.arm_resources import _ERROR_TEXT, LIST_DEFINITIONS, ArmResourceError
from siteops.cli import main
from siteops.diagnostics import REGISTRY, ContentError, ProviderFailure, provider_document
from siteops.executor import DeploymentResult, ReadResult
from siteops.models import (
    NEWER_ENGINE_HINT,
    READ_LISTS,
    Manifest,
    ReadCluster,
    ReadStep,
    Site,
    _parse_inline_step,
)
from siteops.orchestrator import Orchestrator, _TargetExecutionState
from siteops.planning import (
    CapabilityKind,
    DataReference,
    InputStatus,
    LiteralValue,
    OperationIdentity,
    OperationKind,
    OutputValue,
    PlanDisposition,
    PlanExecutionMode,
    PlanIntent,
    PlanProjection,
    ReadOperation,
    SkipReasonCode,
    render_plain_plan,
    serialize_plan,
)
from siteops.reporting import TextProgressReporter, render_plain_run, serialize_run_json
from siteops.results import (
    OperationStatus,
    OutcomeReasonCode,
    ProgressEvent,
    ProgressEventKind,
    RunStatus,
)
from siteops.workspace_compatibility import READ_STEPS_FEATURE
from tests.diagnostic_helpers import reproduction
from tests.scripted_azure_cli import ORIGIN, ScriptedAzureCli, cloud
from tests.test_content_diagnostics import _adapter

SUBSCRIPTION = "00000000-0000-0000-0000-000000000000"
CLUSTER_ID = (
    f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-munich/providers/Microsoft.Kubernetes/connectedClusters/arc"
)


def _read(**overrides):
    """A minimal valid read step, with overrides. A value of None removes the key."""
    data = {"name": "inspect", "type": "read", "list": "arc-cluster-extensions", "arc": {"name": "arc"}}
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


def _refusal(data) -> ContentError:
    with pytest.raises(ContentError) as error:
        _parse_inline_step(data, Path("m.yaml"), 0)
    return error.value


class TestReadStepParse:
    @pytest.mark.parametrize("arc", [
        {"name": "{{ site.parameters.clusterName }}"},
        {"name": "arc", "resourceGroup": "{{ site.resourceGroup }}"},
        {"id": CLUSTER_ID},
        {"id": "{{ steps.resolve.outputs.clusterId }}"},
    ], ids=["name", "name-and-group", "id", "id-from-output"])
    def test_each_arc_form_loads(self, arc):
        step = _parse_inline_step(_read(arc=arc), Path("m.yaml"), 0)
        assert isinstance(step, ReadStep)
        assert step.list_name == "arc-cluster-extensions"
        assert step.arc == ReadCluster(arc.get("name"), arc.get("resourceGroup"), arc.get("id"))
        assert step.filter is None

    def test_filter_fields_keep_one_order(self):
        step = _parse_inline_step(
            _read(filter={"name": "aio", "extensionType": "microsoft.iotoperations"}), Path("m.yaml"), 0,
        )
        assert list(step.filter.items()) == [("extensionType", "microsoft.iotoperations"), ("name", "aio")]

    @pytest.mark.parametrize("missing", ["list", "arc"])
    def test_list_and_arc_are_required(self, missing):
        error = _refusal(_read(**{missing: None}))
        assert error.diagnostic.code == "content.required-field-missing"
        assert str(error) == "Step 'inspect' (type: read) in 'm.yaml' requires `list` and `arc`."

    def test_an_unknown_list_names_the_supported_ones(self):
        error = _refusal(_read(list="arc-cluster-extension"))
        assert error.diagnostic.code == "content.read-step-invalid"
        assert str(error) == (
            "Step 'inspect' (type: read) in 'm.yaml' has unknown list `arc-cluster-extension`. "
            "Did you mean `arc-cluster-extensions`? Supported: arc-cluster-extensions. " + NEWER_ENGINE_HINT
        )

    @pytest.mark.parametrize(("overrides", "message"), [
        ({"list": ["arc-cluster-extensions"]}, "must set `list` to text"),
        ({"arc": "arc"}, "must set `arc` to a mapping with `name` or `id`."),
        ({"arc": ["name", "id"]}, "must set `arc` to a mapping with `name` or `id`."),
        ({"arc": {"name": 7}}, "must set `arc.name` to text."),
        ({"filter": "microsoft.iotoperations"}, "must set `filter` to a mapping"),
    ], ids=["list", "arc-text", "arc-list", "arc-value", "filter"])
    def test_a_field_of_the_wrong_type_is_refused(self, overrides, message):
        error = _refusal(_read(**overrides))
        assert error.diagnostic.code == "content.invalid-type"
        assert message in str(error)

    @pytest.mark.parametrize(("arc", "message"), [
        ({}, "needs `arc.name` or `arc.id`."),
        ({"resourceGroup": "rg"}, "needs `arc.name` or `arc.id`."),
        ({"id": CLUSTER_ID, "name": "arc"}, "gives `arc.id` with `arc.name` or `arc.resourceGroup`."),
        ({"id": CLUSTER_ID, "resourceGroup": "rg"}, "gives `arc.id` with `arc.name` or `arc.resourceGroup`."),
        ({"name": "{{ steps.resolve.outputs.name }}"}, "sets `arc.name` from a step output."),
        ({"name": "arc", "resourceGroup": "{{ steps.resolve.outputs.group }}"},
         "sets `arc.resourceGroup` from a step output."),
        ({"id": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/Microsoft.Kubernetes/"
                "connectedClusters/{{ steps.resolve.outputs.name }}"},
         "builds `arc.id` from part of a step output."),
    ], ids=["empty", "group-only", "id-and-name", "id-and-group", "name-output", "group-output", "id-partial"])
    def test_an_arc_the_read_cannot_use_is_refused(self, arc, message):
        error = _refusal(_read(arc=arc))
        assert error.diagnostic.code == "content.read-step-invalid"
        assert message in str(error)

    def test_an_empty_arc_value_is_refused(self):
        error = _refusal(_read(arc={"name": " "}))
        assert error.diagnostic.code == "content.required-value-empty"
        assert "gives an empty `arc.name`." in str(error)

    @pytest.mark.parametrize("filter_values", [
        None, {}, {"name": "{{ site.parameters.extensionName }}"}, {"name": " aio"}, {"extensionType": 3},
        {"name": ""},
    ], ids=["null", "empty", "reference", "spaces", "number", "blank"])
    def test_a_filter_that_is_not_literal_text_is_refused(self, filter_values):
        data = _read()
        data["filter"] = filter_values
        error = _refusal(data)
        assert error.diagnostic.code == "content.read-step-invalid"
        assert "filter" in str(error)

    def test_a_step_built_in_python_meets_the_same_rules(self):
        arc = ReadCluster(name="arc", resource_id=CLUSTER_ID)
        with pytest.raises(ContentError) as error:
            ReadStep(name="inspect", list_name="arc-cluster-extensions", arc=arc)
        assert error.value.diagnostic.code == "content.read-step-invalid"
        assert str(error.value).startswith("Step 'inspect' (type: read) gives `arc.id`")

    def test_a_malformed_site_reference_in_arc_is_refused_at_load(self, tmp_path):
        path = tmp_path / "m.yaml"
        path.write_text(yaml.safe_dump({
            "name": "m", "sites": ["s"], "steps": [_read(arc={"name": "{{ site.parameters.cluster name }}"})],
        }), encoding="utf-8")
        with pytest.raises(ContentError, match="is not a valid reference"):
            Manifest.from_file(path, workspace_root=tmp_path)


class TestReadStepFeature:
    def test_a_read_step_needs_the_read_steps_feature(self, tmp_path):
        (tmp_path / "partial.yaml").write_text(yaml.safe_dump({"name": "p", "steps": [_read()]}), encoding="utf-8")
        path = tmp_path / "m.yaml"
        path.write_text(yaml.safe_dump({"name": "m", "sites": ["s"], "steps": [{"include": "partial.yaml"}]}),
                        encoding="utf-8")
        assert Manifest.from_file(path, workspace_root=tmp_path).needed_features() == (READ_STEPS_FEATURE,)

    def test_a_manifest_built_in_python_needs_it_too(self):
        step = ReadStep(name="inspect", list_name="arc-cluster-extensions", arc=ReadCluster(name="arc"))
        assert Manifest(name="m", description="", sites=["s"], steps=[step]).needed_features() == (
            READ_STEPS_FEATURE,
        )


_RESOLVE = {"name": "resolve", "template": "templates/resolve.json"}


def _site(name="munich", resource_group="rg-munich", **extra):
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": name, "subscription": SUBSCRIPTION,
        "location": "germanywestcentral", **({"resourceGroup": resource_group} if resource_group else {}),
        **extra,
    }


def _workspace(tmp_workspace: Path, steps: list[dict], *sites: dict) -> Path:
    for site in sites or (_site(parameters={"clusterName": "arc"}),):
        (tmp_workspace / "sites" / f"{site['name']}.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
    (tmp_workspace / "templates" / "resolve.json").write_text(
        '{"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#", '
        '"contentVersion": "1.0.0.0", "resources": [], "outputs": {"clusterId": {"type": "string", "value": "x"}, '
        '"name": {"type": "string", "value": "x"}, "clusters": {"type": "array", "value": []}, '
        '"cluster": {"type": "object", "value": {}}}}', encoding="utf-8",
    )
    path = tmp_workspace / "manifests" / "read.yaml"
    path.write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Manifest", "name": "read",
        "sites": [site["name"] for site in sites or (_site(),)], "steps": steps,
    }), encoding="utf-8")
    return path


def _validation(tmp_workspace: Path, steps: list[dict], *sites: dict) -> list[tuple[str, str]]:
    path = _workspace(tmp_workspace, steps, *sites)
    return [(issue.code, issue.private_detail) for issue in Orchestrator(tmp_workspace).validate(path).diagnostics]


class TestReadStepValidation:
    @pytest.mark.parametrize("arc", [
        {"name": "{{ site.parameters.clusterName }}"},
        {"name": "arc", "resourceGroup": "RG-Munich"},
        {"id": "/subscriptions/{{ site.subscription }}/resourceGroups/{{ site.resourceGroup }}/providers/"
               "microsoft.kubernetes/connectedclusters/{{ site.parameters.clusterName }}"},
        {"id": CLUSTER_ID.replace("rg-munich", "RG-MUNICH")},
    ], ids=["name", "group-in-another-case", "id-from-site", "id-in-another-case"])
    def test_a_cluster_in_the_sites_group_passes(self, tmp_workspace, arc):
        site = _site(parameters={"clusterName": "arc"})
        assert _validation(tmp_workspace, [_read(arc=arc)], site) == []

    @pytest.mark.parametrize(("arc", "message"), [
        ({"name": "arc", "resourceGroup": "rg-other"},
         "Step 'inspect' (type: read) gives `arc.resourceGroup` 'rg-other' for Site 'munich', whose resource group "
         "is 'rg-munich'. A read step reads an Arc cluster in the Site's resource group, so leave out "
         "`arc.resourceGroup` or give 'rg-munich'."),
        ({"name": "rg-munich/arc"}, "gives `arc.name` 'rg-munich/arc' for Site 'munich', which is not a single name."),
        ({"id": CLUSTER_ID.replace("rg-munich", "rg-other")},
         "which is not an Arc cluster in the Site's subscription and resource group 'rg-munich'."),
        ({"id": CLUSTER_ID.replace(SUBSCRIPTION, SUBSCRIPTION.replace("0", "1"))},
         "which is not an Arc cluster in the Site's subscription"),
        ({"id": CLUSTER_ID.replace("Microsoft.Kubernetes/connectedClusters", "Microsoft.Compute/virtualMachines")},
         "which is not an Arc cluster in the Site's subscription"),
        ({"id": CLUSTER_ID + "/extensions/aio"}, "which is not an Arc cluster in the Site's subscription"),
    ], ids=["other-group", "name-with-slash", "id-in-other-group", "id-in-other-subscription", "id-of-other-type",
            "id-of-a-child"])
    def test_a_cluster_outside_the_sites_group_is_refused(self, tmp_workspace, arc, message):
        issues = _validation(tmp_workspace, [_read(arc=arc)], _site())
        assert [code for code, _ in issues] == ["content.read-step-invalid"]
        assert message in issues[0][1]

    @pytest.mark.parametrize(("arc", "code", "message"), [
        ({"name": "{{ site.parameters.missing }}"}, "content.read-step-invalid",
         "reads `{{ site.parameters.missing }}` in `arc.name`, which has no value for Site 'munich'. Set it on the "
         "Site, or correct the reference."),
        ({"id": CLUSTER_ID.replace("/arc", "/{{ site.parameters.missing }}")}, "content.read-step-invalid",
         "reads `{{ site.parameters.missing }}` in `arc.id`, which has no value for Site 'munich'. Set it on the "
         "Site, or correct the reference."),
        ({"name": "{{ site.parameters.cluster }}"}, "content.invalid-type",
         "reads `{{ site.parameters.cluster }}` in `arc.name`, which is not text for Site 'munich'. Write the value "
         "in quotes, or correct the reference."),
    ], ids=["unresolved", "unresolved-in-text", "not-text"])
    def test_a_site_value_the_read_cannot_use_is_refused(self, tmp_workspace, arc, code, message):
        issues = _validation(tmp_workspace, [_read(arc=arc)], _site(parameters={"cluster": ["arc"]}))
        assert issues == [(code, f"Step 'inspect' (type: read) {message}")]

    @pytest.mark.parametrize(("arc", "value", "expected"), [
        ({"name": "{{ site.parameters.cluster }}"}, float("nan"), ("content.invalid-type", "`{{ site.parameters.cluster }}` in `arc.name`, which is not text")),
        ({"id": CLUSTER_ID.replace("/arc", "/{{ site.parameters.cluster }}")}, {"arc"},
         ("content.site-set-in-text", "`arc.id`: Site 'munich' holds a set at parameters.cluster")),
    ], ids=["not-finite", "set-in-text"])
    def test_a_site_value_without_one_text_names_the_field_that_reads_it(self, tmp_workspace, arc, value, expected):
        [(code, detail)] = _validation(tmp_workspace, [_read(arc=arc)], _site(parameters={"cluster": value}))
        assert (code, expected[1] in detail) == (expected[0], True), detail

    def test_only_sites_the_step_applies_to_are_checked(self, tmp_workspace):
        step = _read(arc={"name": "arc", "resourceGroup": "rg-munich"}, when="{{ site.labels.read == 'yes' }}")
        sites = (
            _site(labels={"read": "yes"}),
            _site("berlin", "rg-berlin", labels={"read": "no"}),
            _site("fleet", None),
        )
        assert _validation(tmp_workspace, [step], *sites) == []

    def test_a_condition_that_cannot_be_compared_is_reported_once(self, tmp_workspace):
        site = _site(properties={"tiers": {"a", "b"}})
        issues = _validation(tmp_workspace, [_read(when="{{ site.properties.tiers == 'a' }}")], site)
        assert [code for code, _ in issues] == ["content.site-set-in-text"]

    def test_a_subscription_site_skips_the_read(self, tmp_workspace):
        step = ReadStep(name="inspect", list_name="arc-cluster-extensions", arc=ReadCluster(name="arc"))
        site = Site(name="fleet", subscription=SUBSCRIPTION, resource_group="", location="westus")
        assert Orchestrator(tmp_workspace)._check_step_site_compatibility(step, site) == (
            "Runs in a resource group. This Site has none."
        )

    @pytest.mark.parametrize(("producer", "after", "message"), [
        (None, False, "Step 'inspect' `arc.id` references unknown step 'resolve'"),
        ({"name": "resolve", "template": "templates/resolve.json"}, True,
         "Step 'inspect' `arc.id` references step 'resolve' which does not execute before it"),
        ({"name": "resolve", "type": "wait", "condition": {
            "type": "arm-tag", "resourceId": CLUSTER_ID, "tagKey": "k", "expectedValue": "v"}}, False,
         "Step 'inspect' (type: read) takes `arc.id` from step 'resolve', which is a wait step. Take `arc.id` "
         "from an output of an earlier deployment step, or from Site values."),
        (_read(name="resolve"), False, "takes `arc.id` from step 'resolve', which is a read step."),
    ], ids=["unknown", "later", "wait", "read"])
    def test_arc_id_takes_only_an_earlier_deployment_output(self, tmp_workspace, producer, after, message):
        read = _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"})
        steps = [read] if producer is None else [read, producer] if after else [producer, read]
        issues = _validation(tmp_workspace, steps, _site())
        assert len(issues) == 1 and message in issues[0][1]

    @pytest.mark.parametrize("arc", [
        {"id": "{{ steps.resolve.outputs.clusterId }}"}, {"id": "{{ site.parameters.clusterId }}"},
    ], ids=["authored", "from-site-values"])
    def test_arc_id_from_another_sites_deployment_is_refused(self, tmp_workspace, arc):
        steps = [{**_RESOLVE, "scope": "subscription"}, _read(arc=arc)]
        site = _site(parameters={"clusterId": "{{ steps.resolve.outputs.clusterId }}"})
        assert _validation(tmp_workspace, steps, site, _site("fleet", None)) == [(
            "content.read-step-invalid",
            "Step 'inspect' (type: read) takes `arc.id` from step 'resolve', which runs at subscription scope for "
            "another Site. Take `arc.id` from an output of an earlier deployment step that runs in the Site's "
            "resource group, or from Site values.",
        )]

    @pytest.mark.parametrize(("arc", "value", "message"), [
        ({"id": "{{ site.parameters.cluster }}"}, CLUSTER_ID[:-3] + "{{ steps.resolve.outputs.name }}",
         "Step 'inspect' (type: read) builds `arc.id` from part of a step output. Give `arc.id` as one whole "
         "`{{ steps.<step>.outputs.<name> }}` reference, or build it from Site values."),
        ({"name": "{{ site.parameters.cluster }}"}, "{{ steps.resolve.outputs.name }}",
         "Step 'inspect' (type: read) gets `arc.name` for Site 'munich' from a step output."),
    ], ids=["part-of-an-id", "name"])
    def test_a_site_value_that_holds_a_step_output_follows_the_same_rules(self, tmp_workspace, arc, value, message):
        issues = _validation(tmp_workspace, [_RESOLVE, _read(arc=arc)], _site(parameters={"cluster": value}))
        assert [code for code, _ in issues] == ["content.read-step-invalid"]
        assert issues[0][1].startswith(message)

    def test_a_site_value_may_be_one_whole_output(self, tmp_workspace, deterministic_local_tools):
        steps = [_RESOLVE, _read(arc={"id": "{{ site.parameters.cluster }}"})]
        site = _site(parameters={"cluster": "{{ steps.resolve.outputs.clusterId }}"})
        assert _plan(tmp_workspace, steps, site).executable

    @pytest.mark.parametrize(("site", "arc"), [
        (_site(), {"name": "my cluster"}),
        (_site(), {"name": "-arc"}),
        (_site("zurich", "rg-z\u00fcrich"), {"name": "arc"}),
        (_site("zurich", "rg-z\u00fcrich"), {"id": CLUSTER_ID.replace("rg-munich", "rg-z\u00fcrich")}),
    ], ids=["space", "leading-hyphen", "site-group", "id"])
    def test_plan_refuses_a_name_that_the_read_would_refuse(self, tmp_workspace, deterministic_local_tools, site, arc):
        result = _plan(tmp_workspace, [_RESOLVE, _read(arc=arc)], site)
        assert not result.executable
        [detail] = [item.detail for item in result.diagnostics if item.code == "content.read-step-invalid"]
        assert detail.endswith(
            "A read step needs the subscription's GUID, a resource group name that holds only letters A to Z, digits "
            "and `._()-` and does not end with a period, and a cluster name that starts with a letter A to Z or a "
            "digit and holds only those characters."
        )

    @pytest.mark.parametrize("arc", [
        {"name": "arc"}, {"name": "arc", "resourceGroup": "_OPS"}, {"id": CLUSTER_ID.replace("rg-munich", "_ops")},
        {"id": "{{ steps.resolve.outputs.clusterId }}"},
    ], ids=["name", "name-and-group", "id", "id-from-an-output"])
    def test_a_group_may_start_with_any_character_that_azure_allows(self, tmp_workspace, monkeypatch, azure, arc):
        owned = CLUSTER_ID.replace("rg-munich", "_ops")
        azure.lists(owned, "alpha")
        run = _Run(tmp_workspace, monkeypatch, [_RESOLVE, _read(arc=arc)], _site(resource_group="_ops"),
                   outputs={"munich": owned})
        assert run.execute()["munich", "inspect"].status is OperationStatus.SUCCEEDED

    @pytest.mark.parametrize(("arc", "message"), [
        ({"id": "not-an-arm-id"}, "gives `arc.id` 'not-an-arm-id', which is not the full ID of an Arc cluster."),
        ({"id": CLUSTER_ID.replace("Microsoft.Kubernetes/connectedClusters", "Microsoft.Compute/virtualMachines")},
         "which is not the full ID of an Arc cluster."),
        ({"name": "my cluster"}, "gives `arc.name` 'my cluster', which is not the name of an Arc cluster."),
        ({"name": "rg-munich/arc"}, "gives `arc.name` 'rg-munich/arc', which is not the name of an Arc cluster."),
        ({"name": "arc"}, None), ({"id": CLUSTER_ID}, None), ({"name": "{{ site.name }}"}, None),
        ({"id": "{{ steps.resolve.outputs.clusterId }}"}, None),
    ], ids=["id", "id-of-other-type", "name", "path", "valid-name", "valid-id", "site-value", "output"])
    def test_a_manifest_without_sites_checks_the_text_of_its_cluster(self, tmp_workspace, arc, message):
        path = _workspace(tmp_workspace, [_RESOLVE, _read(arc=arc)])
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        manifest.pop("sites")
        path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
        issues = Orchestrator(tmp_workspace).validate(path).diagnostics
        assert [issue.code for issue in issues] == ([] if message is None else ["content.read-step-invalid"])
        assert message is None or message in issues[0].private_detail

    @pytest.mark.parametrize("through_site", [False, True], ids=["authored", "through-the-site"])
    @pytest.mark.parametrize(("output", "problem"), [
        ("clusterID", "but template 'templates/resolve.json' does not declare it. Correct the name, or declare the output."),
        ("missing.id", "but template 'templates/resolve.json' does not declare it."),
        ("clusters", "which template 'templates/resolve.json' declares with type array. `arc.id` needs the text of one ID."),
        ("cluster", "which template 'templates/resolve.json' declares with type object. `arc.id` needs the text of one ID."),
        ("clusterId.id", "which template 'templates/resolve.json' declares with type string. Only an object has members."),
        # The plan checks the output's own type, and the run checks a member's.
        ("clusterId", None), ("cluster.id", None),
    ])
    def test_a_plan_checks_the_output_that_gives_the_cluster(self, tmp_workspace, deterministic_local_tools, output,
                                                             problem, through_site):
        reference = f"{{{{ steps.resolve.outputs.{output} }}}}"
        arc = {"id": "{{ site.parameters.found }}" if through_site else reference}
        result = _plan(tmp_workspace, [_RESOLVE, _read(arc=arc)], _site(parameters={"found": reference}))
        found = [item.detail for item in result.diagnostics if item.code == "content.read-step-invalid"]
        assert result.executable is (problem is None)
        assert [text.startswith(
            f"Step 'inspect' (type: read) takes `arc.id` for Site 'munich' from output '{output.split('.')[0]}' of step "
            f"'resolve', {problem}") for text in found] == ([] if problem is None else [True]), found
        assert _validation(tmp_workspace, [_RESOLVE, _read(arc=arc)], _site(parameters={"found": reference})) == []

    def test_a_plan_leaves_an_output_whose_type_it_cannot_tell_to_the_run(self, tmp_workspace,
                                                                          deterministic_local_tools):
        steps = [{**_RESOLVE, "template": "templates/unclear.json"}, _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"})]
        (tmp_workspace / "templates" / "unclear.json").write_text(json.dumps({
            "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
            "contentVersion": "1.0.0.0", "resources": [],
            "outputs": {"clusterId": {"$ref": "#/definitions/absent", "value": "x"}},
        }), encoding="utf-8")
        assert _plan(tmp_workspace, steps, _site()).executable

    @pytest.mark.parametrize(("steps", "parameters"), [
        ([{"name": "resolve", "template": "templates/resolve.json", "scope": "subscription"},
          _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"})], {}),
        ([{"name": "resolve", "template": "templates/resolve.json"},
          _read(arc={"id": "{{ site.parameters.cluster }}"})],
         {"cluster": CLUSTER_ID[:-3] + "{{ steps.resolve.outputs.name }}"}),
        ([_read(arc={"name": "my cluster"})], {}),
    ], ids=["another-site", "part-of-an-id", "unreadable-name"])
    def test_preparation_refuses_on_its_own(self, tmp_workspace, deterministic_local_tools, monkeypatch, steps,
                                            parameters):
        monkeypatch.setattr(Orchestrator, "_validate_read_step", lambda *args: ())
        result = _plan(tmp_workspace, steps, _site(parameters=parameters), _site("fleet", None))
        assert not result.executable
        assert "content.read-step-invalid" in [diagnostic.code for diagnostic in result.diagnostics]

    def test_arc_id_from_an_earlier_deployment_output_passes(self, tmp_workspace):
        steps = [
            {"name": "resolve", "template": "templates/resolve.json"},
            _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"}),
        ]
        assert _validation(tmp_workspace, steps, _site()) == []


def _plan(tmp_workspace: Path, steps: list[dict], *sites: dict, intent=PlanIntent.EXECUTABLE):
    path = _workspace(tmp_workspace, steps, *sites)
    return Orchestrator(tmp_workspace).build_plan(path, intent=intent)


_FILTERED = _read(
    arc={"name": "{{ site.parameters.clusterName }}"},
    filter={"name": "aio-x1", "extensionType": "microsoft.iotoperations"},
)


class TestReadStepPlanning:
    def test_the_plan_shows_the_list_cluster_and_filter_in_one_order(self, tmp_workspace):
        result = _plan(tmp_workspace, [_FILTERED], _site(parameters={"clusterName": "munich-arc-7"}),
                       intent=PlanIntent.DESCRIBE)
        lines = render_plain_plan(result, redacted=False).splitlines()
        start = lines.index("    + 1. inspect (read)")
        assert lines[start:start + 4] == [
            "    + 1. inspect (read)",
            "         list: arc-cluster-extensions",
            "         cluster: munich-arc-7",
            "         filter: extensionType = microsoft.iotoperations, name = aio-x1",
        ]

    def test_a_redacted_plan_shows_no_cluster_or_filter(self, tmp_workspace, deterministic_local_tools):
        step = _read(arc={"id": CLUSTER_ID.replace("/arc", "/munich-arc-7")}, filter={"name": "aio-x1"})
        result = _plan(tmp_workspace, [step], _site())
        rendered = render_plain_plan(result, redacted=True)
        for value in ("munich-arc-7", "rg-munich", "aio-x1", "microsoft.iotoperations"):
            assert value not in rendered

    def test_an_executable_plan_prepares_the_cluster_from_site_values(self, tmp_workspace, deterministic_local_tools):
        step = {**_FILTERED, "arc": {"name": "{{ site.parameters.clusterName }}", "resourceGroup": "rg-munich"}}
        result = _plan(tmp_workspace, [step], _site(parameters={"clusterName": "munich-arc-7"}))
        assert result.executable
        [operation] = result.plan.targets[0].operations
        assert operation.kind is OperationKind.READ
        assert operation.details == ReadOperation(
            input_status=InputStatus.PREPARED,
            list_name="arc-cluster-extensions",
            cluster_field="arc.name",
            cluster=LiteralValue("munich-arc-7"),
            cluster_resource_group=LiteralValue("rg-munich"),
            filter=(("extensionType", "microsoft.iotoperations"), ("name", "aio-x1")),
        )
        [capability] = result.plan.capabilities
        assert capability.kind is CapabilityKind.ARM_CONTROL_PLANE
        assert capability.required_by == (operation.identity,)

    def test_plan_json_describes_the_read_without_values(self, tmp_workspace, deterministic_local_tools):
        step = {**_FILTERED, "arc": {"name": "{{ site.parameters.clusterName }}", "resourceGroup": "rg-munich"}}
        result = _plan(tmp_workspace, [step], _site(parameters={"clusterName": "munich-arc-7"}))
        document = serialize_plan(result, PlanProjection.LOCAL_PRIVATE, engine_version="test")
        known = {"resolution": "known", "dataReferences": [], "serialized": False}
        assert document["plan"]["targets"][0]["operations"][0]["details"] == {
            "type": "read",
            "inputStatus": "prepared",
            "list": "arc-cluster-extensions",
            "cluster": {"field": "arc.name", **known, "resourceGroup": known},
            "filter": {"fields": ["extensionType", "name"], "serialized": False},
            "valuesSerialized": False,
        }
        assert document["plan"]["steps"][0]["kind"] == "read"
        for projection in (PlanProjection.LOCAL_PRIVATE, PlanProjection.PUBLISHABLE):
            text = str(serialize_plan(result, projection, engine_version="test"))
            assert "munich-arc-7" not in text and "aio-x1" not in text

    def test_arc_id_from_an_output_stays_deferred(self, tmp_workspace, deterministic_local_tools):
        steps = [
            {"name": "resolve", "template": "templates/resolve.json"},
            _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"}),
        ]
        result = _plan(tmp_workspace, steps, _site())
        assert result.executable
        read = result.plan.targets[0].operations[1]
        reference = DataReference(OperationIdentity("munich", "resolve"), ("clusterId",))
        assert read.details.cluster == OutputValue(reference)
        assert read.details.cluster_field == "arc.id" and read.details.cluster_resource_group is None
        assert read.data_references == (reference,)
        document = serialize_plan(result, PlanProjection.LOCAL_PRIVATE, engine_version="test")
        cluster = document["plan"]["targets"][0]["operations"][1]["details"]["cluster"]
        assert cluster["field"] == "arc.id" and cluster["resolution"] == "deferred"
        assert "resourceGroup" not in cluster

    def test_a_cluster_name_from_a_step_output_through_site_values_is_refused(
        self, tmp_workspace, deterministic_local_tools,
    ):
        steps = [
            {"name": "resolve", "template": "templates/resolve.json"},
            _read(arc={"name": "{{ site.parameters.clusterName }}"}),
        ]
        result = _plan(tmp_workspace, steps, _site(parameters={"clusterName": "{{ steps.resolve.outputs.name }}"}))
        assert not result.executable
        [diagnostic] = [item for item in result.diagnostics if item.code == "content.read-step-invalid"]
        assert diagnostic.detail == (
            "Step 'inspect' (type: read) gets `arc.name` for Site 'munich' from a step output. Give `arc.name` and "
            "`arc.resourceGroup` in Site values or as text, or give the cluster's full ID from a step output as "
            "`arc.id`."
        )

    def test_a_subscription_site_skips_the_read(self, tmp_workspace, deterministic_local_tools):
        result = _plan(tmp_workspace, [_read()], _site(), _site("fleet", None))
        assert result.executable
        dispositions = {
            target.name: (target.operations[0].disposition, target.operations[0].skip_reason)
            for target in result.plan.targets
        }
        assert dispositions["munich"] == (PlanDisposition.EXECUTE, None)
        disposition, reason = dispositions["fleet"]
        assert disposition is PlanDisposition.SKIP and reason.code is SkipReasonCode.SCOPE_MISMATCH

    def test_missing_azure_cli_names_read_steps(self, tmp_workspace, monkeypatch):
        from siteops.compilation import TemplateCompilationSession

        monkeypatch.setattr(
            "siteops.orchestrator.TemplateCompilationSession",
            lambda: TemplateCompilationSession(tool_resolver=lambda name: None),
        )
        result = _plan(tmp_workspace, [_read()], _site())
        [diagnostic] = result.diagnostics
        assert diagnostic.code == "capability.arm-control-plane.missing"
        assert "Step 'inspect' needs Azure CLI to submit ARM deployments or read Azure resources." in diagnostic.detail
        summary = serialize_plan(result, PlanProjection.PUBLISHABLE, engine_version="test")["diagnostics"][0]
        assert summary["summary"].startswith("Azure CLI (`az`) is required for deployment, wait and read steps.")

    @pytest.mark.parametrize(("field", "group", "message"), [
        ("arc.id", LiteralValue("rg"), "cannot also give arc.resourceGroup"),
        ("arc.resourceGroup", None, "arc.name or arc.id"),
    ], ids=["id-with-group", "unknown-field"])
    def test_read_details_keep_one_form_of_arc(self, field, group, message):
        with pytest.raises(ValueError, match=message):
            ReadOperation(InputStatus.PREPARED, "arc-cluster-extensions", field, LiteralValue("x"), group)


_RESULT = "{{ steps.inspect.outputs.result }}"


def _consumer(tmp_workspace: Path, parameter_type: str = "object", value=_RESULT, name: str = "report") -> dict:
    """A deployment step whose template declares `installed` with a type, and its parameter file."""
    (tmp_workspace / "templates" / f"{name}.json").write_text(json.dumps({
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0", "parameters": {"installed": {"type": parameter_type}}, "resources": [],
    }), encoding="utf-8")
    (tmp_workspace / "parameters" / f"{name}.yaml").write_text(yaml.safe_dump({"installed": value}), encoding="utf-8")
    return {"name": name, "template": f"templates/{name}.json", "parameters": [f"parameters/{name}.yaml"]}


def _not_received(file, parameter, step="report") -> str:
    return (
        f"Step '{step}' does not receive `{_RESULT}` for Site 'munich', which '{file}' gives the parameter '{parameter}'. "
        f"Template 'templates/{step}.json' must declare that parameter, and no later parameter file or Site value may "
        "replace it, so the step cannot run without what the read found."
    )


class TestReadResultBinding:
    @pytest.mark.parametrize("parameter_type", ["object", "secureObject", "Object"])
    def test_a_whole_result_reaches_one_object_parameter(self, tmp_workspace, deterministic_local_tools,
                                                         parameter_type):
        result = _plan(tmp_workspace, [_read(), _consumer(tmp_workspace, parameter_type)], _site())
        assert result.executable, result.diagnostics
        read, report = result.plan.targets[0].operations
        reference = DataReference(read.identity, ("result",))
        assert report.data_references == (reference,)
        [entry] = report.details.parameters.entries
        assert entry.value == OutputValue(reference)

    @pytest.mark.parametrize("value", [
        "{{ steps.inspect.outputs.result.items }}",
        "{{ steps.inspect.outputs.clusterId }}",
        "extensions: {{ steps.inspect.outputs.result }}",
        [_RESULT],
        {"extensions": _RESULT},
        {_RESULT: "extensions"},
        [{"extensions": {_RESULT: "all"}}],
        {_RESULT},
    ], ids=["subpath", "other-output", "interpolated", "in-a-list", "in-a-mapping", "as-a-key", "as-a-deep-key",
            "in-a-set"])
    def test_anything_but_the_whole_result_is_refused(self, tmp_workspace, value):
        issues = _validation(tmp_workspace, [_read(), _consumer(tmp_workspace, value=value)], _site())
        assert [code for code, _ in issues] == ["content.read-output-invalid"]
        assert issues[0][1].startswith("Parameter 'installed' in parameters/report.yaml (step: report) reads `")
        assert issues[0][1].endswith(f"Pass `{_RESULT}` as the whole value of one object parameter.")

    def test_a_parameter_name_cannot_be_a_result(self, tmp_workspace):
        consumer = _consumer(tmp_workspace)
        (tmp_workspace / "parameters" / "report.yaml").write_text(yaml.safe_dump({_RESULT: "x"}), encoding="utf-8")
        assert _validation(tmp_workspace, [_read(), consumer], _site()) == [(
            "content.read-output-invalid",
            f"A parameter name in parameters/report.yaml (step: report) reads `{_RESULT}`. Pass `{_RESULT}` as the "
            "whole value of one object parameter.",
        )]

    @pytest.mark.parametrize("source", ["manifest", "step"])
    def test_a_result_for_a_parameter_that_the_template_lacks_is_refused(
        self, tmp_workspace, deterministic_local_tools, source,
    ):
        consumer = _consumer(tmp_workspace)
        template = tmp_workspace / "templates" / "report.json"
        document = json.loads(template.read_text(encoding="utf-8"))
        document["parameters"]["installed"]["defaultValue"] = {}
        template.write_text(json.dumps(document), encoding="utf-8")
        _, result = self._sources(tmp_workspace, [_read(), consumer], _site(),
                                  **{source: [{"instaled": _RESULT, "unused": "kept out by the filter"}]})
        file = "parameters/shared-0.yaml" if source == "manifest" else "parameters/own-0.yaml"
        assert self._dropped(result) == [_not_received(file, "instaled")]

    def test_other_undeclared_parameters_stay_out_of_the_deployment(self, tmp_workspace, deterministic_local_tools):
        consumer = _consumer(tmp_workspace)
        (tmp_workspace / "parameters" / "report.yaml").write_text(
            yaml.safe_dump({"installed": _RESULT, "unused": "x"}), encoding="utf-8")
        result = _plan(tmp_workspace, [_read(), consumer], _site(parameters={"alsoUnused": "y"}))
        assert result.executable
        entries = result.plan.targets[0].operations[1].details.parameters.entries
        assert [entry.key.value for entry in entries] == ["installed"]

    def test_a_name_from_a_step_output_cannot_take_a_result(self, tmp_workspace, deterministic_local_tools):
        consumer = _consumer(tmp_workspace)
        (tmp_workspace / "parameters" / "report.yaml").write_text(
            yaml.safe_dump({"{{ steps.resolve.outputs.name }}": _RESULT}), encoding="utf-8")
        result = _plan(tmp_workspace, [_RESOLVE, _read(), consumer], _site())
        assert [item.detail for item in result.diagnostics if item.code == "content.read-output-invalid"] == [
            f"Step 'report' passes `{_RESULT}` for Site 'munich' to a parameter whose name comes from a step output. "
            "Write the name of an object parameter that template 'templates/report.json' declares."
        ]

    def test_a_read_that_runs_later_is_refused(self, tmp_workspace):
        issues = _validation(tmp_workspace, [_consumer(tmp_workspace), _read()], _site())
        assert [detail for _, detail in issues] == [
            "Step 'report' references step 'inspect' which runs later in parameters/report.yaml",
        ]

    @staticmethod
    def _sources(tmp_workspace, steps, site, manifest=(), step=()):
        """A plan whose Manifest and last step each merge parameter files, given as mappings."""
        path = _workspace(tmp_workspace, steps, site)
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for owner, prefix, files in ((document, "shared", manifest), (document["steps"][-1], "own", step)):
            owner["parameters"] = [f"parameters/{prefix}-{index}.yaml" for index in range(len(files))]
            for name, values in zip(owner["parameters"], files):
                (tmp_workspace / name).write_text(yaml.safe_dump(values), encoding="utf-8")
        path.write_text(yaml.safe_dump(document), encoding="utf-8")
        return path, Orchestrator(tmp_workspace).build_plan(path, intent=PlanIntent.EXECUTABLE)

    @staticmethod
    def _dropped(result) -> list[str]:
        assert not result.executable
        return [item.detail for item in result.diagnostics if item.code == "content.read-output-invalid"]

    @pytest.mark.parametrize("value", [_RESULT, "{{steps.inspect.outputs.result}}",
                                       "{{ steps.{{ site.labels.read }}.outputs.result }}"],
                             ids=["spaced", "compact", "step-name-from-the-site"])
    @pytest.mark.parametrize("source", ["manifest", "step"])
    def test_a_whole_result_is_accepted_from_a_parameter_file(self, tmp_workspace, monkeypatch, azure, source, value):
        site = _site(labels={"read": "inspect"}, properties={"name": "installed"})
        # The same result again, in another spelling, and a result that replaces an ordinary value, lose nothing.
        for files in ([{"installed": value}], [{"installed": value}, {"installed": _RESULT}],
                      [{"installed": {"items": []}}, {"installed": value}], [{"{{ site.properties.name }}": value}]):
            path, result = self._sources(tmp_workspace, [_read(), _consumer(tmp_workspace)], site, **{source: files})
            assert result.executable, result.diagnostics
            [entry] = result.plan.targets[0].operations[1].details.parameters.entries
            assert (entry.key.value, entry.value) == (
                "installed", OutputValue(DataReference(result.plan.targets[0].operations[0].identity, ("result",))))

    @pytest.mark.parametrize("value", ["{{ steps.{{ site.labels.read }}.outputs.result.items }}",
                                       "found {{ steps.{{ site.labels.read }}.outputs.result }}"], ids=["part", "in-text"])
    @pytest.mark.parametrize("source", ["manifest", "step"])
    def test_a_reference_that_site_values_complete_must_be_whole(self, tmp_workspace, deterministic_local_tools, source,
                                                                 value):
        _, result = self._sources(tmp_workspace, [_read(), _consumer(tmp_workspace)], _site(labels={"read": "inspect"}),
                                  **{source: [{"installed": value}]})
        [detail] = self._dropped(result)
        assert detail.startswith("Parameter 'installed' in step 'report' for Site 'munich' reads `{{ steps.inspect.outputs.result")

    @pytest.mark.parametrize("layer", ["base", "overlay", "template", "overlay-that-is-replaced", "base-that-is-replaced",
                                       "template-that-is-replaced"])
    @pytest.mark.parametrize("value", [
        {"parameters": {"installed": _RESULT}}, {"properties": {"found": [{"deep": _RESULT}]}},
        {"parameters": {"installed": "{{ steps.inspect.outputs.result.items }}"}},
        {"parameters": {"installed": "{{ steps.{{ site.name }}.outputs.result }}"}},
    ], ids=["parameter", "unused-property", "part", "assembled"])
    def test_a_result_in_a_site_file_is_refused_in_every_layer(self, tmp_workspace, deterministic_local_tools, layer,
                                                               value):
        read = _read(name="munich") if "site.name" in str(value) else _read()
        area, plain = next(iter(value)), {next(iter(value)): {key: {"items": []} for key in next(iter(value.values()))}}
        files = {"base": [value, {}, {}], "overlay": [{}, value, {}], "template": [{}, {}, value],
                 "overlay-that-is-replaced": [plain, value, plain], "base-that-is-replaced": [value, plain, {}],
                 "template-that-is-replaced": [plain, {}, value]}[layer]
        (tmp_workspace / "more").mkdir()
        if layer == "overlay-that-is-replaced":
            (tmp_workspace / "more" / "munich.yaml").write_text(yaml.safe_dump(value), encoding="utf-8")
            files = [plain, plain, {}]
        base, overlay, template = files
        path = _workspace(tmp_workspace, [read, _consumer(tmp_workspace, value="{{ site.name }}")],
                          {**_site(), **base, "inherits": "shared.yaml"})
        (tmp_workspace / "sites" / "shared.yaml").write_text(
            yaml.safe_dump({"apiVersion": "siteops/v1", "kind": "SiteTemplate", **template}), encoding="utf-8")
        (tmp_workspace / "sites.local").mkdir(exist_ok=True)
        (tmp_workspace / "sites.local" / "munich.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
        orchestrator = Orchestrator(tmp_workspace, extra_trusted_sites_dirs=[tmp_workspace / "more"])
        [issue] = orchestrator.validate(path).diagnostics
        origin = {"base": "sites/munich.yaml", "overl": "sites.local/munich.yaml", "templ": "sites/shared.yaml",
                  "base-": "sites/munich.yaml"}[layer[:5]]
        if layer == "overlay-that-is-replaced":
            origin = "more/munich.yaml"
        step = read["name"]
        reference = "{{ steps." + step + ".outputs.result" + (".items" if ".items" in str(value) else "") + " }}"
        assert (issue.code, issue.subject) == ("content.read-output-invalid", "site")
        assert issue.private_detail == (
            f"Site 'munich' gives `{reference}` in {origin}. Only a parameter file of the Manifest or of a deployment "
            f"step takes a read result, as `{{{{ steps.{step}.outputs.result }}}}`, the whole value of one object "
            "parameter."
        )
        for intent in PlanIntent:
            assert not orchestrator.build_plan(path, intent=intent).executable
        assert area in value

    def test_a_site_built_in_python_follows_the_same_rule(self, tmp_workspace, deterministic_local_tools):
        path = _workspace(tmp_workspace, [_read(), _consumer(tmp_workspace)], _site())
        site = Site("munich", SUBSCRIPTION, "rg-munich", "westus", labels={"found": _RESULT})
        [issue] = Orchestrator(tmp_workspace).validate(path, sites=[site]).diagnostics
        assert issue.private_detail.startswith(f"Site 'munich' gives `{_RESULT}`. Only a parameter file")

    def test_a_site_may_give_what_no_read_step_of_the_manifest_gives(self, tmp_workspace, deterministic_local_tools):
        site = _site(parameters={"found": "{{ steps.resolve.outputs.clusterId }}", "other": "{{ steps.absent.outputs.result }}"})
        assert _plan(tmp_workspace, [_RESOLVE, _read(arc={"id": "{{ site.parameters.found }}"})], site).executable

    def test_validation_checks_a_result_in_a_manifest_parameter_file(self, tmp_workspace):
        part = "{{ steps.inspect.outputs.result.items }}"
        path, _ = self._sources(tmp_workspace, [_read(), _consumer(tmp_workspace)], _site(), manifest=[{"installed": part}])
        for targeted in (True, False):
            if not targeted:
                manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
                manifest.pop("sites")
                path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
            assert [(issue.code, issue.private_detail) for issue in Orchestrator(tmp_workspace).validate(path).diagnostics] == [(
                "content.read-output-invalid",
                f"Parameter 'installed' in Manifest parameter file parameters/shared-0.yaml reads `{part}`. Pass "
                f"`{_RESULT}` as the whole value of one object parameter.",
            )]

    def test_a_result_that_reaches_a_step_without_the_parameter_names_that_step(self, tmp_workspace,
                                                                                deterministic_local_tools):
        _, result = self._sources(tmp_workspace, [_RESOLVE, _read(), _consumer(tmp_workspace)], _site(),
                                  manifest=[{"installed": _RESULT}])
        assert self._dropped(result) == [
            _not_received("parameters/shared-0.yaml", "installed", step="resolve"),
        ]

    def test_one_result_may_go_to_several_parameters_and_steps(self, tmp_workspace, monkeypatch, azure):
        first, second = _consumer(tmp_workspace), _consumer(tmp_workspace, name="again")
        _declare(tmp_workspace, "report", copy="object")
        (tmp_workspace / "parameters" / "report.yaml").write_text(
            yaml.safe_dump({"installed": _RESULT, "copy": _RESULT}), encoding="utf-8")
        azure.lists(CLUSTER_ID, "alpha")
        run = _Run(tmp_workspace, monkeypatch, [_read(), first, second], _site())
        run.execute()
        received = run.deployed["munich", "report"]
        assert received["installed"] == received["copy"] == run.deployed["munich", "again"]["installed"]
        assert received["installed"]["items"] == [_item("alpha")]

    @pytest.mark.parametrize("key", ["installed", "{{ site.properties.name }}"], ids=["name", "computed-name"])
    @pytest.mark.parametrize("value", [{"items": []}, "{{ site.properties.other }}", "{{ site.labels.absent? }}", None],
                             ids=["value", "site-value", "absent-label", "null"])
    @pytest.mark.parametrize("sources", [("step", "step"), ("manifest", "manifest"), ("manifest", "site"), ("manifest", "step")])
    def test_a_result_that_something_later_replaces_is_refused(self, tmp_workspace, deterministic_local_tools, sources,
                                                               key, value):
        given = {"site": [], "manifest": [], "step": []}
        for source, item in zip(sources, (_RESULT, value)):
            given[source].append({key: item})
        site = _site(properties={"other": {"items": []}, "name": "installed"}, parameters=(given.pop("site") or [{}])[0])
        _, result = self._sources(tmp_workspace, [_read(), _consumer(tmp_workspace)], site, **given)
        if result.executable:
            # A Manifest file resolves on its own, and so does a computed name in another tier, so an absent label
            # there leaves the result in place.
            [entry] = result.plan.targets[0].operations[1].details.parameters.entries
            assert "absent" in str(value) and isinstance(entry.value, OutputValue)
            return
        if sources[0] != sources[1] and "site" in key:
            assert "both resolve to the same name" in " ".join(item.detail or "" for item in result.diagnostics)
            return
        file = "parameters/own-0.yaml" if sources[0] == "step" else "parameters/shared-0.yaml"
        assert self._dropped(result) == [_not_received(file, "installed")]

    def test_each_parameter_that_takes_the_result_must_receive_it(self, tmp_workspace, deterministic_local_tools):
        consumer = _consumer(tmp_workspace)
        _declare(tmp_workspace, "report", copy="object")
        _, result = self._sources(tmp_workspace, [_read(), consumer], _site(), step=[
            {"installed": _RESULT, "copy": _RESULT}, {"installed": {"items": []}}])
        assert self._dropped(result) == [_not_received("parameters/own-0.yaml", "installed")]

    @pytest.mark.parametrize("later", [{}, {"installed": {"items": []}}, {"found": {"items": []}}],
                             ids=["kept", "replaced-under-the-new-name", "replaced-under-the-old-name"])
    def test_a_result_follows_a_parameter_that_the_content_renames(self, tmp_workspace, deterministic_local_tools, later):
        (tmp_workspace / "contracts").mkdir()
        (tmp_workspace / "contracts" / "content-interface.yaml").write_text(yaml.safe_dump({
            "apiVersion": "siteops/v1", "kind": "ContentInterface",
            "features": [{"name": "example.report/v1", "sitePaths": {"parameters.installed": "none"}}],
            "deprecatedSitePaths": [{"path": "parameters.found", "replacement": "parameters.installed"}],
        }), encoding="utf-8")
        _, result = self._sources(tmp_workspace, [_read(), _consumer(tmp_workspace)], _site(),
                                  step=[{"found": _RESULT}, later])
        if later:
            assert self._dropped(result) == [_not_received("parameters/own-0.yaml", "found")]
        else:
            assert result.executable, result.diagnostics

    def test_another_read_result_does_not_stand_in_for_the_one_that_is_written(self, tmp_workspace,
                                                                             deterministic_local_tools):
        _, result = self._sources(tmp_workspace, [_read(), _read(name="again"), _consumer(tmp_workspace)], _site(), step=[
            {"installed": _RESULT}, {"installed": "{{ steps.again.outputs.result }}"}])
        assert self._dropped(result) == [_not_received("parameters/own-0.yaml", "installed")]

    @pytest.mark.parametrize(("step", "field"), [
        ({"name": "apply", "type": "kubectl", "operation": "apply", "files": ["config.yaml"],
          "arc": {"name": _RESULT, "resourceGroup": "rg-munich"}}, "arc.name"),
        ({"name": "apply", "type": "kubectl", "operation": "apply", "files": [f"config-{_RESULT}.yaml"],
          "arc": {"name": "arc", "resourceGroup": "rg-munich"}}, "files[0]"),
        ({"name": "settle", "type": "wait", "condition": {
            "type": "arm-tag", "resourceId": CLUSTER_ID, "tagKey": "state", "expectedValue": "ready",
            "failurePattern": f"{_RESULT}*"}}, "condition.failurePattern"),
    ], ids=["kubectl-arc", "kubectl-file", "wait-failure-pattern"])
    def test_kubectl_and_wait_steps_cannot_take_a_result(self, tmp_workspace, step, field):
        (tmp_workspace / "config.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        issues = _validation(tmp_workspace, [_read(), step], _site())
        kind = step["type"]
        assert (
            "content.read-output-invalid",
            f"Step '{step['name']}' (type: {kind}) reads `{_RESULT}` in `{field}`. Only a parameter file of the "
            f"Manifest or of a deployment step takes a read result, as `{_RESULT}`, the whole value of one object parameter.",
        ) in issues

    @pytest.mark.parametrize("step", [
        {"name": "use", "type": "kubectl", "operation": "apply", "files": ["config.yaml"],
         "arc": {"name": "{{ site.parameters.found }}", "resourceGroup": "rg-munich"}},
        {"name": "use", "type": "wait", "condition": {
            "type": "arm-tag", "resourceId": CLUSTER_ID, "tagKey": "k", "expectedValue": "{{ site.parameters.found }}"}},
        _read(name="use", arc={"id": "{{ site.parameters.found }}"}),
    ], ids=["kubectl", "wait", "read"])
    def test_a_result_that_reaches_another_step_through_a_site_names_the_site(self, tmp_workspace, step):
        (tmp_workspace / "config.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        issues = _validation(tmp_workspace, [_read(), step], _site(parameters={"found": _RESULT}))
        assert issues[0][0] == "content.read-output-invalid"
        assert issues[0][1].startswith(f"Site 'munich' gives `{_RESULT}` in sites/munich.yaml. Only a parameter file")

    def test_a_condition_cannot_name_a_result(self, tmp_workspace):
        with pytest.raises(ContentError) as error:
            _parse_inline_step({**_read(name="later"), "when": _RESULT},
                               Path("m.yaml"), 0)
        assert error.value.diagnostic.code == "content.condition-invalid"

    def test_a_parameter_of_another_type_is_refused(self, tmp_workspace, deterministic_local_tools):
        result = _plan(tmp_workspace, [_read(), _consumer(tmp_workspace, "array")], _site())
        assert not result.executable
        assert [(diagnostic.code, diagnostic.detail) for diagnostic in result.diagnostics][1] == (
            "content.read-output-invalid",
            f"Parameter 'installed' of template 'templates/report.json' has type array. Pass `{_RESULT}` to an "
            "object parameter.",
        )

    def test_a_number_that_is_not_finite_beside_a_result_is_refused(self, tmp_workspace, deterministic_local_tools):
        consumer = _consumer(tmp_workspace)
        _declare(tmp_workspace, "report", limits="array")
        result = _plan(tmp_workspace, [_read(), consumer], _site(parameters={"limits": [1, float("inf")]}))
        assert not result.executable
        assert result.diagnostics[1].code == "content.value-not-deployable"
        assert "'munich.report.parameters.limits[1]' holds a number that is not finite" in result.diagnostics[1].detail

    def test_a_skipped_read_blocks_its_consumer_on_that_site(self, tmp_workspace, deterministic_local_tools):
        read = _read(when="{{ site.labels.read == 'yes' }}")
        result = _plan(tmp_workspace, [read, _consumer(tmp_workspace)], _site(labels={"read": "no"}))
        assert not result.executable
        report = result.plan.targets[0].operations[1]
        assert report.disposition is PlanDisposition.BLOCKED
        assert report.skip_reason.code is SkipReasonCode.DEPENDENCY_BLOCKED
        [diagnostic] = result.diagnostics
        assert diagnostic.code == "operation.dependency-blocked"
        remedy = "Give both steps the same `when`, or correct the reference."
        assert diagnostic.detail == (
            "Plan value at 'munich.report.parameters.installed' references step 'inspect', whose prior operation is "
            f"unavailable. The Site skips that step, because of its `when` or its scope. {remedy}"
        )
        # Redacted output gives the same remedy.
        assert remedy in " ".join(REGISTRY["plan.dependency-blocked"].guidance.split())


def _declare(tmp_workspace, name, **parameters):
    template = tmp_workspace / "templates" / f"{name}.json"
    document = json.loads(template.read_text(encoding="utf-8"))
    document["parameters"].update({key: {"type": value} for key, value in parameters.items()})
    template.write_text(json.dumps(document), encoding="utf-8")


def _refused(case, tmp_workspace) -> Path:
    """A Manifest that `deploy` refuses because of its read step, for each kind of refusal."""
    read, consumer, sites = _read(), _consumer(tmp_workspace), [_site()]
    arc = {"name": "{{ site.parameters.clusterName }}"}
    if case == "undeclared-parameter":
        consumer = _consumer(tmp_workspace, name="report")
        (tmp_workspace / "parameters" / "report.yaml").write_text(yaml.safe_dump({"instaled": _RESULT}), encoding="utf-8")
        _declare(tmp_workspace, "report", installed="object")
    elif case == "parameter-type":
        consumer = _consumer(tmp_workspace, "array")
    elif case == "part-of-a-result":
        consumer = _consumer(tmp_workspace, value="{{ steps.inspect.outputs.result.items }}")
    elif case == "result-from-the-site":
        consumer = _consumer(tmp_workspace, value="{{ site.parameters.found }}")
        sites = [_site(parameters={"found": _RESULT})]
    elif case == "result-in-another-step":
        read = _read(name="again", arc={"id": _RESULT})
        return _workspace(tmp_workspace, [_read(), read], *sites)
    elif case == "unknown-list":
        read = _read(list="arc-cluster-extension")
    elif case == "other-group":
        read = _read(arc={"name": "arc", "resourceGroup": "rg-other"})
    elif case == "missing-site-value":
        read = _read(arc=arc)
    elif case == "number-as-a-name":
        read, sites = _read(arc=arc), [_site(parameters={"clusterName": 20261})]
    elif case == "set-in-text":
        read = _read(arc={"id": CLUSTER_ID.replace("/arc", "/{{ site.parameters.clusterName }}")})
        sites = [_site(parameters={"clusterName": {"arc"}})]
    elif case == "not-finite-beside-a-result":
        _declare(tmp_workspace, "report", limit="int")
        sites = [_site(parameters={"limit": float("inf")})]
    elif case == "skipped-read":
        read = _read(when="{{ site.labels.read == 'yes' }}")
    elif case == "undeclared-output":
        read = _read(arc={"id": "{{ steps.resolve.outputs.clusterID }}"})
        return _workspace(tmp_workspace, [_RESOLVE, read, consumer], *sites)
    elif case == "replaced-result":
        consumer["parameters"].append("parameters/defaults.yaml")
        (tmp_workspace / "parameters" / "defaults.yaml").write_text("installed: {}\n", encoding="utf-8")
    elif case == "result-in-a-wait-through-the-site":
        consumer = {"name": "settle", "type": "wait", "condition": {
            "type": "arm-tag", "resourceId": CLUSTER_ID, "tagKey": "k", "expectedValue": "{{ site.parameters.found }}"}}
        sites = [_site(parameters={"found": _RESULT})]
    elif case == "shared-cluster":
        sites = [_site(), _site("berlin", "rg-munich")]
    return _workspace(tmp_workspace, [read, consumer], *sites)


_USES_CLUSTER = {
    "read": {"name": "use", "type": "read", "list": "arc-cluster-extensions"},
    "kubectl": {"name": "use", "type": "kubectl", "operation": "apply", "files": ["config.yaml"]},
}


class TestPlannedClusterName:
    """A plan names the Arc cluster that a read or kubectl step uses on each Site, so a mistyped name shows in it."""

    @staticmethod
    def _shown(tmp_workspace, kind, intent, *sites, name="{{ site.parameters.clusterName }}", steps=(), **step):
        (tmp_workspace / "config.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        group = {"resourceGroup": "{{ site.resourceGroup }}"} if kind == "kubectl" else {}
        use = {**_USES_CLUSTER[kind], "arc": {"name": name, **group}, **step}
        result = _plan(tmp_workspace, [*steps, use], *sites, intent=intent)
        text = render_plain_plan(result, redacted=False)
        lines = text.split(f" {len(steps) + 1}. use (", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
        detail = [line.removeprefix(" " * 9) for line in lines]
        start = next(index for index, line in enumerate(detail) if line.startswith("cluster"))
        end = next((index for index, line in enumerate(detail) if index > start and line[0] != " "), len(detail))
        return result, detail[start:end]

    @pytest.mark.parametrize("intent", list(PlanIntent))
    @pytest.mark.parametrize("kind", list(_USES_CLUSTER))
    def test_it_replaces_the_reference_and_names_each_site_whose_cluster_differs(
        self, tmp_workspace, deterministic_local_tools, kind, intent,
    ):
        munich = _site(parameters={"clusterName": "arc-munich"})
        _, shown = self._shown(tmp_workspace, kind, intent, munich)
        assert shown == ["cluster: arc-munich"]
        berlin = _site("berlin", "rg-berlin", parameters={"clusterName": "arc-berlin"})
        _, shown = self._shown(tmp_workspace, kind, intent, munich, berlin)
        assert shown == ["clusters:", "  munich: arc-munich", "  berlin: arc-berlin"]
        berlin["parameters"]["clusterName"] = "arc-munich"
        _, shown = self._shown(tmp_workspace, kind, intent, munich, berlin)
        assert shown == ["cluster: arc-munich"]

    @pytest.mark.parametrize("intent", list(PlanIntent))
    @pytest.mark.parametrize("kind", list(_USES_CLUSTER))
    def test_only_sites_that_run_the_step_are_named(self, tmp_workspace, deterministic_local_tools, kind, intent):
        munich = _site(parameters={"clusterName": "arc-munich"}, labels={"use": "yes"})
        berlin = _site("berlin", "rg-berlin", parameters={"clusterName": "arc-berlin"}, labels={"use": "no"})
        _, shown = self._shown(tmp_workspace, kind, intent, munich, berlin, when="{{ site.labels.use == 'yes' }}")
        assert shown == ["cluster: arc-munich"]
        _, shown = self._shown(tmp_workspace, kind, intent, berlin, when="{{ site.labels.use == 'yes' }}")
        assert shown[0] == "cluster: {{ site.parameters.clusterName }}"

    @pytest.mark.parametrize("intent", list(PlanIntent))
    @pytest.mark.parametrize(("arc", "expected"), [
        ({"id": CLUSTER_ID.replace("/arc", "/{{ site.parameters.clusterName }}")}, "cluster: arc-munich"),
        ({"id": "{{ steps.resolve.outputs.clusterId }}"}, "cluster: {{ steps.resolve.outputs.clusterId }}"),
        ({"id": "{{ site.parameters.fromStep }}"}, "cluster: {{ site.parameters.fromStep }}"),
    ], ids=["id", "step-output", "step-output-through-the-site"])
    def test_a_cluster_id_shows_its_name_and_a_step_output_keeps_the_reference(
        self, tmp_workspace, deterministic_local_tools, intent, arc, expected,
    ):
        site = _site(parameters={"clusterName": "arc-munich", "fromStep": "{{ steps.resolve.outputs.clusterId }}"})
        _, shown = self._shown(tmp_workspace, "read", intent, site, steps=[_RESOLVE], arc=arc)
        assert shown == [expected]

    @pytest.mark.parametrize("intent", list(PlanIntent))
    @pytest.mark.parametrize("value", [CLUSTER_ID, "group/arc", 20261], ids=["id", "path", "number"])
    def test_a_kubectl_step_shows_exactly_what_it_would_use(self, tmp_workspace, deterministic_local_tools, intent, value):
        names = ["{{ site.parameters.clusterName }}", *([value] if isinstance(value, str) else [])]
        for name in names:
            result, shown = self._shown(tmp_workspace, "kubectl", intent, _site(parameters={"clusterName": value}), name=name)
            assert shown == [f"cluster: {value}"]
        if intent is PlanIntent.EXECUTABLE:
            assert str(result.plan.targets[0].operations[0].details.cluster_name.value) == str(value)

    @pytest.mark.parametrize("intent", list(PlanIntent))
    def test_a_kubectl_step_keeps_a_name_that_only_a_step_output_gives(
        self, tmp_workspace, deterministic_local_tools, intent,
    ):
        name = "{{ steps.resolve.outputs.clusterName }}"
        _, shown = self._shown(tmp_workspace, "kubectl", intent, _site(), name=name, steps=[_RESOLVE])
        assert shown == [f"cluster: {name}"]

    @pytest.mark.parametrize("intent", list(PlanIntent))
    @pytest.mark.parametrize("kind", list(_USES_CLUSTER))
    def test_json_and_redacted_plans_never_hold_the_name(self, tmp_workspace, deterministic_local_tools, kind, intent):
        result, shown = self._shown(tmp_workspace, kind, intent, _site(parameters={"clusterName": "arc-munich"}))
        assert shown == ["cluster: arc-munich"]
        for document in (*(json.dumps(serialize_plan(result, projection, engine_version="test")) for projection in PlanProjection),
                         render_plain_plan(result, redacted=True)):
            assert "arc-munich" not in document

    @pytest.mark.parametrize("intent", list(PlanIntent))
    def test_a_value_that_a_skipped_site_cannot_use_does_not_stop_the_plan(
        self, tmp_workspace, deterministic_local_tools, intent,
    ):
        munich = _site(parameters={"clusterName": "arc-munich"}, labels={"use": "yes"})
        berlin = _site("berlin", "rg-berlin", parameters={"clusterName": {"arc-berlin"}}, labels={"use": "no"})
        arc = {"id": "/subscriptions/{{ site.subscription }}/resourceGroups/{{ site.resourceGroup }}/providers/"
                     "Microsoft.Kubernetes/connectedClusters/{{ site.parameters.clusterName }}"}
        result, shown = self._shown(tmp_workspace, "read", intent, munich, berlin, arc=arc,
                                    when="{{ site.labels.use == 'yes' }}")
        assert result.diagnostics == ()
        assert shown == ["cluster: arc-munich"]

    def test_a_refused_plan_still_names_the_clusters(self, tmp_workspace, deterministic_local_tools):
        sites = [_site(parameters={"clusterName": "arc"}), _site("berlin", "rg-munich", parameters={"clusterName": "ARC"})]
        result, shown = self._shown(tmp_workspace, "read", PlanIntent.EXECUTABLE, *sites)
        assert not result.executable
        assert shown == ["clusters:", "  munich: arc", "  berlin: ARC"]


class TestRefusalGuidance:
    @pytest.mark.parametrize(("case", "found_by"), [
        ("part-of-a-result", "validate"), ("result-in-another-step", "validate"), ("unknown-list", "validate"),
        ("other-group", "validate"), ("missing-site-value", "validate"), ("number-as-a-name", "validate"),
        ("set-in-text", "validate"), ("undeclared-parameter", "plan"), ("parameter-type", "plan"),
        ("result-from-the-site", "validate"), ("not-finite-beside-a-result", "plan"), ("skipped-read", "plan"),
        ("shared-cluster", "plan"), ("undeclared-output", "plan"), ("replaced-result", "plan"),
        ("result-in-a-wait-through-the-site", "validate"),
    ])
    @pytest.mark.parametrize("selection", [[], ["-l", "name=munich"], ["--selector", "name=munich"]],
                             ids=["none", "short", "long"])
    def test_each_refusal_names_a_command_that_shows_the_same_problem(self, tmp_workspace, monkeypatch, capsys,
                                                                      deterministic_local_tools, case, found_by,
                                                                      selection):
        if case == "shared-cluster" and selection:
            selection = [selection[0], "name=munich,berlin"]

        def invoke(argv, code=1):
            monkeypatch.setattr(sys, "argv", ["siteops", *argv])
            with pytest.raises(SystemExit) as stopped:
                main()
            assert stopped.value.code == code, argv
            return capsys.readouterr()

        workspace, manifest = ["-w", str(tmp_workspace)], str(_refused(case, tmp_workspace))
        for command in (["validate", manifest], ["plan", manifest, "--describe"]):
            invoke([*workspace, *command], 1 if found_by == "validate" else 0)
        deployment = [*workspace, "deploy", manifest, "--yes", *selection]
        problem = " ".join(invoke(deployment).err.split("Error: ", 1)[1].split())
        published = json.loads(invoke([*deployment, "--output", "json", "--projection", "publishable"]).out)
        assert published["diagnostics"]
        for item in published["diagnostics"]:
            command = reproduction(deployment, item["guidance"])
            assert [token for token in command if token in selection] == selection
            repeated = invoke(command)
            assert problem in " ".join((repeated.err + repeated.out).split()), item["code"]
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        for command in (deployment, [*workspace, "plan", manifest]):
            redacted = invoke(command)
            assert [name for name in ("munich", "inspect", "installed", "clusterName") if name in redacted.err + redacted.out] == []


    def test_an_output_that_a_failed_step_never_gave_is_not_called_skipped(self, tmp_workspace, monkeypatch,
                                                                          deterministic_local_tools):
        find = {**_RESOLVE, "scope": "subscription"}
        use = {"name": "use", "template": "templates/report.json", "parameters": ["parameters/report.yaml"]}
        _consumer(tmp_workspace, "string", "{{ steps.resolve.outputs.name }}")
        run = _Run(tmp_workspace, monkeypatch, [find, use], _site("fleet", None), _site())
        monkeypatch.setattr(run.orchestrator.executor, "deploy_subscription", lambda **call: DeploymentResult(
            False, call["step_name"], call["site_name"], call["deployment_name"], error="refused"))
        operations = run.execute()
        assert operations["fleet", "resolve"].status is OperationStatus.FAILED
        assert operations["munich", "use"].reason.code is OutcomeReasonCode.DEPENDENCY_UNAVAILABLE
        # The registry entry of that reason covers this case and a preparation that stops for a skipped step.
        guidance = REGISTRY["run.dependency-unavailable"].guidance
        assert "Nothing was deployed" not in guidance
        assert "If the earlier step failed during the run, correct that failure first" in guidance
        assert "Give both steps the same `when`" in REGISTRY["plan.dependency-blocked"].guidance


def _shared(result) -> list[str]:
    return [diagnostic.detail for diagnostic in result.diagnostics if diagnostic.code == "plan.targeting-read-parent-shared"]


_BY_SITE = _read(arc={"name": "{{ site.parameters.clusterName }}"})


class TestOneSitePerArcCluster:
    def test_two_sites_that_read_one_cluster_are_refused(self, tmp_workspace, deterministic_local_tools):
        sites = (
            _site(parameters={"clusterName": "arc"}),
            _site("berlin", "RG-Munich", parameters={"clusterName": "ARC"}),
            _site("hamburg", "rg-munich", parameters={"clusterName": "arc"}),
        )
        result = _plan(tmp_workspace, [_BY_SITE], *sites)
        assert not result.executable
        assert _shared(result) == [
            "Sites 'munich', 'berlin' and 'hamburg' read Arc cluster 'arc' in resource group 'rg-munich' in step "
            "'inspect'. Select one Site per Arc cluster."
        ]

    def test_a_name_and_an_id_of_one_cluster_are_one_cluster(self, tmp_workspace, deterministic_local_tools):
        steps = [
            _read(name="by-name", arc={"name": "arc"}, when="{{ site.labels.form == 'name' }}"),
            _read(name="by-id", arc={"id": CLUSTER_ID}, when="{{ site.labels.form == 'id' }}"),
        ]
        sites = (_site(labels={"form": "name"}), _site("berlin", "rg-munich", labels={"form": "id"}))
        assert _shared(_plan(tmp_workspace, steps, *sites)) == [
            "Sites 'munich' and 'berlin' read Arc cluster 'arc' in resource group 'rg-munich' in steps 'by-name' "
            "and 'by-id'. Select one Site per Arc cluster."
        ]

    @pytest.mark.parametrize(("second", "steps"), [
        (_site("berlin", "rg-munich", parameters={"clusterName": "other"}), [_BY_SITE]),
        (_site("berlin", "rg-berlin", parameters={"clusterName": "arc"}), [_BY_SITE]),
        (_site("berlin", "rg-munich", parameters={"clusterName": "arc"}, labels={"read": "no"}),
         [_read(arc={"name": "arc"}, when="{{ site.labels.read != 'no' }}")]),
        (_site("berlin", "rg-munich", parameters={"clusterName": "arc"}),
         [{"name": "resolve", "template": "templates/resolve.json"},
          _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"})]),
    ], ids=["other-cluster", "other-group", "skipped", "from-an-output"])
    def test_sites_that_read_different_or_unknown_clusters_pass(self, tmp_workspace, deterministic_local_tools,
                                                                second, steps):
        result = _plan(tmp_workspace, steps, _site(parameters={"clusterName": "arc"}), second)
        assert result.executable, result.diagnostics

    def test_one_site_may_read_its_cluster_twice(self, tmp_workspace, deterministic_local_tools):
        steps = [_BY_SITE, _read(name="again", arc={"id": CLUSTER_ID})]
        assert _plan(tmp_workspace, steps, _site(parameters={"clusterName": "arc"})).executable

    def test_a_described_plan_does_not_check_cluster_values(self, tmp_workspace):
        sites = (_site(parameters={"clusterName": "arc"}), _site("berlin", "rg-munich", parameters={"clusterName": "arc"}))
        result = _plan(tmp_workspace, [_BY_SITE], *sites, intent=PlanIntent.DESCRIBE)
        assert result.diagnostics == ()

    @pytest.mark.parametrize(("command", "code"), [
        ("plan", "plan.targeting-read-parent-shared"), ("deploy", "run.targeting-read-parent-shared"),
    ])
    def test_plan_and_deploy_refuse_before_any_operation(self, tmp_workspace, deterministic_local_tools, monkeypatch,
                                                          capsys, command, code):
        from argparse import Namespace

        from siteops import cli

        sites = (_site(parameters={"clusterName": "arc"}), _site("berlin", "rg-munich", parameters={"clusterName": "arc"}))
        path = _workspace(tmp_workspace, [_BY_SITE], *sites)
        orchestrator = Orchestrator(tmp_workspace)
        monkeypatch.setattr(orchestrator, "execute_plan", lambda *args, **kwargs: pytest.fail("nothing runs"))
        args = Namespace(
            workspace=tmp_workspace, manifest=path, selector=None, output="json", projection="publishable", yes=True,
            describe=False, parallel=None, site_file=None, input_file=None, input_values=None,
        )
        assert getattr(cli, f"cmd_{command}")(args, orchestrator) == 1
        [diagnostic] = [item for item in json.loads(capsys.readouterr().out)["diagnostics"] if "read-parent" in item["code"]]
        assert diagnostic["code"] == code
        assert diagnostic["summary"] == "More than one selected Site reads the same Arc cluster."
        assert diagnostic["guidance"].startswith(
            "Select one Site per Arc cluster, or correct the Arc cluster that a Site's read step names. Nothing was "
            "deployed.\nRun `siteops plan <manifest>` locally, with the options that chose the content and Sites and "
            "without `--yes`, for the detailed error."
        )
        assert diagnostic["documentation"].endswith(f"#{code.replace('.', '')}")


_TLS = "AZURE_CLI_DISABLE_CONNECTION_VERIFICATION"


def _command_args(tmp_workspace: Path, path: Path):
    from argparse import Namespace

    return Namespace(
        workspace=tmp_workspace, manifest=path, selector=None, output="json", projection="publishable", yes=True,
        describe=False, parallel=None, site_file=None, input_file=None, input_values=None,
    )


class TestReadVerificationAdmission:
    @pytest.mark.parametrize("value", ["1", "0", "false", " "])
    def test_deploy_refuses_before_consent_and_any_operation(self, tmp_workspace, deterministic_local_tools,
                                                              monkeypatch, capsys, value):
        from siteops import cli

        monkeypatch.setenv(_TLS, value)
        path = _workspace(tmp_workspace, [_RESOLVE, _read()], _site())
        orchestrator = Orchestrator(tmp_workspace)
        monkeypatch.setattr(orchestrator, "execute_plan", lambda *args, **kwargs: pytest.fail("nothing runs"))
        assert cli.cmd_deploy(_command_args(tmp_workspace, path), orchestrator) == 1
        captured = capsys.readouterr()
        [diagnostic] = json.loads(captured.out)["diagnostics"]
        assert diagnostic["code"] == "run.tls-verification-disabled"
        assert diagnostic["summary"] == (
            "A read step needs Azure CLI TLS certificate verification, which is turned off."
        )
        assert diagnostic["guidance"].startswith(
            "Nothing was submitted. Unset AZURE_CLI_DISABLE_CONNECTION_VERIFICATION, which turns off TLS "
            "certificate verification for any nonempty value, including 0 and false. Behind a proxy that "
            "inspects TLS, set REQUESTS_CA_BUNDLE to a CA bundle that also holds the proxy's certificate"
        )
        assert diagnostic["documentation"].endswith("#runtls-verification-disabled")
        assert (
            "Error: Step 'inspect' needs Azure CLI's TLS certificate verification to read Azure, which "
            "AZURE_CLI_DISABLE_CONNECTION_VERIFICATION turns off for any nonempty value, including 0 and "
            "false. Nothing was submitted. Unset it."
        ) in " ".join(captured.err.split())
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
        assert cli.cmd_deploy(_command_args(tmp_workspace, path), orchestrator) == 1
        redacted = capsys.readouterr().err
        assert "Error: A read step needs Azure CLI's TLS certificate verification" in redacted
        assert "'inspect'" not in redacted

    def test_execution_refuses_before_any_operation(self, tmp_workspace, deterministic_local_tools, monkeypatch):
        from siteops.orchestrator import ReadVerificationDisabledError

        result = _plan(tmp_workspace, [_RESOLVE, _read(), _read(name="again")], _site(), _site("berlin", "rg-berlin"))
        assert result.executable
        orchestrator = Orchestrator(tmp_workspace)
        monkeypatch.setattr(orchestrator.executor, "deploy_resource_group",
                            lambda **kwargs: pytest.fail("nothing runs"))
        monkeypatch.setenv(_TLS, "1")
        with pytest.raises(ReadVerificationDisabledError, match=r"^Steps 'inspect' and 'again' need Azure CLI"):
            orchestrator.execute_plan(result)

    def test_only_the_provider_that_the_plan_selected_decides(self, tmp_workspace, deterministic_local_tools,
                                                             monkeypatch):
        monkeypatch.setenv(_TLS, "1")
        result = _plan(tmp_workspace, [_read()], _site())
        [capability] = result.plan.capabilities
        other = replace(capability, provider=replace(capability.provider, name="another-provider"))
        Orchestrator(tmp_workspace).check_execution(
            replace(result, plan=replace(result.plan, capabilities=(other,))),
        )

    @pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
    def test_verification_left_on_passes(self, tmp_workspace, deterministic_local_tools, monkeypatch, value):
        if value is None:
            monkeypatch.delenv(_TLS, raising=False)
        else:
            monkeypatch.setenv(_TLS, value)
        result = _plan(tmp_workspace, [_read()], _site())
        Orchestrator(tmp_workspace).check_execution(result)

    @pytest.mark.parametrize("steps", [
        [_RESOLVE],
        [_RESOLVE, _read(when="{{ site.labels.read == 'yes' }}")],
    ], ids=["no-read", "skipped-read"])
    def test_only_a_read_that_runs_needs_verification(self, tmp_workspace, deterministic_local_tools, monkeypatch,
                                                       steps):
        monkeypatch.setenv(_TLS, "1")
        result = _plan(tmp_workspace, steps, _site())
        assert result.executable
        Orchestrator(tmp_workspace).check_execution(result)

    def test_plan_and_a_preview_read_nothing_so_they_pass(self, tmp_workspace, deterministic_local_tools,
                                                          monkeypatch, capsys):
        from siteops import cli

        monkeypatch.setenv(_TLS, "1")
        path = _workspace(tmp_workspace, [_read()], _site())
        assert cli.cmd_plan(_command_args(tmp_workspace, path), Orchestrator(tmp_workspace)) == 0
        capsys.readouterr()
        preview = Orchestrator(tmp_workspace, dry_run=True)
        preview.check_execution(preview.build_plan(path, intent=PlanIntent.EXECUTABLE))


_FROM_OUTPUT = _read(arc={"id": "{{ steps.resolve.outputs.clusterId }}"})


def _cluster_url(cluster_id: str) -> bytes:
    return f"{ORIGIN}{cluster_id}?api-version=2026-05-01".encode()


def _extensions_url(cluster_id: str, token: str = "") -> bytes:
    suffix = f"&$skiptoken={token}" if token else ""
    return (
        f"{ORIGIN}{cluster_id}/providers/Microsoft.KubernetesConfiguration/extensions"
        f"?api-version=2023-05-01{suffix}"
    ).encode()


def _cluster(cluster_id: str = CLUSTER_ID) -> dict:
    return {"id": cluster_id, "type": "Microsoft.Kubernetes/connectedClusters", "name": cluster_id.rsplit("/", 1)[1]}


def _page(*names: str, cluster_id: str = CLUSTER_ID, token: str = "") -> dict:
    kind = "Microsoft.KubernetesConfiguration/extensions"
    page = {"value": [{
        "id": f"{cluster_id}/providers/{kind}/{name}", "name": name, "type": kind,
        "properties": {"extensionType": f"contoso.{name}", "currentVersion": "1.2.3",
                       "configurationSettings": {"secret": "private-setting"}},
    } for name in names]}
    if token:
        page["nextLink"] = _extensions_url(cluster_id, token).decode()
    return page


def _item(name: str) -> dict:
    return {
        "id": f"{CLUSTER_ID}/providers/Microsoft.KubernetesConfiguration/extensions/{name}", "name": name,
        "extensionType": f"contoso.{name}", "version": None, "currentVersion": "1.2.3", "releaseTrain": None,
        "provisioningState": None,
    }


@pytest.fixture
def azure(monkeypatch, tmp_path, deterministic_local_tools):
    """Azure CLI's answers to the real reader, which holds the cloud lookup and answers one whole list per call."""
    cli = ScriptedAzureCli(monkeypatch, tmp_path)
    cli.lists = lambda cluster_id, *names: (
        cli.answer(_cluster_url(cluster_id), _cluster(cluster_id))
        .answer(_extensions_url(cluster_id), _page(*names, cluster_id=cluster_id))
    )
    return cli


class _Run:
    """One prepared plan and the deployments it submits. `outputs` gives each Site its `resolve` output."""

    def __init__(self, tmp_workspace, monkeypatch, steps, *sites, outputs=None, parallel=1):
        self.path = _workspace(tmp_workspace, steps, *sites)
        self.orchestrator = Orchestrator(tmp_workspace)
        self.plan = self.orchestrator.build_plan(self.path, intent=PlanIntent.EXECUTABLE, parallel_override=parallel)
        assert self.plan.executable, self.plan.diagnostics
        self.deployed = {}

        def deploy(**call):
            self.deployed[call["site_name"], call["step_name"]] = call["parameters"]
            value = (outputs or {}).get(call["site_name"])
            return DeploymentResult(
                True, call["step_name"], call["site_name"], call["deployment_name"],
                outputs={} if value is None else {"clusterId": {"type": "String", "value": value}},
            )

        for scope in ("resource_group", "subscription"):
            monkeypatch.setattr(self.orchestrator.executor, f"deploy_{scope}", deploy)

    def execute(self, **options):
        self.result = self.orchestrator.execute_plan(self.plan, **options)
        return {
            (operation.identity.target, operation.identity.step): operation
            for site in self.result.sites for operation in site.operations
        }


def _statuses(operations) -> dict:
    return {identity: operation.status for identity, operation in operations.items()}


class TestReadStepExecution:
    def test_every_list_a_step_can_name_has_one_definition(self):
        assert tuple(LIST_DEFINITIONS) == READ_LISTS

    @pytest.mark.parametrize(("filter_values", "names"), [
        (None, ["alpha", "zeta"]), ({"extensionType": "Contoso.ZETA"}, ["zeta"]), ({"name": "absent"}, []),
    ], ids=["whole-list", "filtered", "none-match"])
    def test_a_later_deployment_receives_the_whole_result(self, tmp_workspace, tmp_path, monkeypatch, azure,
                                                          filter_values, names):
        azure.lists(CLUSTER_ID, "zeta", "alpha")
        run = _Run(tmp_workspace, monkeypatch, [_read(filter=filter_values), _consumer(tmp_workspace)], _site())
        operations = run.execute()
        assert run.result.status is RunStatus.SUCCEEDED
        assert run.deployed["munich", "report"] == {"installed": {
            "clusterId": CLUSTER_ID, "items": [_item(name) for name in names],
        }}
        json.dumps(run.deployed["munich", "report"])
        assert operations["munich", "inspect"].kind is OperationKind.READ
        assert azure.keys() == ["cloud", _cluster_url(CLUSTER_ID), _extensions_url(CLUSTER_ID)]
        # Every call runs the Azure CLI that the plan bound.
        assert {call.argv[0] for call in azure.calls} == {str((tmp_path / "tools" / "az").resolve())}

    def test_each_run_passes_on_what_the_cluster_holds_then(self, tmp_workspace, monkeypatch, azure):
        run = _Run(tmp_workspace, monkeypatch, [_read(), _consumer(tmp_workspace)], _site())
        for names in (["alpha"], [], ["beta", "gamma"]):
            azure.lists(CLUSTER_ID, *names)
            run.execute()
            assert run.deployed["munich", "report"]["installed"]["items"] == [_item(name) for name in names]

    def test_no_document_carries_what_the_read_named_or_returned(self, tmp_workspace, monkeypatch, azure):
        azure.lists(CLUSTER_ID, "metering")
        run = _Run(tmp_workspace, monkeypatch, [_read(), _consumer(tmp_workspace)], _site())
        run.execute()
        assert "metering" in json.dumps(run.deployed["munich", "report"])
        documents = [
            serialize_run_json(run.result, projection, engine_version="test") for projection in PlanProjection
        ] + [render_plain_run(run.result, redacted=redacted) for redacted in (True, False)]
        for document in documents:
            for value in ("metering", "1.2.3", "connectedClusters", "private-setting"):
                assert value not in document
        assert json.loads(documents[0])["sites"][0]["operations"][0]["kind"] == "read"

    @pytest.mark.parametrize("parallel", [1, 2])
    def test_a_cluster_known_only_at_run_time_belongs_to_the_first_site_that_reads_it(
        self, tmp_workspace, monkeypatch, azure, parallel,
    ):
        # The Sites spell one cluster differently. In parallel, either can be first.
        spelled = CLUSTER_ID.upper()
        azure.lists(CLUSTER_ID, "alpha")
        azure.lists(spelled, "alpha")
        run = _Run(
            tmp_workspace, monkeypatch, [_RESOLVE, _FROM_OUTPUT, _consumer(tmp_workspace)], _site(),
            _site("berlin", "rg-munich"), outputs={"munich": CLUSTER_ID, "berlin": spelled}, parallel=parallel,
        )
        operations = run.execute()
        by_status = {operations[site, "inspect"].status: site for site in ("munich", "berlin")}
        assert set(by_status) == {OperationStatus.SUCCEEDED, OperationStatus.FAILED}
        first, second = by_status[OperationStatus.SUCCEEDED], by_status[OperationStatus.FAILED]
        refused = operations[second, "inspect"]
        assert refused.failure == ProviderFailure("read-parent-shared")
        assert refused.reason.local_message().lower() == (
            f"site '{second}' did not read arc cluster 'arc', because site '{first}' claimed it for this run."
        )
        assert operations[second, "report"].status is OperationStatus.NOT_RUN
        assert (second, "report") not in run.deployed
        assert len([key for key in azure.keys() if key != "cloud"]) == 2

    @pytest.mark.parametrize("phases", [1, 2])
    def test_a_failed_read_keeps_its_claim(self, tmp_workspace, monkeypatch, azure, phases):
        azure.answer(_cluster_url(CLUSTER_ID), (1, b"", b'ERROR: Forbidden({"error": {"code": "AuthorizationFailed"}})'))
        steps, sites = [_RESOLVE, _FROM_OUTPUT], [_site(), _site("berlin", "rg-munich")]
        if phases == 2:
            steps.insert(0, {**_RESOLVE, "name": "shared", "scope": "subscription"})
            sites.append(_site("fleet", None))
        run = _Run(tmp_workspace, monkeypatch, steps, *sites, outputs={"munich": CLUSTER_ID, "berlin": CLUSTER_ID})
        operations = run.execute()
        assert operations["munich", "inspect"].status is OperationStatus.FAILED
        assert operations["berlin", "inspect"].failure == ProviderFailure("read-parent-shared")

    @pytest.mark.parametrize("method", [
        "_run_prepared_targets", "_execute_prepared_target", "_execute_prepared_operation",
    ])
    def test_every_caller_must_pass_the_claims_of_its_run(self, method):
        assert inspect.signature(getattr(Orchestrator, method)).parameters["read_claims"].default is inspect.Parameter.empty

    def test_one_site_may_read_its_cluster_again_and_a_new_run_starts_without_claims(self, tmp_workspace, monkeypatch,
                                                                                      azure):
        steps = [_RESOLVE, _read(name="before", arc={"name": "arc"}), _FROM_OUTPUT]
        run = _Run(tmp_workspace, monkeypatch, steps, _site(), outputs={"munich": CLUSTER_ID})
        for _ in range(2):
            azure.lists(CLUSTER_ID, "alpha")
            azure.lists(CLUSTER_ID, "alpha")
            run.execute()
            assert run.result.status is RunStatus.SUCCEEDED
        # Each run binds the plan's tools again, so each looks the cloud up once.
        assert azure.keys().count("cloud") == 2

    @pytest.mark.parametrize("value", [
        CLUSTER_ID.replace("rg-munich", "rg-berlin"),
        CLUSTER_ID.replace(SUBSCRIPTION, SUBSCRIPTION.replace("0", "1")),
        CLUSTER_ID.replace("Microsoft.Kubernetes/connectedClusters", "Microsoft.Compute/virtualMachines"),
        "arc",
    ], ids=["other-group", "other-subscription", "other-type", "not-an-id"])
    def test_an_output_that_is_not_the_sites_cluster_stops_that_site_without_a_call_or_a_claim(
        self, tmp_workspace, monkeypatch, azure, value,
    ):
        owned = CLUSTER_ID.replace("rg-munich", "rg-berlin")
        azure.lists(owned, "alpha")
        run = _Run(tmp_workspace, monkeypatch, [_RESOLVE, _FROM_OUTPUT], _site(), _site("berlin", "rg-berlin"),
                   outputs={"munich": value, "berlin": owned})
        operations = run.execute()
        refused = operations["munich", "inspect"]
        assert refused.status is OperationStatus.FAILED
        assert refused.failure == ProviderFailure("read-parent-invalid")
        assert refused.reason.local_message() == (
            f"'{value}' does not name one Arc cluster in the Site's subscription and resource group 'rg-munich'."
        )
        # The Site that owns the cluster still reads it.
        assert operations["berlin", "inspect"].status is OperationStatus.SUCCEEDED

    def test_a_preview_reads_and_claims_nothing(self, tmp_workspace, monkeypatch, azure):
        run = _Run(tmp_workspace, monkeypatch, [_RESOLVE, _FROM_OUTPUT, _consumer(tmp_workspace)], _site(),
                   _site("berlin", "rg-munich"))
        operations = run.execute(mode=PlanExecutionMode.PREVIEW)
        assert set(_statuses(operations).values()) == {OperationStatus.SUCCEEDED}
        assert azure.calls == [] and run.deployed == {}
        assert operations["munich", "inspect"].copy_outputs() == {}

    @pytest.mark.parametrize("fault", [RuntimeError, ValueError], ids=["escapes-the-worker", "caught-by-the-step"])
    def test_an_engine_fault_in_a_read_is_a_definite_failure(self, tmp_workspace, monkeypatch, azure, fault):
        azure.answer(_cluster_url(CLUSTER_ID), fault("engine fault"))
        run = _Run(tmp_workspace, monkeypatch, [_read(), _consumer(tmp_workspace)], _site())
        operations = run.execute()
        assert _statuses(operations) == {
            ("munich", "inspect"): OperationStatus.FAILED, ("munich", "report"): OperationStatus.NOT_RUN,
        }
        assert operations["munich", "inspect"].reason.code is OutcomeReasonCode.OPERATION_FAILED
        assert "engine fault" in operations["munich", "inspect"].reason.local_message()
        assert operations["munich", "inspect"].failure == ProviderFailure("read-failed")

    def test_sites_share_one_reader_until_a_plan_binds_its_tools(self, tmp_workspace, tmp_path):
        executor = Orchestrator(tmp_workspace).executor
        executor.bind_tool_paths(azure_cli=tmp_path / "first")
        started, readers = threading.Barrier(4), []

        def site():
            started.wait(10)
            readers.append(executor.arm_reader)

        threads = [threading.Thread(target=site) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert len(readers) == 4 and len({id(reader) for reader in readers}) == 1
        executor.bind_tool_paths(azure_cli=tmp_path / "second")
        assert executor.arm_reader is not readers[0]
        assert executor.arm_reader._tool() == str((tmp_path / "second").resolve())

    def test_a_plan_without_azure_cli_never_reads_with_another(self, tmp_workspace, monkeypatch, azure):
        executor = Orchestrator(tmp_workspace).executor
        executor.bind_tool_paths()
        result = executor.read_list(
            "arc-cluster-extensions", CLUSTER_ID, filter=None, subscription=SUBSCRIPTION, resource_group="rg-munich",
            step_name="inspect", site_name="munich", claim=lambda parent: None,
        )
        assert result.failure == ProviderFailure("tool-unavailable") and azure.calls == []

    def test_a_read_without_its_whole_list_cannot_carry_outputs(self):
        with pytest.raises(ValueError, match="has no outputs"):
            ReadResult(False, "inspect", "munich", outputs={"result": {}})


class TestReadStepStops:
    @pytest.mark.parametrize(("stop_at", "read", "calls"), [
        ("before", OperationStatus.CANCELLED, 0),
        ("cloud", OperationStatus.CANCELLED, 1),
        ("cluster", OperationStatus.CANCELLED, 2),
        ("first-page", OperationStatus.CANCELLED, 3),
        ("last-page", OperationStatus.SUCCEEDED, 4),
    ])
    def test_a_stop_ends_a_read_before_its_next_call_and_leaves_nothing_unknown(
        self, tmp_workspace, monkeypatch, azure, stop_at, read, calls,
    ):
        stop = threading.Event()

        def answer(point, document):
            def respond():
                if point == stop_at:
                    stop.set()
                return 0, json.dumps(document).encode(), b""
            return respond

        azure.answer("cloud", answer("cloud", cloud()))
        azure.answer(_cluster_url(CLUSTER_ID), answer("cluster", _cluster()))
        azure.answer(_extensions_url(CLUSTER_ID), answer("first-page", _page("alpha", token="next")))
        azure.answer(_extensions_url(CLUSTER_ID, "next"), answer("last-page", _page("beta")))
        run = _Run(tmp_workspace, monkeypatch, [_read(), _consumer(tmp_workspace)], _site())
        if stop_at == "before":
            original = run.orchestrator.executor.read_list

            def read_list(*args, **kwargs):
                stop.set()
                return original(*args, **kwargs)

            monkeypatch.setattr(run.orchestrator.executor, "read_list", read_list)
        operations = run.execute(stop_requested=stop)
        assert len(azure.calls) == calls
        assert _statuses(operations) == {
            ("munich", "inspect"): read, ("munich", "report"): OperationStatus.CANCELLED,
        }
        assert run.result.interrupted and run.result.exit_code == 130
        assert run.result.status is RunStatus.CANCELLED and run.deployed == {}
        reasons = {identity: operation.reason and operation.reason.code for identity, operation in operations.items()}
        assert reasons["munich", "report"] is OutcomeReasonCode.CANCELLED_BEFORE_START
        if read is OperationStatus.CANCELLED:
            stopped = operations["munich", "inspect"]
            assert stopped.copy_outputs() == {}
            assert (stopped.reason.code.value, stopped.reason.summary, stopped.reason.local_message()) == (
                ("cancelled-in-progress", "The operation was stopped before it finished.",
                 "Site Ops stopped the read before it finished. The read changed nothing.") if calls else
                ("cancelled-before-start", "The operation was cancelled before it started.",
                 "The operation was cancelled before it started.")
            )

    def test_an_interrupted_worker_never_leaves_a_read_unknown(self, tmp_workspace, deterministic_local_tools):
        result = _plan(tmp_workspace, [_read(), _consumer(tmp_workspace)], _site())
        [target] = result.plan.targets
        state = _TargetExecutionState(target)
        state.begin(target.operations[0])
        interrupted = state.snapshot_interrupted().site
        assert [operation.status for operation in interrupted.operations] == [
            OperationStatus.CANCELLED, OperationStatus.NOT_RUN,
        ]
        assert interrupted.operations[0].reason.code is OutcomeReasonCode.CANCELLED_IN_PROGRESS

    @pytest.mark.parametrize("workers", [1, 2])
    def test_an_interrupt_that_the_reader_catches_interrupts_the_run(self, tmp_workspace, monkeypatch, azure, workers):
        clusters = {name: CLUSTER_ID.replace("rg-munich", f"rg-{name}") for name in ("hamburg", "munich", "berlin")}
        stop, reported = threading.Event(), threading.Event()

        def interrupt():
            assert reported.wait(10), "hamburg must finish first"
            raise KeyboardInterrupt

        def berlin():
            # With two workers this Site can start before the interrupt. Nothing after its call may run.
            assert stop.wait(10), "the interrupt must stop the run"
            return 0, json.dumps(_cluster(clusters["berlin"])).encode(), b""

        azure.lists(clusters["hamburg"], "alpha")
        azure.answer(_cluster_url(clusters["munich"]), interrupt)
        azure.answer(_cluster_url(clusters["berlin"]), berlin)
        run = _Run(tmp_workspace, monkeypatch, [_read(), _consumer(tmp_workspace)],
                   *(_site(name, f"rg-{name}") for name in clusters), parallel=workers)
        deploy = run.orchestrator.executor.deploy_resource_group

        def report(**call):
            result = deploy(**call)
            reported.set()
            return result

        monkeypatch.setattr(run.orchestrator.executor, "deploy_resource_group", report)
        operations = run.execute(stop_requested=stop)
        assert run.result.interrupted and run.result.exit_code == 130
        assert run.result.status is RunStatus.CANCELLED
        assert {site for site, _ in run.deployed} == {"hamburg"}
        assert _statuses(operations) == {
            (site, step): OperationStatus.SUCCEEDED if site == "hamburg" else OperationStatus.CANCELLED
            for site in clusters for step in ("inspect", "report")
        }
        assert operations["munich", "inspect"].reason.code is OutcomeReasonCode.CANCELLED_IN_PROGRESS
        if workers == 1:
            assert _cluster_url(clusters["berlin"]) not in azure.keys()


def _waiting_line(kind, redacted=False) -> str:
    stream = io.StringIO()
    TextProgressReporter(stream, redacted=redacted)(ProgressEvent(
        kind=ProgressEventKind.OPERATION_WAITING, operation=OperationIdentity("munich", "inspect"),
        operation_kind=kind, elapsed=60,
    ))
    return stream.getvalue()


class TestReadStepProgress:
    def test_a_long_read_reports_that_it_is_reading(self):
        assert _waiting_line(OperationKind.READ) == "[munich] inspect: reading, 60s elapsed\n"
        assert _waiting_line(OperationKind.READ, redacted=True) == "[<site>] <step>: reading, 60s elapsed\n"
        assert _waiting_line(OperationKind.WAIT) == "[munich] inspect: waiting, 60s elapsed\n"

    def test_the_run_tells_the_reporter_which_kind_is_active(self):
        from siteops.orchestrator import _ProgressOwner

        now, events = [0.0], []
        owner = _ProgressOwner(events.append, clock=lambda: now[0])
        owner.emit(ProgressEvent(
            kind=ProgressEventKind.OPERATION_STARTED, operation=OperationIdentity("munich", "inspect"),
            operation_kind=OperationKind.READ,
        ))
        for now[0] in (60, 120):
            owner.waiting()
        assert [event.operation_kind for event in events] == [OperationKind.READ] * 3


_NAMED = "Arc cluster 'arc'"
_UNCONFIRMED = "Site Ops could not confirm that Azure CLI and every process it started stopped."
# Each reader error: the category it reports, and its local message, or None for the reader's own text.
_READ_FAILURES = {
    "INVALID_ID": ("read-parent-invalid", None),
    "TYPE_MISMATCH": ("read-parent-invalid", None),
    "NOT_FOUND": ("read-not-found", f"{_NAMED} was not found in resource group 'rg-munich'."),
    "THROTTLED": ("read-throttled", f"Azure throttled the read of {_NAMED}."),
    "SERVER_ERROR": ("read-server-error", f"Azure reported a server error for the read of {_NAMED}."),
    "TIMEOUT": (
        "read-timeout",
        f"The read of {_NAMED} did not finish within its limits, 120 seconds in all and 60 for each call to Azure.",
    ),
    "INVALID_OBSERVATION": (
        "read-response-invalid", f"Azure returned a response about {_NAMED} that Site Ops cannot use."),
    "READ_INCOMPLETE": (
        "read-incomplete",
        f"The read of {_NAMED} reached its limit of 64 extensions, 4 pages or 2 MiB of output before Azure returned "
        "the whole list.",
    ),
    "NOT_LOGGED_IN": ("not-logged-in", "Azure CLI is not signed in."),
    "TLS_VERIFICATION_DISABLED": (
        "tls-verification-disabled",
        f"The read of {_NAMED} did not start, because Azure CLI's TLS certificate verification is turned off.",
    ),
    "FORBIDDEN": (
        "read-authorization-failed", f"The account signed in to Azure CLI cannot read {_NAMED} or its extensions."),
    "INVALID_ENDPOINT": (
        "invalid-endpoint",
        f"The read of {_NAMED} did not start, because the active Azure CLI cloud's Resource Manager endpoint is not "
        "an HTTPS address that names only a host and optionally a port.",
    ),
    "SUBSCRIPTION_MISSING": (
        "subscription-not-visible",
        "The Site's subscription is not visible to the account signed in to Azure CLI. The read changed nothing. "
        "Run `az account list` to see the subscriptions this account can use.",
    ),
    "TOOL_MISSING": ("tool-unavailable", None),
    "FAILED": (
        "read-failed",
        f'The read of {_NAMED} failed. Run `az resource show --ids "{CLUSTER_ID}"` to see whether Azure CLI reports '
        "an error.",
    ),
    **dict.fromkeys((
        "INVALID_TYPE", "INVALID_API_VERSION", "RESPONSE_LIMIT", "UNSUPPORTED_FACT",
        "UNSUPPORTED_REFERENCE", "UNSUPPORTED_PROVIDER",
    ), ("read-failed", None)),
}


class TestReadStepFailures:
    def _fail(self, tmp_workspace, monkeypatch, azure, answer):
        azure.answer(_cluster_url(CLUSTER_ID), answer)
        run = _Run(tmp_workspace, monkeypatch, [_read(), _consumer(tmp_workspace)], _site())
        operations = run.execute()
        assert _statuses(operations) == {
            ("munich", "inspect"): OperationStatus.FAILED, ("munich", "report"): OperationStatus.NOT_RUN,
        }
        assert run.deployed == {} and operations["munich", "inspect"].copy_outputs() == {}
        return run, operations["munich", "inspect"]

    def test_every_reader_error_has_a_decided_outcome(self):
        assert set(_READ_FAILURES) | {"CANCELLED"} == set(_ERROR_TEXT)

    @pytest.mark.parametrize("code", _READ_FAILURES)
    def test_each_reader_error_reports_its_category_and_cause(self, tmp_workspace, monkeypatch, azure, code):
        category, message = _READ_FAILURES[code]
        run, operation = self._fail(tmp_workspace, monkeypatch, azure, ArmResourceError(code))
        assert operation.failure == ProviderFailure(category)
        assert operation.reason.local_message() == (message or _ERROR_TEXT[code])
        document = json.loads(serialize_run_json(run.result, PlanProjection.PUBLISHABLE, engine_version="1.0.0"))
        [group] = document["summary"]["operations"]["failureDiagnostics"]
        assert group == {"status": "failed", "count": 1, **provider_document(ProviderFailure(category))}
        if category.startswith("read-"):
            assert "changed nothing" in group["guidance"]
            assert "Confirm" not in group["guidance"]
        for platform in ("ado", "github"):
            logs, _, valid = _adapter().render(document, "DeploymentRun", 1, platform)
            assert valid and f"failed: {category}, 1 operation" in "\n".join(logs)

    @pytest.mark.parametrize("missing", ["list", "page"])
    def test_a_list_that_is_not_found_does_not_blame_the_cluster(self, tmp_workspace, monkeypatch, azure, missing):
        not_found = (3, b"", b'ERROR: Not Found({"error": {"code": "ResourceNotFound"}})')
        azure.answer(_extensions_url(CLUSTER_ID), _page("alpha", token="next") if missing == "page" else not_found)
        azure.answer(_extensions_url(CLUSTER_ID, "next"), not_found)
        run, operation = self._fail(tmp_workspace, monkeypatch, azure, _cluster())
        assert operation.failure == ProviderFailure("read-not-found")
        assert operation.reason.local_message() == (
            f"Azure returned {_NAMED}, but then reported that its list of extensions was not found."
        )

    @pytest.mark.parametrize(("page", "failed"), [(1, "page 1"), (2, "page 2")])
    def test_a_failed_list_names_the_command_that_repeats_the_list(self, tmp_workspace, monkeypatch, azure, page, failed):
        opaque = (1, b"", b"ERROR: private-server-text")
        azure.answer(_extensions_url(CLUSTER_ID), opaque if page == 1 else _page("alpha", token="next"))
        azure.answer(_extensions_url(CLUSTER_ID, "next"), opaque)
        _, operation = self._fail(tmp_workspace, monkeypatch, azure, _cluster())
        assert operation.failure == ProviderFailure("read-failed")
        assert operation.reason.local_message() == (
            f"Azure returned {_NAMED}, but the read of its extensions failed at {failed}. Run `az rest --method get --url "
            f'"{CLUSTER_ID}/providers/Microsoft.KubernetesConfiguration/extensions?api-version=2023-05-01"` to start the '
            "list again from page 1 and see whether Azure CLI reports an error."
        )

    def test_a_failed_cloud_lookup_names_the_command_that_repeats_it(self, tmp_workspace, monkeypatch, azure):
        azure.answer("cloud", (1, b"", b"ERROR: private-server-text"))
        _, operation = self._fail(tmp_workspace, monkeypatch, azure, _cluster())
        assert azure.keys() == ["cloud"] and operation.failure == ProviderFailure("read-failed")
        assert operation.reason.local_message() == (
            f"The read of {_NAMED} failed while Azure CLI looked up its active cloud, before any request. Run "
            "`az cloud show` to see whether Azure CLI reports an error."
        )

    def test_a_timeout_does_not_say_that_azure_cli_retries_the_read(self):
        # `az rest` sends each request once, so a throttled read ends as `read-throttled`.
        assert "throttl" not in provider_document(ProviderFailure("read-timeout"))["guidance"]

    def test_the_guidance_for_not_found_covers_the_cluster_and_the_list(self):
        document = provider_document(ProviderFailure("read-not-found"))
        assert document["summary"] == "The resource that a read step names, or the list that it reads, was not found."
        assert document["guidance"] == (
            "The read changed nothing. If the cluster was not found, check its name, the subscription and the resource "
            "group. If the list was not found, check in Azure that the cluster still exists and shows its extensions. "
            "The local error says which one. Then deploy again."
        )

    def test_the_guided_and_the_run_code_give_one_endpoint_remedy(self):
        run, guided = (REGISTRY[code].guidance for code in ("provider.invalid-endpoint", "inputs.resource.invalid-endpoint"))
        assert guided == f"The read did not start. {run}"
        assert "`az cloud show`" in run and run.endswith("Then run the command again.")

    def test_a_denied_read_names_the_identity_and_the_access_it_needs(self):
        assert provider_document(ProviderFailure("read-authorization-failed"))["guidance"] == (
            "The read changed nothing. Check which identity is signed in, or which one the pipeline uses, and give it "
            "read access to the resource that the step names and to the list, such as with the Reader role. Then "
            "deploy again."
        )
        assert "For unknown work" in provider_document(ProviderFailure("authorization-failed"))["guidance"]

    def test_a_call_that_may_still_run_says_what_to_do_about_it(self, tmp_workspace, monkeypatch, azure):
        _, operation = self._fail(tmp_workspace, monkeypatch, azure, ArmResourceError("FAILED", detail=_UNCONFIRMED))
        assert operation.failure == ProviderFailure("read-failed")
        assert operation.reason.local_message() == (
            f"The read of {_NAMED} failed. {_UNCONFIRMED} End any Azure CLI process from this read that is still "
            "running."
        )

    def test_nothing_that_azure_returned_reaches_any_document(self, tmp_workspace, monkeypatch, azure):
        body = b'ERROR: Not Found({"error": {"code": "ResourceNotFound", "message": "private-server-text"}})'
        run, operation = self._fail(tmp_workspace, monkeypatch, azure, (3, b"private-stdout", body))
        assert operation.failure == ProviderFailure("read-not-found")
        documents = [
            serialize_run_json(run.result, projection, engine_version="test") for projection in PlanProjection
        ]
        for text in (*documents, *(render_plain_run(run.result, redacted=redacted) for redacted in (True, False))):
            assert "private-" not in text and "ResourceNotFound" not in text
        for document in (*documents, render_plain_run(run.result, redacted=True)):
            assert "'arc'" not in document and "rg-munich" not in document

    @pytest.mark.parametrize(("value", "message"), [
        (None, "Step 'resolve' on Site 'munich' has no available outputs."),
        (["arc"], "Read step `arc.id` must resolve to a scalar value, got list."),
        (" ", "Read step `arc.id` must resolve to a non-empty value."),
    ], ids=["missing", "list", "blank"])
    def test_an_output_that_gives_no_id_points_at_the_output(self, tmp_workspace, monkeypatch, azure, value, message):
        run = _Run(tmp_workspace, monkeypatch, [_RESOLVE, _FROM_OUTPUT], _site(), outputs={"munich": value})
        operation = run.execute()["munich", "inspect"]
        assert operation.status is OperationStatus.FAILED and azure.calls == []
        assert operation.failure == ProviderFailure("read-parent-invalid")
        assert operation.reason.local_message() == message
