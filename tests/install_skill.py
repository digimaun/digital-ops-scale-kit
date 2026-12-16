"""Step 5 of the install skill, read as its PATH rule says: each installer line by the words that open it."""

import re
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "plugins" / "siteops" / "skills" / "install-siteops" / "SKILL.md"
REFUSAL = "To run siteops, use its full path"
FALLBACK = "none"
PROGRESS = "Site Ops installation: "
FAILURE = "Site Ops installation failed: "


def path_bullets() -> list[tuple[str, ...]]:
    """Return the words that open the lines of each PATH bullet, in order. The last bullet, for no such line, has none."""
    section = SKILL.read_text(encoding="utf-8").split("Then follow the installer's PATH lines", 1)[1]
    section = section.split("## 6.", 1)[0]
    bullets = [" ".join(item.split()) for item in re.split(r"(?m)^- ", section)[1:]]
    return [tuple(re.findall(r"`([^`]+)`", re.match(r"(?:`[^`]+`(?: or )?)*", item).group())) for item in bullets]


def path_advice(messages: list[str]) -> list[str]:
    """Return the opening words of each bullet that applies to these messages, given without the line prefix."""
    bullets = path_bullets()
    matched = []
    for message in messages:
        # A line belongs to the first bullet whose words it begins with.
        keys = next((keys for keys in bullets if keys and message.startswith(keys)), None)
        if keys and keys[0] not in matched:
            matched.append(keys[0])
    # The first bullet takes priority over the rest.
    if bullets[0][0] in matched:
        return [bullets[0][0]]
    return matched or [FALLBACK]


def skill_openings() -> list[str]:
    """Return the opening text of each installer line that the skill reads outside its PATH bullets, in order."""
    return re.findall(r"\ba line that begins `([^`]+)`", " ".join(SKILL.read_text(encoding="utf-8").split()))


def begins(line: str, opening: str) -> bool:
    """Whether the skill reads this installer line as one that begins with that opening text."""
    return re.match(re.escape(opening).replace(re.escape("<version>"), r"\S+"), line) is not None
