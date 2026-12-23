"""Output guide examples use the engine's actual publishable contracts."""

import json
import re
from pathlib import Path

import pytest

from siteops import __version__, process_supervision
from siteops.arm_resources import _ERROR_TEXT
from siteops.diagnostics import REGISTRY, ProviderFailure
from siteops.orchestrator import Orchestrator
from siteops.planning import OperationIdentity, OperationKind, PlanProjection, TargetKind
from siteops.reporting import render_plain_run, serialize_run_json
from siteops.results import (
    OperationResult,
    OperationStatus,
    OutcomeReason,
    OutcomeReasonCode,
    RunResult,
    SiteResult,
)
from tests.test_content_diagnostics import workspace

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def _examples():
    return [json.loads(block) for block in re.findall(
        r"```json\n(.*?)\n```", (DOCS / "run-output.md").read_text(encoding="utf-8"), re.DOTALL,
    )]


def _operation(site, step, status, failure=None):
    reason = None if status is OperationStatus.SUCCEEDED else OutcomeReason(
        OutcomeReasonCode.CONDITION_FALSE if status is OperationStatus.SKIPPED else OutcomeReasonCode.OPERATION_FAILED,
    )
    return OperationResult(OperationIdentity(site, step), OperationKind.DEPLOYMENT, status, 0,
                           reason=reason, failure=failure)


def _document(sites):
    return json.loads(serialize_run_json(RunResult.from_sites(tuple(sites), elapsed=0),
                                        PlanProjection.PUBLISHABLE, engine_version=__version__))


@pytest.mark.parametrize("engine_version", [__version__, "9.8.7"])
def test_documented_validation_and_successful_run_match_real_results(tmp_path, monkeypatch, engine_version):
    monkeypatch.setitem(globals(), "__version__", engine_version)
    root = workspace(tmp_path, "valid")
    validation = Orchestrator(root).validate(root / "manifests" / "smoke.yaml").document("publishable", __version__)
    assert validation["summary"]["targetResolution"] == "not-requested"
    sites = [
        SiteResult.from_operations(target=name, kind=TargetKind.RESOURCE_GROUP, elapsed=0, operations=(
            _operation(name, "first", OperationStatus.SUCCEEDED),
            _operation(name, "second", OperationStatus.SKIPPED if index else OperationStatus.SUCCEEDED),
        ))
        for index, name in enumerate(("one", "two"))
    ]
    examples = {item["kind"]: item for item in _examples() if "kind" in item}
    for example in examples.values():
        example["engine"]["version"] = __version__
    assert examples["ValidationResult"] == validation
    assert examples["DeploymentRun"] == _document(sites)


def test_documented_plain_failure_guidance_matches_rendered_output(monkeypatch):
    monkeypatch.setattr("siteops.terminal.line_width", lambda *args: 72)
    operation = _operation("example", "first", OperationStatus.FAILED)
    site = SiteResult.from_operations(target="example", kind=TargetKind.RESOURCE_GROUP, operations=(operation,), elapsed=0)
    output = render_plain_run(RunResult.from_sites((site,), elapsed=0), redacted=False)
    section = re.search(r"  Failure diagnostics\n  -+\n.*?(?=\n\n)", output, re.DOTALL)
    assert section is not None
    text = (DOCS / "run-output.md").read_text(encoding="utf-8")
    assert section.group() in text


def test_documented_failure_aggregate_matches_logical_operations_and_registry():
    operations = (
        _operation("example", "first", OperationStatus.FAILED,
                   ProviderFailure("subscription-not-visible", "SubscriptionNotFound")),
        _operation("example", "second", OperationStatus.UNKNOWN, ProviderFailure("timeout")),
    )
    site = SiteResult.from_operations(target="example", kind=TargetKind.RESOURCE_GROUP, operations=operations, elapsed=0)
    expected = _document((site,))["summary"]["operations"]
    examples = [item for item in _examples() if "failureDiagnostics" in item]
    assert examples == [expected]


def test_the_diagnostic_guide_quotes_the_sigchld_refusal_as_a_deployment_step_reports_it():
    guide = " ".join((DOCS / "diagnostics.md").read_text(encoding="utf-8").split())
    assert f"`{process_supervision._sigchld_refusal('Azure CLI')}`" in guide


