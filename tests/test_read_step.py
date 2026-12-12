# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Unit tests for the `type: read` step: its grammar, validation and features."""

from pathlib import Path

import pytest
import yaml

from siteops.diagnostics import ContentError
from siteops.models import (
    NEWER_ENGINE_HINT,
    Manifest,
    ReadCluster,
    ReadStep,
    Site,
    _parse_inline_step,
)
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    CapabilityKind,
    DataReference,
    InputStatus,
    LiteralValue,
    OperationIdentity,
    OperationKind,
    OutputValue,
    PlanDisposition,
    PlanIntent,
    PlanProjection,
    ReadOperation,
    SkipReasonCode,
    render_plain_plan,
    serialize_plan,
)
from siteops.workspace_compatibility import READ_STEPS_FEATURE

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
        '"contentVersion": "1.0.0.0", "resources": []}', encoding="utf-8",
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
        ({"name": "{{ site.parameters.missing }}"}, "content.other", "`arc.name` did not resolve for Site 'munich'."),
        ({"name": "{{ site.parameters.cluster }}"}, "content.invalid-type",
         "`arc.name` resolved to a non-string value for Site 'munich'."),
    ], ids=["unresolved", "not-text"])
    def test_a_site_value_the_read_cannot_use_is_refused(self, tmp_workspace, arc, code, message):
        issues = _validation(tmp_workspace, [_read(arc=arc)], _site(parameters={"cluster": ["arc"]}))
        assert issues == [(code, f"Step 'inspect' (type: read) {message}")]

    def test_only_sites_the_step_applies_to_are_checked(self, tmp_workspace):
        step = _read(arc={"name": "arc", "resourceGroup": "rg-munich"}, when="{{ site.labels.read == 'yes' }}")
        sites = (
            _site(labels={"read": "yes"}),
            _site("berlin", "rg-berlin", labels={"read": "no"}),
            _site("fleet", None),
        )
        assert _validation(tmp_workspace, [step], *sites) == []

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
            "         cluster: {{ site.parameters.clusterName }}",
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
        codes = [diagnostic.code for diagnostic in result.diagnostics]
        assert codes == ["operation-preparation.invalid", "content.read-step-invalid"]
        assert result.diagnostics[1].detail == (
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
