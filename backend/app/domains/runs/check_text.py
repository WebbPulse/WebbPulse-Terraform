"""The Markdown a workspace check run's text lists a plan's resource changes in.

A reviewer, or an agent reading `check-runs` through the API, gates a pull request
on which resources a plan replaces or destroys, so those sections come first. Only
addresses and actions are listed, never an attribute value, so nothing the plan
marks sensitive can reach a check a public repository shows to anyone. GitHub
refuses a check whose text is longer than `GITHUB_TEXT_LIMIT`, so a long list is
cut short with a count of what it left out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

GITHUB_TEXT_LIMIT: Final = 65_535
"""The most characters GitHub accepts in a check run output's `text`."""


@dataclass(frozen=True)
class Section:
    """One action's group of changes in the check text."""

    key: str
    heading: str
    symbol: str


SECTIONS: Final = (
    Section("replace", "Replace", "-/+"),
    Section("delete", "Destroy", "-"),
    Section("forget", "Forget", "."),
    Section("update", "Update", "~"),
    Section("create", "Create", "+"),
    Section("import", "Import", ""),
    Section("move", "Move", ""),
)
"""The sections in the order they are listed, the ones a reviewer gates on first."""

_SECTION_KEYS: Final = frozenset(section.key for section in SECTIONS)


def section_of(change: Mapping[str, Any]) -> str | None:
    """The section a stored resource change is listed under, or None when it changes nothing.

    A read and an unchanged resource are left out. An import or a move arrives as
    a `no-op` action, and is listed under its own section unless it also changes
    the resource, when it is listed under that action instead.

    Args:
        change: One entry of a summarised plan's `resource_changes`.

    Returns:
        The key of the section, or None.
    """
    action = str(change.get("action") or "")
    if action in _SECTION_KEYS:
        return action
    if action != "no-op":
        return None
    if change.get("importing"):
        return "import"
    if change.get("previous_address"):
        return "move"
    return None


def code(text: str) -> str:
    """`text` as a Markdown code span, fenced so a backtick inside it cannot close it early."""
    run = longest = 0
    for character in text:
        run = run + 1 if character == "`" else 0
        longest = max(longest, run)
    fence = "`" * (longest + 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


DIAGNOSTICS_SHOWN: Final = 3
"""How many of a failed run's diagnostics its check lists before pointing at the run page."""

DIAGNOSTIC_DETAIL_SHOWN: Final = 600
"""How much of one diagnostic's detail its check shows."""

_MARKDOWN_PUNCTUATION: Final = re.compile(r"([!-/:-@\[-`{-~])")


def escape(text: str) -> str:
    """`text` as literal Markdown prose: every ASCII punctuation character is backslash escaped.

    CommonMark lets any ASCII punctuation be escaped, so nothing in `text` can open
    emphasis, a link, an HTML tag, an entity or a mention, and a newline is folded
    to a space so it cannot start a block.
    """
    return _MARKDOWN_PUNCTUATION.sub(r"\\\1", " ".join(text.split()))


def fenced(text: str) -> str:
    """`text` as a fenced code block whose fence is longer than any backtick run inside it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _diagnostic_lines(diagnostic: Mapping[str, Any]) -> str:
    """One diagnostic as Markdown: its summary in bold, where it points, and its detail."""
    lines = [f"**{escape(str(diagnostic.get('summary') or ''))}**"]
    where = [code(str(diagnostic["address"]))] if diagnostic.get("address") else []
    if diagnostic.get("filename"):
        location = str(diagnostic["filename"])
        if diagnostic.get("line") is not None:
            location = f"{location}:{int(diagnostic['line'])}"
        where.append(code(location))
    if where:
        lines.append(" in ".join(where))
    detail = str(diagnostic.get("detail") or "")
    if detail:
        if len(detail) > DIAGNOSTIC_DETAIL_SHOWN:
            detail = detail[: DIAGNOSTIC_DETAIL_SHOWN - 1] + "…"
        lines.append(fenced(detail))
    return "\n".join(lines)


def diagnostics_text(diagnostics: Sequence[Mapping[str, Any]], shown: int = DIAGNOSTICS_SHOWN) -> str:
    """A failed run's first `shown` diagnostics as Markdown, counting the rest.

    Each diagnostic's detail is the engine's redacted prose with the quoted
    configuration already left out by the runner, and it is fenced so nothing in
    it renders as Markdown on a check a public repository shows to anyone.

    Args:
        diagnostics: The run's diagnostics, in the order the engine printed them.
        shown: How many to list.

    Returns:
        The Markdown, empty when there are no diagnostics.
    """
    parts = [_diagnostic_lines(diagnostic) for diagnostic in diagnostics[:shown]]
    hidden = len(diagnostics) - shown
    if hidden > 0:
        parts.append(f"+{hidden} more on the run page.")
    return "\n\n".join(parts)


def change_line(section: Section, change: Mapping[str, Any]) -> str:
    """One change as a Markdown list item, naming where a moved resource came from.

    Args:
        section: The section the change is listed under.
        change: One entry of a summarised plan's `resource_changes`.

    Returns:
        The list item, without a trailing newline.
    """
    address = str(change.get("address") or "")
    previous = str(change.get("previous_address") or "")
    if section.key == "move":
        return f"- {code(previous)} moved to {code(address)}"
    line = f"- {code(f'{section.symbol} {address}' if section.symbol else address)}"
    if previous:
        line = f"{line}, moved from {code(previous)}"
    if change.get("importing") and section.key != "import":
        line = f"{line}, imported"
    return line


def _trailer(omitted: int) -> str:
    """The line that says how many changes a cut short list left out."""
    return f"\n\n... and {omitted} more, see the run page."


def render(message: str, changes: Iterable[Mapping[str, Any]], limit: int = GITHUB_TEXT_LIMIT) -> str | None:
    """The check text: the run's message, then each changed resource grouped by action.

    Args:
        message: The run's message, such as `Pull request #7 at abc1234`.
        changes: A summarised plan's `resource_changes`.
        limit: The longest text returned.

    Returns:
        The text, at most `limit` characters, or None when there is neither a
        message nor a change to list.
    """
    grouped: dict[str, list[Mapping[str, Any]]] = {section.key: [] for section in SECTIONS}
    for change in changes:
        key = section_of(change)
        if key is not None:
            grouped[key].append(change)
    total = sum(len(entries) for entries in grouped.values())
    reserve = len(_trailer(total))
    text = message.strip()
    shown = 0
    for section in SECTIONS:
        entries = grouped[section.key]
        if not entries:
            continue
        opening = ("\n\n" if text else "") + f"### {section.heading} ({len(entries)})\n\n"
        for index, change in enumerate(entries):
            addition = (opening if index == 0 else "\n") + change_line(section, change)
            if len(text) + len(addition) + reserve > limit:
                return text + _trailer(total - shown)
            text += addition
            shown += 1
    return text or None


__all__ = [
    "DIAGNOSTICS_SHOWN",
    "DIAGNOSTIC_DETAIL_SHOWN",
    "GITHUB_TEXT_LIMIT",
    "SECTIONS",
    "Section",
    "change_line",
    "code",
    "diagnostics_text",
    "escape",
    "fenced",
    "render",
    "section_of",
]
