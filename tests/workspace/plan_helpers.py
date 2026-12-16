"""Planning helpers for workspace tests. A module, not a test file, so several test modules can share it
without importing each other.
"""

import json
import re
from pathlib import Path

from siteops.compilation import TemplateCompilationSession
from tests.test_orchestrator_planning import _arm_template, _RecordingToolRunner


def _session(tmp_path: Path) -> TemplateCompilationSession:
    """A compilation session that compiles each template locally into an ARM shape with its parameters and
    outputs, so a plan builds without the Bicep CLI."""
    runner = _RecordingToolRunner()

    def compile_locally(argv, timeout):
        result = runner(argv, timeout)
        if argv[1:3] == ("bicep", "build"):
            source = Path(argv[argv.index("--file") + 1]).read_text(encoding="utf-8")
            parameters = {
                name: {
                    "type": kind if kind in {"string", "bool", "int", "object", "array"} else "object",
                    "defaultValue": None,
                }
                for name, kind in re.findall(r"^param\s+(\w+)\s+(\w+)", source, re.MULTILINE)
            }
            template = _arm_template(parameters)
            template["outputs"] = {
                name: {"type": kind, "value": None}
                for name, kind in re.findall(r"^output\s+(\w+)\s+(\w+)", source, re.MULTILINE)
            }
            Path(argv[argv.index("--outfile") + 1]).write_text(
                json.dumps(template), encoding="utf-8",
            )
        return result

    return TemplateCompilationSession(
        command_runner=compile_locally, tool_resolver=lambda name: str(tmp_path / name),
    )
