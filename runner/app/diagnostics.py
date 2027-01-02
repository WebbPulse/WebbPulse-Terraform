"""The error diagnostics of a failed phase, read from its transcript.

The engine runs with `-no-color`, so it prints each diagnostic in its plain form:
an `Error: <summary>` line, a blank line, optional `with <address>,` and
`on <file> line <N>:` lines followed by the source snippet they point at and the
values of the expressions in it, a blank line, then the detail prose. The
box-framed form a colour terminal gets (lines under `╷`, `│ ` and `╵`) is read the
same way. Only errors are kept, and never the snippet or the expression values,
which quote configuration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from app.models import (
    DIAGNOSTIC_DETAIL_MAX_LENGTH,
    DIAGNOSTIC_LOCATION_MAX_LENGTH,
    DIAGNOSTIC_SUMMARY_MAX_LENGTH,
    MAX_DIAGNOSTICS,
    Diagnostic,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

ELLIPSIS: Final = "…"
"""What ends a value cut to its bound."""

ENDING_BLANK_LINES: Final = 2
"""How many blank lines in a row end a diagnostic, since the engine never prints two inside one."""

_ERROR: Final = re.compile(r"^Error: *(?P<summary>\S.*)$")
_WARNING: Final = re.compile(r"^Warning:")
_WITH: Final = re.compile(r"^ {2}with (?P<address>\S.*?),\s*$")
_ON: Final = re.compile(r"^ {2}on (?P<filename>\S.*?) line (?P<line>\d+)(?:, in .*)?:\s*$")
_EXPRESSION_VALUE: Final = re.compile(r"^\s+[├│└]")
_COMMAND: Final = re.compile(r"^\$ (?:terraform|tofu) ")
_RUNNER_NOTE: Final = re.compile(
    r"^(?:skipped (?:terraform|tofu) |credentials? refresh|.*; running init again in \d)",
)
_FRAME_OPEN: Final = "╷"
_FRAME_CLOSE: Final = "╵"
_FRAME_LINE: Final = "│"


def _bounded(text: str, limit: int) -> str:
    """`text` cut to `limit` characters, ending in an ellipsis when it was cut."""
    if len(text) <= limit:
        return text
    return text[: limit - len(ELLIPSIS)] + ELLIPSIS


def _unframe(line: str) -> str | None:
    """A line with the diagnostic box's left edge removed, or None when it is the box's top or bottom.

    Args:
        line: One transcript line.

    Returns:
        The line's content, or None for a `╷` or `╵` line.
    """
    stripped = line.rstrip()
    if stripped in {_FRAME_OPEN, _FRAME_CLOSE}:
        return None
    if line.startswith(_FRAME_LINE):
        content = line[len(_FRAME_LINE) :]
        return content.removeprefix(" ")
    return line


def _is_blank(line: str) -> bool:
    """Whether a line holds nothing, as CloudWatch stores an empty one as a space."""
    return not line.strip()


def _is_runner_line(line: str) -> bool:
    """Whether a line is the runner's own, written between or after the engine's."""
    return bool(_COMMAND.match(line) or _RUNNER_NOTE.match(line))


@dataclass
class _Draft:
    """A diagnostic being read, before its detail is complete."""

    summary: str
    log_line: int
    address: str | None = None
    filename: str | None = None
    line: int | None = None
    detail: list[str] = field(default_factory=list[str])
    in_header: bool = True
    """Still before the detail: the location lines, the snippet and the blank lines around them."""
    in_snippet: bool = False
    """Between the `on` line and the blank line that closes its snippet."""
    blank_run: int = 0

    def read(self, content: str) -> bool:
        """Take one line of the diagnostic, returning False once the diagnostic has ended.

        Args:
            content: The line, unframed.

        Returns:
            Whether the line belonged to this diagnostic.
        """
        if _is_blank(content):
            self.in_snippet = False
            self.blank_run += 1
            if self.blank_run >= ENDING_BLANK_LINES:
                return False
            if not self.in_header:
                self.detail.append("")
            return True
        self.blank_run = 0
        if self.in_header and self._read_header(content):
            return True
        if _EXPRESSION_VALUE.match(content):
            return True
        self.in_header = False
        self.detail.append(content.rstrip())
        return True

    def _read_header(self, content: str) -> bool:
        """Take a location or snippet line, returning False when the line starts the detail."""
        if self.in_snippet:
            return True
        with_match = _WITH.match(content)
        if with_match and self.address is None:
            self.address = with_match.group("address")
            return True
        on_match = _ON.match(content)
        if on_match and self.filename is None:
            self.filename = on_match.group("filename")
            self.line = int(on_match.group("line"))
            self.in_snippet = True
            return True
        return False

    def build(self) -> Diagnostic:
        """The diagnostic, every field cut to its bound."""
        detail = "\n".join(self.detail).strip("\n")
        line = self.line if self.line is not None and self.line >= 1 else None
        return Diagnostic(
            summary=_bounded(" ".join(self.summary.split()), DIAGNOSTIC_SUMMARY_MAX_LENGTH),
            detail=_bounded(detail, DIAGNOSTIC_DETAIL_MAX_LENGTH),
            address=_bounded(self.address, DIAGNOSTIC_LOCATION_MAX_LENGTH) if self.address else None,
            filename=_bounded(self.filename, DIAGNOSTIC_LOCATION_MAX_LENGTH) if self.filename else None,
            line=line if self.filename else None,
            log_line=self.log_line,
        )


@dataclass
class _Parser:
    """The diagnostics read so far, and the one being read."""

    found: list[Diagnostic] = field(default_factory=list[Diagnostic])
    draft: _Draft | None = None
    skipping: bool = False

    def finish(self) -> None:
        """Keep the diagnostic being read, and stop skipping a warning."""
        if self.draft is not None:
            self.found.append(self.draft.build())
        self.draft, self.skipping = None, False

    def read(self, number: int, raw: str) -> None:
        """Read the transcript's line `number`."""
        if _is_runner_line(raw):
            self.finish()
            if _COMMAND.match(raw):
                self.found = []
            return
        content = _unframe(raw)
        if content is None:
            self.finish()
            return
        error = _ERROR.match(content)
        if error or _WARNING.match(content):
            self.finish()
            self.draft = _Draft(error.group("summary"), number) if error else None
            self.skipping = error is None
            return
        if not self.skipping and self.draft is not None and not self.draft.read(content):
            self.finish()


