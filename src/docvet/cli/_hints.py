"""Next-step hints appended to check output.

After a run, an agent's next move is usually predictable: preview the
scaffolds for missing sections, widen an empty selection, or make a
gated check runnable. Spelling that move out as a complete command
saves the agent a round trip through ``--help``. Hints are derived only
from what the run just observed, and a run whose output already answers
the question produces none. A hint is only emitted when following it
would do something: the scaffold hint counts sections ``docvet fix``
would really insert, and ``fix`` itself is never told to widen to
``--all``, because that would turn a preview into a tree-wide write.

Attributes:
    MAX_HINTS: Upper bound on hints returned for one run.

Examples:
    Build the hints for a run that left one section to scaffold:

    ```python
    from docvet.cli._hints import build_next_steps, format_help
    from docvet.discovery import DiscoveryMode

    hints = build_next_steps(
        command="check",
        mode=DiscoveryMode.ALL,
        files=None,
        scaffoldable=1,
        file_count=1,
    )
    print(format_help(hints))
    ```

See Also:
    [`docvet.cli`][]: Subcommands whose output carries these hints.
    [`docvet.checks.fix`][]: Decides which sections can be scaffolded.
    [`docvet.reporting`][]: Formatters that render findings.
"""

from __future__ import annotations

import enum
import shlex
from collections.abc import Collection, Sequence
from pathlib import Path

import typer

from docvet.checks import Finding
from docvet.checks.fix import RULE_TO_SECTION, count_scaffoldable_sections
from docvet.discovery import DiscoveryMode
from docvet.reporting import UnavailableCheck
from docvet.source import SourceCache