_PROXY_GUIDE = "https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy"


def _flat(text):
    return " ".join(text.replace("`", "").split()).lower()


def _guide_entry(code):
    """The paragraph under `## inputs.resource.<code>` and any headings that share it."""
    text = (DOCS / "diagnostics.md").read_text(encoding="utf-8")
    after = text.split(f"\n## inputs.resource.{code}\n", 1)[1]
    return re.sub(r"\A(?:## [^\n]*\n)*\n", "", after).split("\n## ", 1)[0]


def _table_row(path, code):
    rows = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(f"| `{code}` |")]
    assert len(rows) == 1, f"{path.name} needs one `{code}` row"
    return rows[0]


@pytest.mark.parametrize(("code", "remedies"), [
    ("timeout", ["If Azure is throttling reads, wait a few minutes before you retry"]),
    ("throttled", ["Wait a few minutes, then run the command again"]),
    ("server-error", ["Run the command again later"]),
    ("tls-verification-disabled", [
        "for any nonempty value, including 0 and false",
        "a CA bundle that also holds the proxy's certificate",
        _PROXY_GUIDE,
    ]),
    ("invalid-endpoint", [
        "an HTTPS address that names only a host and optionally a port",
        "az cloud show",
        "endpoints.resourceManager",
        "az cloud set --name <cloud> to select a cloud that has such an endpoint",
        "az cloud update --endpoint-resource-manager <address> to correct it",
    ]),
])
def test_a_read_failure_gives_one_remedy_on_every_surface(code, remedies):
    surfaces = {
        "the read's message": _ERROR_TEXT[code.upper().replace("-", "_")],
        "the registry guidance": REGISTRY[f"inputs.resource.{code}"].guidance,
        "the diagnostic guide": _guide_entry(code),
        "the troubleshooting table": _table_row(DOCS / "troubleshooting.md", code),
        "the plugin table": _table_row(
            ROOT / "plugins" / "siteops" / "skills" / "troubleshoot-siteops" / "references" / "errors.md", code,
        ),
    }
    for remedy in remedies:
        missing = [name for name, text in surfaces.items() if _flat(remedy) not in _flat(text)]
        assert not missing, f"{remedy!r} is missing from {missing}"


def test_the_endpoint_guidance_states_what_each_path_checks():
    """A guided read stops only when Azure CLI refuses plain HTTP. Only a list checks the endpoint's whole form."""
    refusal = "does not use https"
    read_surfaces = {
        "the troubleshooting table": _table_row(DOCS / "troubleshooting.md", "invalid-endpoint"),
        "the plugin table": _table_row(
            ROOT / "plugins" / "siteops" / "skills" / "troubleshoot-siteops" / "references" / "errors.md",
            "invalid-endpoint",
        ),
        "the guided inputs guide": (DOCS / "guided-inputs.md").read_text(encoding="utf-8"),
    }
    for name, text in read_surfaces.items():
        assert refusal in _flat(text), name
        assert "must be an https address" not in _flat(text), name
    guide = _flat(_guide_entry("invalid-endpoint"))
    assert refusal in guide
    assert "a resource list checks the endpoint itself before its first request" in guide


@pytest.mark.parametrize("name", ["run-output.md", "plan-output.md", "ci-cd-setup.md", "migrating.md", "guided-inputs.md"])
def test_diagnostic_guide_links_resolve_to_permanent_entries(name):
    text = (DOCS / name).read_text(encoding="utf-8")
    links = re.findall(r"\[[^\]]+\]\((diagnostics\.md(?:#[^\)]+)?)\)", text)
    assert links, f"{name} must link to the diagnostic index."
    headings = (DOCS / "diagnostics.md").read_text(encoding="utf-8")
    anchors = {
        re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        for title in re.findall(r"^#{1,6} (.+)$", headings, re.MULTILINE)
    }
    for link in links:
        _, _, anchor = link.partition("#")
        if anchor:
            assert anchor in anchors
    assert "blob/siteops%2Fv" not in text


