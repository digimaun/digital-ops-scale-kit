"""The live read step checks, run without Azure.

The real engine and reader run the fixture workspace. Stand-ins answer Azure
CLI and submit the deployments, so each test can make one part wrong and see
which live check fails.
"""

import json
import re
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from siteops.diagnostics import ProviderFailure
from siteops.executor import AzCliExecutor, DeploymentResult
from siteops.results import OperationStatus
from tests.integration import test_read_steps_manifest as phase
from tests.integration.helpers import releases
from tests.scripted_azure_cli import ORIGIN, ScriptedAzureCli

pytest_plugins = ("pytester",)

SUBSCRIPTION = "0f1e2d3c-0000-4000-8000-00000000abcd"
CLUSTERS = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/planted-group/providers/Microsoft.Kubernetes/connectedClusters"
CLUSTER_ID = f"{CLUSTERS}/planted-cluster"
KIND = "Microsoft.KubernetesConfiguration/extensions"
RUN = phase.run_read_steps
PLANTED = (SUBSCRIPTION, "planted-group", "planted-cluster", "planted-aio", "planted-store", "planted-site",
           "planted-setting", "planted-raw")
LISTING, FILTER, RECEIVED, REFUSED, MISSING, PUBLISHED = CHECKS = tuple(
    name for name in vars(phase.TestReadSteps) if name.startswith("test_")
)


def _row(name, extension_type, **properties):
    return {"id": f"{CLUSTER_ID}/providers/{KIND}/{name}", "name": name, "type": KIND, "properties": {
        "extensionType": extension_type, "version": None, "currentVersion": "1.4.112", "releaseTrain": "stable",
        "provisioningState": "Succeeded", "configurationSettings": {"secret": "planted-setting"}, **properties,
    }}


ROWS = (_row("planted-store", "microsoft.azure.secretstore"), _row("planted-aio", "microsoft.iotoperations"))


class _World:
    """What Azure holds and answers. `reads` replaces what one read step is given, and `deploy` what one step returns."""

    def __init__(self, monkeypatch, tmp_path):
        self.listings, self.reads, self.deploy = [ROWS, ROWS], {}, {}
        self.missing = (3, b"", b'ERROR: Not Found({"error": {"code": "ResourceNotFound", "message": "planted-raw"}})')
        self.sites = {"planted-site": SimpleNamespace(
            name="planted-site", subscription=SUBSCRIPTION, resource_group="planted-group", location="eastus2",
            parameters={"clusterName": "planted-cluster", "other": "planted-setting"},
        )}
        self.submitted, self._lock = [], threading.Lock()
        self._cli = ScriptedAzureCli(monkeypatch, tmp_path)
        monkeypatch.setattr(releases, "run_az", self._list)
        monkeypatch.setattr(AzCliExecutor, "deploy_resource_group", lambda _, **call: self._deploy(**call))
        self.load_site = self.sites.__getitem__

    def _list(self, args, **_):
        assert args[args.index("--url") + 1] == f"{CLUSTER_ID}/providers/{KIND}?api-version=2023-05-01"
        return SimpleNamespace(stdout=json.dumps({"value": self.listings.pop(0)}))

    def _deploy(self, *, step_name, site_name, parameters, template_path, deployment_name, **_):
        """Evaluate the check template as Azure does, leaving null properties out of its object output."""
        template = json.loads(template_path.read_text(encoding="utf-8"))
        assert template["resources"] == [] and set(parameters) == set(template["parameters"])
        with self._lock:
            self.submitted.append((site_name, step_name))
        if step_name in self.deploy:
            return self.deploy[step_name](parameters["installed"], step_name, site_name, deployment_name)
        installed = parameters["installed"]
        if not installed["items"]:
            refusal = re.search(r"fail\('([^']*)'\)", template["outputs"]["count"]["value"])[1]
            return _failed(f"(DeploymentOutputEvaluationFailed) planted-raw: '{refusal}'")(
                installed, step_name, site_name, deployment_name)
        return _received(lambda result: result)(installed, step_name, site_name, deployment_name)

    def run(self):
        url = f"{ORIGIN}{CLUSTER_ID}"
        for step in ("read-installed", "read-aio", "read-absent", "after-refusal"):
            self._cli.answer(f"{url}?api-version=2026-05-01".encode(), {
                "id": CLUSTER_ID, "name": "planted-cluster", "type": "Microsoft.Kubernetes/connectedClusters"})
            self._cli.answer(f"{url}/providers/{KIND}?api-version=2023-05-01".encode(),
                             {"value": self.reads.get(step, ROWS)})
        self._cli.answer(f"{ORIGIN}{CLUSTERS}/{phase.MISSING_CLUSTER}?api-version=2026-05-01".encode(), self.missing)
        return RUN(self, tuple(self.sites))