__all__ = ["MAX_HINTS", "build_next_steps", "format_help", "next_steps_for_run"]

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
        or an empty string when the default selection applies. Explicit
        paths are shell-quoted and preceded by ``--`` when any of them
        starts with a dash.
    """
    if mode is DiscoveryMode.ALL:
        return " --all"
    if mode is DiscoveryMode.STAGED:
        return " --staged"
    if mode is DiscoveryMode.FILES and files:
        if len(files) > _MAX_INLINE_FILES:
            return " <files>"
        # A path that starts with a dash would be parsed as an option.
        separator = " --" if any(path.startswith("-") for path in files) else ""
        return f"{separator} " + " ".join(shlex.quote(path) for path in files)
    return ""


def build_next_steps(
    *,
    command: str,
    mode: DiscoveryMode | None,
    files: Sequence[str] | None,
    scaffoldable: int,
    file_count: int,
    unavailable: Sequence[UnavailableCheck] = (),
    global_args: str = "",
    command_args: str = "",
    incomplete: bool = False,
) -> list[str]:
    """Suggest the commands that follow logically from this run.

    Three situations produce a hint: an empty changed-files or staged
    selection (widen it with ``--all``), sections that ``docvet fix``
    would scaffold (preview them with ``--dry-run``), and a check the
    config gates on that could not run (its remedy). Suggested commands
    carry the run's global options and file selection forward so they
    act on the same project and produce the same output format.

    Args:
        command: The subcommand that ran, e.g. ``"check"``.
        mode: How this run selected files, or *None* when the command
            does not discover files.
        files: Explicit paths the caller passed that were readable, or
            *None*.
        scaffoldable: Number of sections ``docvet fix`` would insert
            for this run's findings.
        file_count: Number of files the run selected.
        unavailable: Checks that could not execute during this run.
            Only those the config gates on produce a hint; a check
            that was merely skipped is not a problem to solve.
        global_args: Global options to repeat before the subcommand,
            with a leading space, e.g. ``" --format json"``.
        command_args: Options of this subcommand to repeat when the
            same subcommand is suggested, with a leading space, e.g.
            ``" --mode drift"``.
        incomplete: Whether an input failed, in which case an empty
            selection is an error rather than a legitimate empty state.

    Returns:
        At most :data:`MAX_HINTS` one-line hints, most useful first.
        Empty when the output already answers the question.
    """
    base = f"docvet{global_args}"
    hints: list[str] = []

    narrow = _NARROW_MODES.get(mode) if mode is not None else None
    # Never for fix: `fix --all` rewrites the whole tree, and it would
    # drop a --dry-run the caller asked for.
    if file_count == 0 and narrow and not incomplete and command != "fix":
        hints.append(
            f"Run `{base} {command}{command_args} --all` to vet every file"
            f" instead of only {narrow}"
        )

    if scaffoldable and command != "fix":
        noun = "section" if scaffoldable == 1 else "sections"
        hints.append(
            f"Run `{base} fix --dry-run{_scope_args(mode, files)}` to preview"
            f" scaffolds for {scaffoldable} missing {noun}"
        )

    gated = [check for check in unavailable if check.blocking or check.configured_gate]
    for check in sorted(gated, key=lambda item: item.check):
        hints.append(
            f"The {check.check} check did not run ({check.reason}): {check.remedy}"
        )

    return hints[:MAX_HINTS]


def _global_args(ctx: typer.Context) -> str:
    """Render the global options a suggested command must repeat.

    Args:
        ctx: Typer context carrying global options in ``ctx.obj``.

    Returns:
        ``--config`` and ``--format`` as the caller passed them, each
        with a leading space, or an empty string when neither was
        given.
    """
    args = ""
    config_path = ctx.obj.get("config_path")
    if config_path is not None:
        args += f" --config {shlex.quote(str(config_path))}"
    fmt = ctx.obj.get("format")
    if fmt is not None:
        args += f" --format {fmt}"
    return args


def _command_args(ctx: typer.Context) -> str:
    """Render the subcommand options a suggestion of the same command repeats.

    Args:
        ctx: Typer context of the subcommand that ran.

    Returns:
        ``--mode`` when the caller chose a non-default freshness mode,
        with a leading space, or an empty string.
    """
    mode = ctx.params.get("mode")
    if isinstance(mode, enum.Enum) and mode.value != "diff":
        return f" --mode {mode.value}"
    return ""


def _count_scaffoldable(findings: Sequence[Finding], cache: SourceCache) -> int:
    """Count the sections ``docvet fix`` would insert for these findings.

    Args:
        findings: Findings left after suppressions were applied.
        cache: Source documents already parsed for this invocation.

    Returns:
        The number of sections scaffolding would add across all files;
        ``0`` when no finding maps to a scaffoldable section.
    """
    by_file: dict[str, list[Finding]] = {}
    for finding in findings:
        if finding.rule in RULE_TO_SECTION:
            by_file.setdefault(finding.file, []).append(finding)
    total = 0
    for file, group in by_file.items():
        document = cache.get(Path(file))
        if document is not None:
            total += count_scaffoldable_sections(document.tree, group)
    return total


def next_steps_for_run(
    ctx: typer.Context,
    *,
    findings: Sequence[Finding],
    cache: SourceCache,
    file_count: int,
    unavailable: Sequence[UnavailableCheck],
    failed_paths: Collection[Path],
) -> list[str]:
    """Build the hints for the run described by a subcommand's context.

    Reads the invocation back out of *ctx* (subcommand name, file
    selection, global options, freshness mode) and hands it to
    :func:`build_next_steps`.

    Args:
        ctx: Typer context of the subcommand that ran.
        findings: Findings left after suppressions were applied.
        cache: Source documents already parsed for this invocation.
        file_count: Number of files the run selected.
        unavailable: Checks that could not execute during this run.
        failed_paths: Absolute paths of inputs that could not be read;
            a path that failed here would fail again in a suggestion,
            so explicit files among them are not carried forward.

    Returns:
        At most :data:`MAX_HINTS` one-line hints, most useful first.
    """
    explicit = ctx.obj.get("explicit_files")
    files = None
    if explicit:
        files = [f for f in explicit if Path(f).absolute() not in failed_paths]
    return build_next_steps(
        command=ctx.info_name or "check",
        mode=ctx.obj.get("discovery_mode"),
        files=files,
        scaffoldable=_count_scaffoldable(findings, cache),
        file_count=file_count,
        unavailable=unavailable,
        global_args=_global_args(ctx),
        command_args=_command_args(ctx),
        incomplete=bool(failed_paths) or bool(cache.errors),
    )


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