def _index_rows(guide: str, release: str) -> list[tuple[list[str], str]]:
    """The message fragments and link target of each row for a release in the migration guide's message
    index: the section anchor for a section of the guide, or the file and anchor for another guide. A
    fragment after `naming`, `from` or `with` qualifies the one before it."""
    index = guide.split("\n## If you see this message\n", 1)[1]
    rows = []
    for row in index.splitlines():
        cells = row.split(" | ")
        if len(cells) == 3 and cells[1] == release:
            # Each backtick span is read whole, then skipped when it qualifies the fragment before it.
            fragments = [span[1] for span in re.finditer(r"`([^`]+)`", cells[0])
                         if not re.search(r"(?:naming|from|with) $", cells[0][:span.start()])]
            rows.append((fragments, re.search(r"\]\(([^)]+)\)", cells[2]).group(1).removeprefix("#")))
    return rows


def test_a_qualified_fragment_leaves_the_next_fragment_whole():
    """A fragment that qualifies the one before it is skipped as one span, so the text between it and the
    next fragment never becomes a fragment of its own."""
    guide = ("\n## If you see this message\n"
             "| `has unknown top-level key(s)` naming `requiredFeatures`, or `type must be string` | v1.0.0b8 "
             "| [Install the v1.0.0b8 engine](#install-the-v100b8-engine) |\n")
    assert _index_rows(guide, "v1.0.0b8") == [
        (["has unknown top-level key(s)", "type must be string"], "install-the-v100b8-engine"),
    ]


# The searchable text of each refusal that the AIO check steps and the steps that read or write through an ID raise.
CHECK_STEP_REFUSALS = (
    "Arc cluster '...' reports", "The AIO extension '...' reports", "supports AIO 1.2 and later",
    "Microsoft's supported upgrade list for AIO release", "Switching between preview and GA",
    "does not support a downgrade", "is outside the Site's subscription and resource group",
    "does not have the form", "is not a Key Vault resource ID", "names the Key Vault ... and keyVaultName names",
    "names no Key Vault", "Secret Sync needs",
    # The identity refusals that the official upgrade route can reach, which the plugin reference also explains.
    "among its cluster extensions", "which is not", "is not an extension of the cluster", "not microsoft.iotoperations",
)


