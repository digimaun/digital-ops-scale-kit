"""Planning test doubles shared by the engine planning tests and the workspace plan tests. A module, not a test
file, so the tests that build plans can share it without importing a test module.
"""

import json
import subprocess
from pathlib import Path


def _arm_template(parameters=None):
    return {
        "$schema": (
            "https://schema.management.azure.com/schemas/2019-04-01/"
            "deploymentTemplate.json#"
        ),
        "contentVersion": "1.0.0.0",
        "parameters": parameters or {},
        "resources": [],
    }


class _RecordingToolRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.compile_count = 0
        self.compile_returncode = 0
        self.compile_stderr = ""
        self.bicep_version_returncode = 0

    def __call__(
        self,
        argv: tuple[str, ...],
        timeout: int,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[1:] == ("version", "--output", "json"):
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"azure-cli": "2.87.0"}),
                stderr="",
            )
        if argv[1:] == ("bicep", "version"):
            return subprocess.CompletedProcess(
                argv,
                self.bicep_version_returncode,
                stdout="Bicep CLI version 0.45.15 (commit)",
                stderr="",
            )
        if argv[1:3] != ("bicep", "build"):
            raise AssertionError(f"Unexpected local tool invocation: {argv}")
        self.compile_count += 1
        output_path = Path(argv[argv.index("--outfile") + 1])
        if self.compile_returncode == 0:
            output_path.write_text(
                json.dumps(_arm_template()),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(
            argv,
            self.compile_returncode,
            stdout="",
            stderr=self.compile_stderr,
        )
