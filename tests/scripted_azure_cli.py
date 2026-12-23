"""A stand-in for Azure CLI behind the real resource reader, which answers by request."""

import json
import os
import threading
from types import SimpleNamespace

from siteops import arm_resources_azure_cli

ORIGIN = "https://management.azure.com"
CLOUD = ["cloud", "show", "--output", "json", "--only-show-errors"]


def cloud(resource_manager=ORIGIN + "/"):
    return {"name": "AzureCloud", "endpoints": {"resourceManager": resource_manager}}


class ScriptedAzureCli:
    """Answers each `az` call by its request: `cloud` for the cloud lookup, else the URL it goes to.

    As Azure CLI 2.94.1 does, a request URL on stdin that holds `://` goes as it is, and any other
    goes after `resource_manager`, the cloud's endpoint at the time of the call. Each answer is a
    JSON document, a `(returncode, stdout, stderr)` tuple, an exception to raise or a callable run at
    the call. A cloud lookup without an answer of its own gets the current endpoint. The fake clock
    moves `elapsed` seconds per call.
    """

    def __init__(self, monkeypatch, tmp_path):
        self.tool = str(tmp_path / ("az.cmd" if os.name == "nt" else "az"))
        self.routes, self.calls = {}, []
        self.now, self.elapsed = 1000.0, 0.5
        self.environment = {"PATH": "unchanged"}
        self.resource_manager = ORIGIN + "/"
        self._lock = threading.Lock()
        monkeypatch.setattr(
            arm_resources_azure_cli, "resolve_tool_from_path", lambda name: self.tool if name == "az" else None,
        )
        monkeypatch.setattr(arm_resources_azure_cli, "_run_az", self.run)
        monkeypatch.setattr(arm_resources_azure_cli, "azure_cli_environment", lambda: dict(self.environment))
        monkeypatch.setattr(arm_resources_azure_cli, "time", self)

    def monotonic(self):
        return self.now

    def answer(self, key, *answers):
        self.routes.setdefault(key, []).extend(answers)
        return self

    def run(self, argv, *, command=None, timeout=None, input=None, stdout_limit=None, environment=None):
        with self._lock:
            key = "cloud" if argv[1:] == CLOUD else self.destination(input)
            self.calls.append(SimpleNamespace(
                argv=argv, key=key, timeout=timeout, input=input, stdout_limit=stdout_limit,
                environment=environment, at=self.now,
            ))
            answers = self.routes.get(key) or ([cloud(self.resource_manager)] if key == "cloud" else self.routes[key])
            answer = answers.pop(0)
            self.now += self.elapsed
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, tuple):
            return answer
        return 0, json.dumps(answer).encode(), b""

    def keys(self):
        return [call.key for call in self.calls]

    def destination(self, payload):
        url = payload.decode("ascii")
        return (url if "://" in url else self.resource_manager.rstrip("/") + "/" + url.lstrip("/")).encode()