def test_the_troubleshooting_guide_explains_each_check_step_refusal():
    """The plugin's error reference promises that the troubleshooting guide explains each message, so the guide
    has an entry for each refusal, and each entry links to the guide that owns it."""
    guide = (DOCS / "troubleshooting.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = guide.split("\n## Check step refusals\n", 1)[1].split("\n## ", 1)[0]
    entries = re.findall(r"^### ([^\n]+)\n(.*?)(?=^### |\Z)", section, re.MULTILINE | re.DOTALL)
    for refusal in CHECK_STEP_REFUSALS:
        (body,) = [body for heading, body in entries if refusal in heading]
        assert re.search(r"\]\((?:migrating\.md|secret-sync\.md|\.\./workspaces/)[^)]*#", body), refusal


def _check_step_entry(heading: str) -> str:
    guide = (DOCS / "troubleshooting.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = guide.split("\n## Check step refusals\n", 1)[1].split("\n## ", 1)[0]
    return " ".join(section.split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0].split())


def test_a_missing_extension_state_is_unknown_in_the_troubleshooting_guide():
    """A snapshot without a provisioning state shows only that the extension reported none, so the guide asks
    for an inspection before a retry and does not claim that no change runs."""
    entry = _check_step_entry("\"The AIO extension '...' reports\"")
    assert ("With no provisioning state, the extension's state is unknown, so inspect it in Azure before you run "
            "`aio-upgrade` again.") in entry
    assert "runs no change" not in entry


def test_each_upgrade_path_refusal_has_its_own_action():
    """The path check names an intermediate release, finds no listed path, or refuses a change that needs a
    reinstall. Each needs another action, so the guide does not send every reader to an intermediate release."""
    path = _check_step_entry("\"supports AIO 1.2 and later\" or \"Microsoft's supported upgrade list for AIO release\"")
    assert ("`Upgrade to AIO release <release> first`: run `aio-upgrade` to that AIO release first, then to the "
            "target that you chose.") in path
    assert ("`Choose a path at https://aka.ms/aio-versions`: no AIO release in this content upgrades the installed "
            "version.") in path
    assert "Otherwise upgrade to the AIO release that the message names first" not in path
    reinstall = _check_step_entry('"Switching between preview and GA" or "does not support a downgrade"')
    assert "uninstall Azure IoT Operations, then install the version with `aio-install`" in reinstall


def test_a_malformed_cluster_id_leads_to_the_custom_location_that_names_it():
    entry = _check_step_entry('"does not have the form" or "is not a Key Vault resource ID"')
    assert ("inspect the instance in Azure for a missing or malformed custom location ID, and its custom location "
            "for a missing or malformed Arc cluster ID") in entry
    assert "comes from Azure" not in entry


@pytest.mark.parametrize("code", ["provider.template-invalid", "provider.other", "provider.check-refused"])
def test_the_categories_of_a_check_refusal_lead_to_the_troubleshooting_entries(code):
    index = (DOCS / "diagnostics.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = index.split(f"\n## {code}\n", 1)[1].split("\n## ", 1)[0]
    assert "(troubleshooting.md#check-step-refusals)" in section, code


@pytest.mark.parametrize(("code", "source"), [
    ("provider.template-invalid", "read it in the Azure activity log"),
    ("provider.other", "read it in the failed deployment's error in Azure"),
    ("provider.check-refused", "read the message in the failed deployment's error in Azure"),
])
def test_a_check_refusal_note_leads_to_the_error_in_azure(code, source):
    """Both JSON projections withhold the refusal, and a retry repeats earlier writes, so each note leads to the
    error that Azure already holds rather than to another run."""
    index = (DOCS / "diagnostics.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = " ".join(index.split(f"\n## {code}\n", 1)[1].split("\n## ", 1)[0].split())
    assert source in section, code
    assert "in a local run" not in section, code


def test_the_check_step_section_reads_the_refusal_in_azure_and_retries_only_where_safe():
    guide = (DOCS / "troubleshooting.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    intro = " ".join(guide.split("\n## Check step refusals\n", 1)[1].split("\n### ", 1)[0].split())
    # The category and the operation's status are separate facts.
    assert "The category records how Azure reported the error. The operation's status records whether" in intro
    # A local run already has the refusal on stderr, JSON output included, so no Azure read comes before it.
    assert intro.index("prints the refusal on stderr, also with `--output json`") < intro.index(
        "read it in Azure: in the failed deployment's error")
    # The local-private projection names the deployment. Without it, the section lists the newest failed
    # deployments first, bounded, says how to see more, and how a name maps to its step.
    assert "The `local-private` JSON projection names each operation's deployment in `deploymentName`" in intro
    assert ("az deployment group list --resource-group <resource-group> --subscription <subscription> --query "
            "\"reverse(sort_by([?properties.provisioningState=='Failed'], &properties.timestamp))[:5]"
            ".{name: name, time: properties.timestamp}\" --output table") in intro
    assert ("az deployment group show --name <deployment> --resource-group <resource-group> --subscription "
            "<subscription> --query properties.error --output json") in intro
    assert "To see more, raise the 5 in `[:5]`." in intro
    assert ("followed by the run's UTC start time and the first eight characters of its run ID") in intro
    assert ("A prefix longer than 40 characters is cut to 29 characters and followed by a 10 character SHA-256 "
            "suffix") in intro
    assert ("A local run with `SITEOPS_REDACT_OUTPUT=0` also prints the refusal, but it repeats the steps before "
            "the check, so run it only where repeating those writes is safe.") in intro
    assert "local run of the same command" not in intro


def test_the_documented_deployment_name_is_the_one_the_engine_builds():
    """The guides give the example name and the rule for a long prefix, so a reader can map a deployment to its
    step. Both come from the engine's naming."""
    stamp = "20261204120000-0a1b2c3d"
    name = Orchestrator._prepared_deployment_name("aio-install", "munich", "aio-instance", stamp)
    assert name == "aio-install-munich-aio-instance-20261204120000-0a1b2c3d"
    for guide in ("troubleshooting.md", "run-output.md"):
        assert f"`{name}`" in (DOCS / guide).read_text(encoding="utf-8"), guide
    long = Orchestrator._prepared_deployment_name("aio-install", "munich-plant-floor-one", "check-aio-prerequisites",
                                                  stamp)
    prefix = long.removesuffix(f"-{stamp}")
    assert len(prefix) == 40 and prefix[29] == "-" and len(prefix[30:]) == 10, long


def test_an_identity_refusal_does_not_lead_to_the_layout_section():
    """The identity refusals end with the layout that aio-upgrade supports, which names the Site's subscription
    and resource group. Only an ID outside them leads to the layout section."""
    guide = (DOCS / "migrating.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    message = ("The custom location /cl does not list the AIO extension /aio among its cluster extensions. aio-upgrade "
               "supports an instance whose custom location, Arc cluster and AIO extension are in the Site's subscription "
               "and resource group, with the extension listed by the custom location.")
    sections = {section for fragments, section in _index_rows(guide, "v1.0.0b8") if any(f in message for f in fragments)}
    assert "instance-resources-in-the-sites-resource-group" not in sections


def test_every_message_the_b8_migration_quotes_leads_from_the_index_to_its_section():
    guide = (DOCS / "migrating.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    rows = _index_rows(guide, "v1.0.0b8")
    release = guide.split("\n## To v1.0.0b8", 1)[1].split("\n## To v1.0.0b7", 1)[0]
    quoted = 0
    for title, body in re.findall(r"^### ([^\n]+)\n(.*?)(?=^### |\Z)", release, re.MULTILINE | re.DOTALL):
        anchor = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        for block in re.findall(r"```text\n(.*?)\n```", body, re.DOTALL):
            for message in block.splitlines():
                quoted += 1
                sections = {section for fragments, section in rows if any(f in message for f in fragments)}
                assert sections == {anchor}, (message, sections)
    assert quoted >= 10
    other = [fragment for fragments, section in rows if section == "other-changes-in-v100b8" for fragment in fragments]
    assert "Duplicate step name 'check-aio-prerequisites'" in other


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=\.) ", " ".join(text.replace("`", "").split()), maxsplit=1)[0]


def _settled_states() -> list[str]:
    source = (ROOT / "workspaces" / "iot-operations" / "templates" / "aio" / "upgrade" / "upgrade-path.bicep")
    return re.findall(r"'(\w+)'", re.search(r"func settledProblem\(.*?contains\(\[([^\]]*)\]",
                                            source.read_text(encoding="utf-8"), re.S)[1])


SITE_SCOPE = "in the Site's subscription and resource group"


@pytest.mark.parametrize(("section", "refusal", "requirement"), [
    ("Upgrade path check", "The AIO extension '", _settled_states()),
    ("Instance resources in the Site's resource group", "is outside the Site's", [SITE_SCOPE]),
    ("Arc cluster readiness", "Arc cluster '", ["connectivity status Connected", "provisioning state Succeeded"]),
    ("AKS Edge Essentials bootstrap", "did not reach connected + provisioned status",
     ["connectivity status Connected", "provisioning state Succeeded"]),
])
def test_each_b8_check_entry_leads_with_what_the_check_requires(section, refusal, requirement):
    """After the refusal it quotes, a migration entry for a check opens with what the check requires, the scope
    or the states it accepts, so a reader learns what to prepare before the history of the change."""
    guide = (DOCS / "migrating.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    release = guide.split("\n## To v1.0.0b8", 1)[1].split("\n## To v1.0.0b7", 1)[0]
    body = release.split(f"\n### {section}\n", 1)[1].split("\n### ", 1)[0]
    block = next(block for block in re.findall(r"```text\n.*?\n```", body, re.DOTALL) if refusal in block)
    lead = _first_sentence(body.split(block, 1)[1].strip().split("\n\n", 1)[0])
    for text in requirement:
        assert text.lower() in lead.lower(), (section, lead)


@pytest.mark.parametrize(("row", "requirement"), [
    ("| Run `secretsync`, `aio-resources`, `aio-upgrade` or a sample", [SITE_SCOPE]),
    ("| Install AIO, or upgrade it with `aio-upgrade` |", ["connectivity status Connected", "provisioning state Succeeded"]),
    ("| Bootstrap an AKS Edge Essentials host", ["connectivity status Connected", "provisioning state Succeeded"]),
])
def test_each_b8_check_row_leads_with_what_the_check_requires(row, requirement):
    guide = (DOCS / "migrating.md").read_text(encoding="utf-8")
    (line,) = [line for line in guide.splitlines() if line.startswith(row)]
    lead = _first_sentence(line.split(" | ")[1])
    for text in requirement:
        assert text in lead, (row, lead)