def parse_diagnostics(lines: Sequence[str]) -> list[Diagnostic]:
    """The error diagnostics of the last engine subcommand in a phase's transcript.

    Every `$ terraform ...` or `$ tofu ...` line the runner writes before a
    subcommand starts the list again, so an `init` that failed and was retried, or
    one that succeeded before a failed plan, contributes nothing. A diagnostic's
    detail ends at the next diagnostic, the end of its box, two blank lines in a
    row, or a line the runner wrote.

    Args:
        lines: The redacted transcript, one entry per log line.

    Returns:
        At most `MAX_DIAGNOSTICS` diagnostics, in the order they were printed.
    """
    parser = _Parser()
    for index, raw in enumerate(lines):
        parser.read(index + 1, raw)
    parser.finish()
    return parser.found[:MAX_DIAGNOSTICS]


def control_plane_diagnostic(summary: str, detail: str, lines: Sequence[str]) -> Diagnostic:
    """The diagnostic of a call the control plane refused or never answered.

    Args:
        summary: What the runner was asking for.
        detail: The API's answer, already redacted.
        lines: The phase's transcript so far, whose last line the diagnostic points at.

    Returns:
        A diagnostic within the API's bounds.
    """
    return Diagnostic(
        summary=_bounded(summary, DIAGNOSTIC_SUMMARY_MAX_LENGTH),
        detail=_bounded(detail, DIAGNOSTIC_DETAIL_MAX_LENGTH),
        log_line=max(len(lines), 1),
    )


__all__ = ["ELLIPSIS", "ENDING_BLANK_LINES", "control_plane_diagnostic", "parse_diagnostics"]
