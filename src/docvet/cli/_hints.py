"""Next-step hints appended to check output.

After a run, an agent's next move is usually predictable: preview the
scaffolds for missing sections, widen an empty selection, or install
what a skipped check needs. Spelling that move out as a complete
command saves the agent a round trip through ``--help``. Hints are
derived only from what the run just observed, and a run whose output
already answers the question produces none.

Attributes:
    MAX_HINTS: Upper bound on hints returned for one run.

Examples:
    Build the hints for a run that found a missing ``Raises`` section:

    ```python
    from docvet.checks import Finding
    from docvet.cli._hints import build_next_steps, format_help
    from docvet.discovery import DiscoveryMode

    finding = Finding("a.py", 1, "f", "missing-raises", "msg", "required")
    hints = build_next_steps(
        command="check",
        mode=DiscoveryMode.ALL,
        files=None,
        findings=[finding],
        file_count=1,
    )
    print(format_help(hints))
    ```

See Also:
    [`docvet.cli`][]: Subcommands whose output carries these hints.
    [`docvet.reporting`][]: Formatters that render findings.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from docvet.checks import Finding
from docvet.checks.fix import RULE_TO_SECTION
from docvet.discovery import DiscoveryMode
from docvet.reporting import UnavailableCheck

__all__ = ["MAX_HINTS", "build_next_steps", "format_help"]

MAX_HINTS = 3

# Explicit file lists longer than this are replaced by a placeholder so a
# hint stays one readable line.
_MAX_INLINE_FILES = 3

_NARROW_MODES = {
    DiscoveryMode.DIFF: "files changed since the last commit",
    DiscoveryMode.STAGED: "staged files",
}


def _scope_args(mode: DiscoveryMode | None, files: Sequence[str] | None) -> str:
    """Render the discovery flags that reproduce this run's file selection.

    Args:
        mode: How this run selected files, or *None* when unknown.
        files: Explicit paths the caller passed, or *None*.

    Returns:
        A string to append to a suggested command, with a leading space,
        or an empty string when the default selection applies.
    """
    if mode is DiscoveryMode.ALL:
        return " --all"
    if mode is DiscoveryMode.STAGED:
        return " --staged"
    if mode is DiscoveryMode.FILES and files:
        if len(files) > _MAX_INLINE_FILES:
            return " <files>"
        return " " + " ".join(shlex.quote(path) for path in files)
    return ""


def build_next_steps(
    *,
    command: str,
    mode: DiscoveryMode | None,
    files: Sequence[str] | None,
    findings: Sequence[Finding],
    file_count: int,
    unavailable: Sequence[UnavailableCheck] = (),
    config_path: str | None = None,
    incomplete: bool = False,
) -> list[str]:
    """Suggest the commands that follow logically from this run.

    Three situations produce a hint: an empty changed-files or staged
    selection (widen it with ``--all``), findings that ``docvet fix``
    can scaffold (preview them with ``--dry-run``), and a check that
    could not run (its remedy). Every suggested command carries the
    run's file selection and ``--config`` path forward so it acts on
    the same project.

    Args:
        command: The subcommand that ran, e.g. ``"check"``.
        mode: How this run selected files, or *None* when the command
            does not discover files.
        files: Explicit paths the caller passed, or *None*.
        findings: Findings left after suppressions were applied.
        file_count: Number of files the run selected.
        unavailable: Checks that could not execute during this run.
        config_path: The ``--config`` path the caller passed, or *None*.
        incomplete: Whether an input failed, in which case an empty
            selection is an error rather than a legitimate empty state.

    Returns:
        At most :data:`MAX_HINTS` one-line hints, most useful first.
        Empty when the output already answers the question.
    """
    base = "docvet"
    if config_path:
        base += f" --config {shlex.quote(config_path)}"
    hints: list[str] = []

    narrow = _NARROW_MODES.get(mode) if mode is not None else None
    if file_count == 0 and narrow and not incomplete:
        hints.append(
            f"Run `{base} {command} --all` to vet every file instead of only {narrow}"
        )

    scaffoldable = sum(1 for finding in findings if finding.rule in RULE_TO_SECTION)
    if scaffoldable and command != "fix":
        noun = "section" if scaffoldable == 1 else "sections"
        hints.append(
            f"Run `{base} fix --dry-run{_scope_args(mode, files)}` to preview"
            f" scaffolds for {scaffoldable} missing {noun}"
        )

    for check in sorted(unavailable, key=lambda item: item.check):
        hints.append(
            f"The {check.check} check did not run ({check.reason}): {check.remedy}"
        )

    return hints[:MAX_HINTS]


def format_help(hints: Sequence[str]) -> str:
    """Render hints as a ``help[n]:`` block for terminal output.

    Args:
        hints: One-line hints from :func:`build_next_steps`.

    Returns:
        The block with a trailing newline, or an empty string when
        there are no hints.
    """
    if not hints:
        return ""
    lines = [f"help[{len(hints)}]:", *(f"  {hint}" for hint in hints)]
    return "\n".join(lines) + "\n"