def _received(change, count=None):
    def submit(installed, step, site, deployment):
        output = change(phase._without_nulls(installed))
        return DeploymentResult(True, step, site, deployment, outputs={
            "installed": {"type": "Object", "value": output},
            "count": {"type": "Int", "value": len(installed["items"]) if count is None else count},
        })
    return submit


def _failed(error, category="other"):
    return lambda _, step, site, deployment: DeploymentResult(
        False, step, site, deployment, error=error, failure=ProviderFailure(category),
    )


@pytest.fixture
def world(monkeypatch, tmp_path, deterministic_local_tools):
    return _World(monkeypatch, tmp_path)


def _failures(run) -> dict[str, str]:
    """Each live check that fails for this run, with its message."""
    found = {}
    for name in CHECKS:
        try:
            getattr(phase.TestReadSteps(), name)(run)
        except pytest.fail.Exception as failure:
            found[name] = str(failure)
    return found


def test_a_correct_run_passes_every_check_with_two_deployments(world):
    world.sites["planted-fleet"] = SimpleNamespace(name="planted-fleet", resource_group="")
    assert _failures(world.run()) == {}
    assert world.submitted == [("planted-site", "accept-installed"), ("planted-site", "refuse-absent")]
    assert world.listings == []


def _aio(**properties):
    return [ROWS[0], _row("planted-aio", "microsoft.iotoperations", **properties)]


@pytest.mark.parametrize(("part", "value", "failed"), [
    ("reads", {"read-installed": ROWS[1:]}, {LISTING: "the read holds 1 extensions"}),
    ("reads", {"read-installed": _aio(currentVersion="1.4.111")}, {LISTING: "differ in ['currentVersion']"}),
    ("reads", {"read-installed": _aio(version="1.4.112")}, {LISTING: "differ in ['version']"}),
    ("listings", [ROWS, [*ROWS, _row("planted-new", "contoso.new")]], {LISTING: "3 after it"}),
    ("listings", [ROWS, _aio(releaseTrain="preview")], {}),
    ("listings", [_aio(releaseTrain="preview"), ROWS], {}),
    ("reads", {"read-aio": ROWS[:1]}, {FILTER: "step 'read-aio' kept 0 extensions. Expected the 1"}),
    ("reads", {"read-aio": [_row("planted-store", "microsoft.iotoperations")]}, {FILTER: "step 'read-aio' kept 1"}),
    ("reads", {"read-absent": [_row("planted-x", "contoso.never-installed")]},
     {FILTER: "step 'read-absent' kept 1", REFUSED: "'refuse-absent' ended succeeded"}),
    ("deploy", {"accept-installed": _received(lambda result: {**result, "items": result["items"][1:]})},
     {RECEIVED: "received another result"}),
    ("deploy", {"accept-installed": _received(lambda result: {**result, "clusterId": None})},
     {RECEIVED: "received another result"}),
    ("deploy", {"accept-installed": _received(lambda result: result, count=1)}, {RECEIVED: "received another result"}),
    ("deploy", {"refuse-absent": _failed("(Conflict) planted-raw")}, {REFUSED: "another reason than its refusal"}),
    ("deploy", {"refuse-absent": _failed(phase.REFUSAL, "template-invalid")},
     {REFUSED: "with category template-invalid. Expected failed with category other"}),
    ("missing", (1, b"", b'ERROR: Forbidden({"error": {"code": "AuthorizationFailed", "message": "planted-raw"}})'),
     {MISSING: "with category read-authorization-failed. Expected failed with category read-not-found"}),
], ids=["read-lacks-one", "read-version", "read-null-differs", "extension-appeared", "value-settled",
        "value-settled-first", "filter-drops", "filter-keeps-another", "filter-keeps-any", "template-lacks-one", "template-lacks-cluster", "template-count",
        "other-refusal", "other-category", "missing-cluster-denied"])
def test_a_wrong_result_fails_the_check_that_owns_it(world, part, value, failed):
    setattr(world, part, value)
    failures = _failures(world.run())
    assert set(failures) == set(failed)
    for check, message in failed.items():
        assert message in failures[check]
        assert [value for value in PLANTED if value in failures[check].replace("Site 'planted-site'", "")] == []


@pytest.mark.parametrize(("change", "message"), [
    (lambda result: result["items"].append(result["items"][0]), "the read holds 3 extensions"),
    (lambda result: result.update(clusterId=result["clusterId"] + "-2"), "names another cluster"),
    (lambda result: result["items"][0].update(configurationSettings={}), "lacks a field or holds another"),
    (lambda result: result["items"][0].pop("releaseTrain"), "lacks a field or holds another"),
], ids=["twice", "other-cluster", "extra-field", "lost-field"])
def test_a_result_that_the_reader_should_never_build_fails_the_listing_check(world, monkeypatch, change, message):
    read = phase._read

    def changed(*args):
        result = json.loads(json.dumps(read(*args)))
        change(result)
        return result

    run = world.run()
    monkeypatch.setattr(phase, "_read", changed)
    assert message in _failures(run)[LISTING]


