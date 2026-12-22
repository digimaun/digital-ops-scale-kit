"""How Site files are read: the values they deliver and the refusals they give.

The tests pin what configured and saved Sites deliver to preparation, from the
file through overlays and templates, and how the Site readers refuse a file
they cannot read, on every route that reads one.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from siteops import cli, yamlio
from siteops.content_interface import read_content_interface
from siteops.diagnostics import ContentError
from siteops.executor import DeploymentResult
from siteops.guided_inputs import load_direct_site
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanIntent, PlanStatus, resolve_plan_value

SUB = "00000000-0000-0000-0000-000000000001"
HEAD = f"apiVersion: siteops/v1\nkind: Site\nname: plant\nsubscription: '{SUB}'\nresourceGroup: rg-plant\nlocation: eastus\n"
TEMPLATE = {
    "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
    "contentVersion": "1.0.0.0",
    "resources": [],
    "parameters": {
        "copied": {"type": "object", "nullable": True},
        "rendered": {"type": "string", "nullable": True},
        "tierName": {"type": "string", "nullable": True},
    },
}


class _Executor:
    def bind_tool_paths(self, **kwargs):
        pass

    def deploy_resource_group(self, **kwargs):
        return DeploymentResult(success=True, site_name=kwargs["site_name"], step_name=kwargs["step_name"],
                                deployment_name=kwargs["deployment_name"], outputs={})

    def close(self):
        pass


def _write(root: Path, relative: str, content) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, str):
        content = json.dumps(content) if path.suffix == ".json" else yaml.safe_dump(content, sort_keys=False)
    path.write_text(content, encoding="utf-8")
    return path


def _workspace(root: Path, site: str = HEAD, *, parameters=None, sites=("plant",), when=None) -> Path:
    """A workspace with one Site, one step and one manifest parameter file, returning the manifest path."""
    _write(root, "sites/plant.yaml", site)
    _write(root, "templates/widget.json", TEMPLATE)
    _write(root, "parameters/shared.yaml", parameters or {"tierName": "{{ site.labels.tier? }}"})
    step = {"name": "widget", "template": "templates/widget.json", "scope": "resourceGroup"}
    if when is not None:
        step["when"] = when
    manifest = {"apiVersion": "siteops/v1", "kind": "Manifest", "name": "widget",
                "parameters": ["parameters/shared.yaml"], "steps": [step]}
    if sites is not None:
        manifest["sites"] = list(sites)
    return _write(root, "manifests/widget.yaml", manifest)


def _plan(root: Path, manifest: Path, **options):
    """The parameters preparation gives the first target, or the diagnostic codes when it refuses."""
    result = Orchestrator(root, executor=_Executor(), **options.pop("engine", {})).build_plan(
        manifest, intent=PlanIntent.EXECUTABLE, **options,
    )
    if result.status is not PlanStatus.PLANNED:
        return [item.code for item in result.diagnostics]
    if not result.plan.targets or not result.plan.targets[0].operations:
        return {}
    return resolve_plan_value(result.plan.targets[0].operations[0].details.parameters, {})


def _cli(monkeypatch, capsys, *arguments):
    """Run the CLI in this process and return its exit code, stdout and stderr."""
    monkeypatch.setattr(sys, "argv", ["siteops", *arguments])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("No tool runs while Sites are read"))
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    captured = capsys.readouterr()
    return exit_.value.code, captured.out, captured.err


def _nested(depth: int) -> str:
    """A flow list that nests `depth` lists deep."""
    return "[" * depth + "1" + "]" * depth


def _alias_chain(levels: int, per: int = 4) -> str:
    """Properties whose last value nests `levels * per` lists deep through aliases, at a shallow syntax depth."""
    lines = ["properties:", "  a0: &a0 " + _nested(per)]
    lines += [f"  a{i}: &a{i} " + "[" * per + f"*a{i - 1}" + "]" * per for i in range(1, levels)]
    return "\n".join(lines) + "\n"


# Values that configured and saved Sites deliver to preparation.

@pytest.mark.usefixtures("deterministic_local_tools")
def test_an_anchored_metadata_mapping_delivers_its_normalized_labels_through_an_alias(tmp_path):
    """Normalization runs on the file as loaded, so a bare `labels:` reads as `{}` wherever the alias leads."""
    site = (
        "apiVersion: siteops/v1\nkind: Site\nmetadata: &meta\n  name: plant\n  labels:\n"
        f"spec:\n  subscription: '{SUB}'\n  resourceGroup: rg-plant\n  location: eastus\n"
        "  properties:\n    copy: *meta\n"
    )
    manifest = _workspace(tmp_path, site, parameters={"copied": "{{ site.properties.copy }}"})
    assert _plan(tmp_path, manifest) == {"copied": {"name": "plant", "labels": {}}}


@pytest.mark.parametrize("overlay", ["# only a comment\n", "", "[]\n"], ids=["comment", "empty", "empty-list"])
def test_an_overlay_without_values_changes_nothing(tmp_path, overlay):
    _workspace(tmp_path, HEAD + "labels:\n  tier: gold\nproperties:\n  kept: 1\n")
    before = Orchestrator(tmp_path).load_site("plant")
    _write(tmp_path, "sites.local/plant.yaml", overlay)
    after = Orchestrator(tmp_path).load_site("plant")
    assert (after.labels, after.properties, after.parameters) == (before.labels, before.properties, before.parameters)


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_set_renders_the_same_through_configured_and_saved_sites(tmp_path):
    """Integer members hash the same in every run, so the order a template embeds is fixed."""
    members = "{13: null, 5: null, 21: null, 2: null, 34: null, 8: null, 1: null, 3: null}"
    site = HEAD + f"properties:\n  values: !!set {members}\n"
    manifest = _workspace(tmp_path, site, parameters={"rendered": "values {{ site.properties.values }}"})
    configured = _plan(tmp_path, manifest)
    saved = _plan(tmp_path, manifest, sites=[load_direct_site(_write(tmp_path, "saved.yaml", site))])
    assert configured == saved == {"rendered": "values {1, 2, 3, 34, 5, 8, 13, 21}"}


# A nested overlay or template that writes a bare `labels:` without `spec` keeps
# clearing the labels before it, as v1.0.0b7 does. `spec: {}` keeps them.

def _layered(root: Path, route: str, *, with_spec: bool) -> dict:
    """Write a Site whose labels a later nested file clears, and return the Orchestrator options for the route."""
    clearing = "apiVersion: siteops/v1\nkind: {kind}\nmetadata:\n  labels:\n" + ("spec: {{}}\n" if with_spec else "")
    nested = (
        f"apiVersion: siteops/v1\nkind: Site\nmetadata:\n  name: plant\n  labels:\n    tier: gold\n"
        f"spec:\n  subscription: '{SUB}'\n  resourceGroup: rg-plant\n  location: eastus\n"
    )
    _workspace(root, nested)
    if route == "local overlay":
        _write(root, "sites.local/plant.yaml", clearing.format(kind="Site"))
        return {}
    if route == "extra directory":
        _write(root, "extra/plant.yaml", clearing.format(kind="Site"))
        return {"extra_trusted_sites_dirs": [root / "extra"]}
    _write(root, "sites/grand.yaml", "apiVersion: siteops/v1\nkind: SiteTemplate\nmetadata:\n  labels:\n    tier: gold\n")
    _write(root, "sites/parent.yaml", clearing.format(kind="SiteTemplate") + "inherits: grand.yaml\n")
    _write(root, "sites/plant.yaml", nested.replace("  labels:\n    tier: gold\n", "") + "inherits: parent.yaml\n")
    return {}


ROUTES = ["local overlay", "extra directory", "template chain"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_a_bare_nested_labels_key_keeps_its_released_effect(tmp_path, route, with_spec):
    options = _layered(tmp_path, route, with_spec=with_spec)
    labels = Orchestrator(tmp_path, **options).load_site("plant").labels
    assert labels == ({"tier": "gold"} if with_spec else {})


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_cleared_labels_decide_selection_conditions_and_optional_labels_as_released(tmp_path, with_spec):
    _layered(tmp_path, "local overlay", with_spec=with_spec)
    by_label = _workspace(tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"), sites=None)
    selected = _plan(tmp_path, by_label, selector="tier=gold")
    assert selected == ({"tierName": "gold"} if with_spec else ["plan.targeting.empty"])
    named = _workspace(tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"))
    assert _plan(tmp_path, named) == ({"tierName": "gold"} if with_spec else {})
    gated = _workspace(
        tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"),
        when="{{ site.labels.tier == 'gold' }}",
    )
    result = Orchestrator(tmp_path, executor=_Executor()).build_plan(gated, intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED
    (operation,) = result.plan.targets[0].operations
    assert (operation.skip_reason is None) is with_spec


@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_show_sources_reports_the_released_labels(tmp_path, monkeypatch, capsys, with_spec):
    _layered(tmp_path, "local overlay", with_spec=with_spec)
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", "plant", "--show-sources")
    assert code == 0, err
    assert ("tier" in out) is with_spec


# Limits that the Site, parameter and inspection readers keep.

def test_sites_reports_a_file_it_cannot_load_on_stderr_beside_a_readable_site(tmp_path, monkeypatch, capsys):
    _workspace(tmp_path)
    _write(tmp_path, "sites/other.yaml", HEAD.replace("name: plant", "name: other") + _alias_chain(26))
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", "--output", "json")
    assert (code, out) == (1, "")
    assert "other: sites/other.yaml holds a value that nests more than 100 levels deep" in err
    assert "listing is incomplete" in err


def test_a_site_nested_past_the_decoded_limit_through_aliases_keeps_its_text(tmp_path):
    _workspace(tmp_path, HEAD + _alias_chain(26))
    with pytest.raises(ContentError) as error:
        Orchestrator(tmp_path).load_site("plant")
    assert error.value.diagnostic.code == "content.site-too-large"
    assert str(error.value) == (
        "sites/plant.yaml holds a value that nests more than 100 levels deep. Write it with fewer levels."
    )


@pytest.mark.parametrize("levels,refused", [(24, False), (25, True)])
def test_a_parameter_file_keeps_its_decoded_depth_limit_through_aliases(tmp_path, levels, refused):
    """The root mapping and four lists per alias level: 24 levels nest 97 containers, 25 levels 101."""
    path = _write(tmp_path, "parameters/deep.yaml", _alias_chain(levels).replace("properties:", "values:"))
    engine = Orchestrator(tmp_path)
    if not refused:
        assert engine.load_parameters(path)["values"]
        return
    with pytest.raises(ContentError, match=r"cannot be read: it nests deeper than 100 levels\.$"):
        engine.load_parameters(path)


@pytest.mark.parametrize("depth,refused", [(40, False), (41, True)])
def test_the_inspection_reader_keeps_its_depth(depth, refused):
    if not refused:
        assert yamlio.load_bounded(_nested(depth)) is not None
        return
    with pytest.raises(yamlio.YamlStructureLimitError, match="inspection limit"):
        yamlio.load_bounded(_nested(depth))


@pytest.mark.parametrize("count,refused", [(4999, False), (5000, True)])
def test_the_inspection_reader_keeps_its_node_count(count, refused):
    """A mapping of `count` pairs holds the mapping, each key and each value: 1 + 2 * count nodes."""
    document = "{" + ", ".join(f"k{i}: {i}" for i in range(count)) + "}"
    if not refused:
        assert len(yamlio.load_bounded(document)) == count
        return
    with pytest.raises(yamlio.YamlStructureLimitError):
        yamlio.load_bounded(document)


@pytest.mark.parametrize("depth,refused", [(4, False), (5, True)])
def test_the_content_interface_keeps_its_depth(tmp_path, depth, refused):
    """The interface document nests three levels before a neutral value, so a value of `depth` lists adds that many."""
    path = _write(tmp_path, "contracts/content-interface.yaml", (
        "apiVersion: siteops/v1\nkind: ContentInterface\nfeatures:\n  - name: example.widget/v1\n"
        f"    sitePaths:\n      parameters.widget: {_nested(depth)}\n"
    ))
    with pytest.raises(ContentError) as error:
        read_content_interface(path)
    expected = "within the size limits" if refused else "neutral value"
    assert expected in str(error.value)
