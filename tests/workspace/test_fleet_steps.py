"""The release fleet scripts expect exactly the steps that aio-install runs for a fleet Site.

Fleet acceptance plans and deploys aio-install for two Sites that leave the global Site, the Edge Site
and Secret Sync disabled. Its expected step maps must follow every change to the installation, or a
release candidate fails acceptance late.
"""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONDITION = re.compile(r"\{\{ site\.properties\.deployOptions\.enable\w+ \}\}")


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def installation(workspace):
    from siteops.models import Manifest

    return Manifest.from_file(workspace / "manifests" / "aio-install" / "manifest.yaml", workspace_root=workspace).steps


@pytest.mark.parametrize(("script", "expected", "runs", "skips"), [
    ("probe-fleet-plan", "EXPECTED_STEPS", "execute", "skip"),
    ("deploy-release-fleet", "EXPECTED_OPERATIONS", "succeeded", "skipped"),
])
def test_the_fleet_expects_each_installation_step_in_order(installation, script, expected, runs, skips):
    steps = getattr(_script(script), expected)
    assert list(steps) == [step.name for step in installation]
    for step in installation:
        # Each condition is a deploy option that a fleet Site leaves disabled.
        assert step.when is None or CONDITION.fullmatch(step.when), (step.name, step.when)
        assert steps[step.name] == (runs if step.when is None else skips), step.name