@pytest.mark.parametrize(("site", "step", "check"), [
    ("planted-site", "after-refusal", REFUSED), (phase.MISSING_SITE, "read-aio", MISSING),
    (phase.MISSING_SITE, "after-refusal", MISSING),
])
def test_a_step_that_runs_after_a_failure_fails_the_check(world, site, step, check):
    run = world.run()
    sites = tuple(SimpleNamespace(target=item.target, operations=tuple(
        SimpleNamespace(identity=operation.identity, status=OperationStatus.SUCCEEDED, failure=None)
        if (item.target, operation.identity.step) == (site, step) else operation for operation in item.operations
    )) for item in run.result.sites)
    getattr(phase.TestReadSteps(), check)(run)
    with pytest.raises(pytest.fail.Exception, match=f"step '{step}' ended succeeded"):
        getattr(phase.TestReadSteps(), check)(replace(run, result=SimpleNamespace(sites=sites)))


@pytest.mark.parametrize("document", ["serialize_run_json", "render_plain_run"])
@pytest.mark.parametrize("value", ["PLANTED-AIO", CLUSTER_ID], ids=["name", "id"])
def test_a_published_document_that_holds_a_returned_value_fails_the_check(world, monkeypatch, document, value):
    run, render = world.run(), getattr(phase, document)
    monkeypatch.setattr(phase, document, lambda *args, **options: render(*args, **options) + f" {value} ")
    failures = _failures(run)
    assert set(failures) == {PUBLISHED}
    assert "planted" not in failures[PUBLISHED].casefold()


def test_the_run_waits_until_aio_reports_its_version(world, monkeypatch):
    world.listings = [_aio(currentVersion=None), ROWS, ROWS]
    poll = phase.poll_az_observation
    waits = []
    monkeypatch.setattr(phase, "poll_az_observation", lambda read, **options: poll(read, sleep=waits.append, **options))
    assert _failures(world.run()) == {}
    assert len(waits) == 1


def test_no_failure_publishes_a_private_value_under_the_workflow_options(world, pytester, monkeypatch):
    """The job log and the JUnit report are public, and `--tb=long` renders each frame of an ordinary failure."""
    world.reads = {"read-installed": _aio(currentVersion="1.4.111"), "read-aio": ROWS[:1]}
    world.deploy = {
        "accept-installed": _received(lambda result: {**result, "items": []}),
        "refuse-absent": _failed("(Conflict) planted-raw"),
    }
    world.missing = (1, b"", b"ERROR: planted-raw")
    published = phase.render_plain_run
    monkeypatch.setattr(phase, "render_plain_run", lambda *args, **options: published(*args, **options) + " planted-aio ")
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    values = pytester.path / "mask-values"
    monkeypatch.setenv("MASK_VALUES_FILE", str(values))
    monkeypatch.setattr(phase, "world", world, raising=False)
    pytester.makeini("[pytest]\nmarkers = integration: live\n")
    pytester.makeconftest("""
        import pytest
        from tests.integration import test_read_steps_manifest as phase

        @pytest.fixture(scope="session")
        def orchestrator():
            return phase.world

        @pytest.fixture(scope="session")
        def aio_install_result():
            from types import SimpleNamespace
            return SimpleNamespace(sites=tuple(SimpleNamespace(target=name) for name in phase.world.sites))
    """)
    pytester.makepyfile(test_live="from tests.integration.test_read_steps_manifest import *")
    monkeypatch.setattr(phase, "run_read_steps", lambda *_: world.run())
    result = pytester.runpytest_inprocess("-v", "-m", "integration", "--tb=long", "--junitxml=report.xml")
    result.assert_outcomes(failed=len(CHECKS))
    text = result.stdout.str() + result.stderr.str() + (pytester.path / "report.xml").read_text(encoding="utf-8")
    assert [value for value in PLANTED if value in text] == []
    assert {"planted-aio", "planted-store", f"{CLUSTER_ID}/providers/{KIND}/planted-aio"} <= set(
        values.read_text(encoding="utf-8").splitlines())


def test_an_unexpected_error_in_the_run_publishes_only_its_type(world, monkeypatch):
    monkeypatch.setattr(releases, "run_az", lambda *_, **__: SimpleNamespace(stdout='{"value": [{"id": "planted-raw"}]}'))
    install = SimpleNamespace(sites=(SimpleNamespace(target="planted-site"),))
    with pytest.raises(pytest.fail.Exception) as failure:
        phase.read_run.__wrapped__(world, install)
    assert str(failure.value) == "The read steps run stopped with KeyError. Run it locally for the detail."
