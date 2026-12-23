"""Expected public diagnostic text comes from its registered definition."""

import re
from pathlib import Path

from siteops.diagnostics import REGISTRY, public_entry, resolve_member


def published(code, severity="error", *, source_code=None):
    kind = "DeploymentRun" if code.startswith("run.") else "DeploymentPlan"
    member = resolve_member(source_code, kind) if source_code else REGISTRY[code].member
    entry = public_entry(member, None)
    return {
        "code": code, "severity": severity, "summary": entry.summary,
        "guidance": entry.guidance, "documentation": entry.documentation,
    }


_COMMANDS = {"validate", "plan", "deploy", "inputs"}
_SWITCHES = {"--yes", "--offline-content", "--describe", "--read-resources", "-v", "--verbose"}


def _flags(text):
    return set(re.findall(r"`(-[-\w]+)`", text))


def _guide_flags(pattern):
    """The options that one sentence of the diagnostics guide names."""
    text = " ".join((Path(__file__).parents[1] / "docs" / "diagnostics.md").read_text(encoding="utf-8").split())
    return _flags(re.search(pattern, text).group(1))


def reproduction_rules(guidance):
    """Read the command a guidance names, and the options to keep and to leave out.

    The guidance says which options to keep in words. The diagnostics guide
    lists them, and what each command does not accept.
    """
    named = re.search(r"Run `siteops (\w+) <manifest>([^`]*)` locally", guidance)
    chosen = re.search(r"the options that chose the content( and Sites| and the same answers|)[ ,.]", guidance)
    assert named and chosen and "without `--yes`" in guidance, guidance
    before = _guide_flags(r"Keep (.*?) before the command")
    after = _guide_flags(r"before the command, and (.*?) after it\.")
    leave = _guide_flags(r"Only `deploy` accepts (.*?)\.")
    if named.group(1) != "plan":
        leave |= _guide_flags(r"`validate` also takes no (.*?), and `inputs`")
    if named.group(1) == "inputs":
        leave |= _guide_flags(r"`inputs` takes neither those nor (.*?)\.")
    if chosen.group(1) != " and Sites":
        after -= {"-l", "--selector", "--site-file"}
        if not chosen.group(1):
            after -= {"--input", "--input-file"}
    return named.group(1), named.group(2).split(), before, after, leave


def reproduction(argv, guidance):
    """Rewrite a failing command line into the one its guidance names, by the guidance's own rules.

    Keeps only the options the guidance lists, plus `--output` and `--projection`
    so the result stays readable, and fills a `<file>` placeholder from the
    failing command's own option.
    """
    command, suffix, before, after, _ = reproduction_rules(guidance)
    at = next(index for index, token in enumerate(argv) if token in _COMMANDS)

    def options(tokens):
        index = 0
        while index < len(tokens):
            width = 1 if tokens[index] in _SWITCHES else 2
            yield tokens[index:index + width]
            index += width

    given = dict((option[0], option[1:]) for option in options(argv[at + 2:]))
    suffix = [
        given[suffix[index - 1]][0] if token.startswith("<") else token for index, token in enumerate(suffix)
    ]
    kept_before = [token for option in options(argv[:at]) if option[0] in before for token in option]
    kept_after = [
        token for option in options(argv[at + 2:])
        if option[0] in after | {"--output", "--projection"} and option[0] not in suffix
        for token in option
    ]
    return [*kept_before, command, argv[at + 1], *suffix, *kept_after]
