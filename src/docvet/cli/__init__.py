"""Typer CLI application for docvet.

Source loading and structured failures are shared across each invocation.

Defines the ``typer.Typer`` app with subcommands for each check layer
(``presence``, ``enrichment``, ``freshness``, ``coverage``, ``griffe``,
``lsp``, ``mcp``), the ``fix`` scaffolding command, the combined
``check`` entry point, and the ``config`` introspection command.  Check runners are in ``_runners``
and the output pipeline is in ``_output``.  This module retains enums,
discovery helpers, the app callback, and all typer subcommands.  A check
that cannot execute — griffe unusable, freshness without git, or a presence gate switched off
— is reported to ``_output_and_exit`` as unavailable rather than as a
check that ran and found nothing.  The ``Vetted ...`` summary line is
written by ``_output_and_exit`` from the post-suppression findings so it
agrees with the JSON summary and the exit code.  Whether that fails the run is
governed by ``fail-on-unavailable``, which defaults to ``True`` so a
configured gate that never executed cannot report success; the
tri-state ``--fail-on-unavailable/--no-fail-on-unavailable`` flag pair
overrides it for a single run, and ``--no-fail-on-unavailable`` opts
back out to a warning and exit 0.  ``--version`` and ``-V`` print the
bare version from ``docvet._version``; a lone version flag, ``-v``
included, never reaches this module, because the console entry point in
``docvet._entry`` answers it before the command graph loads.  ``-v``
next to a command is rejected as an unknown option rather than read as
a version request.

Examples:
    Run all checks on changed files:

    ```bash
    $ docvet check
    ```

    Check specific files:

    ```bash
    $ docvet check src/foo.py src/bar.py
    ```

    Run the enrichment check on the entire codebase:

    ```bash
    $ docvet enrichment --all
    ```

Attributes:
    app: The ``typer.Typer`` application instance.

See Also:
    [`docvet.checks`][]: Public API re-exports for check functions.
    [`docvet.config`][]: Configuration dataclasses loaded by the CLI.
    [`docvet.discovery`][]: File discovery invoked by each subcommand.
"""

from __future__ import annotations

import ast  # noqa: F401 – re-exported for test mocks
import dataclasses
import enum
import importlib.util  # noqa: F401 – re-exported for test mocks
import os  # noqa: F401 – re-exported for test mocks
import subprocess  # noqa: F401 – re-exported for test mocks
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

from docvet._version import __version__
from docvet.ast_utils import (
    get_documented_symbols,  # noqa: F401 – re-exported for test mocks
)
from docvet.checks import Finding
from docvet.checks.coverage import (
    check_coverage,  # noqa: F401 – re-exported for test mocks
)
from docvet.checks.enrichment import (
    check_enrichment,  # noqa: F401 – re-exported for test mocks
)
from docvet.checks.freshness import (  # noqa: F401
    check_freshness_diff,
    check_freshness_drift,
)
from docvet.checks.griffe_compat import (
    check_griffe_compat,  # noqa: F401 – re-exported for test mocks
)
from docvet.checks.presence import PresenceStats, check_presence  # noqa: F401
from docvet.config import (
    DocvetConfig,
    format_config_json,
    format_config_toml,
    get_user_keys,
    load_config,
)
from docvet.discovery import DiscoveryMode, discover_files
from docvet.reporting import (
    CheckQuality,  # noqa: F401 – re-exported for test mocks
    UnavailableCheck,  # noqa: F401 – re-exported for test mocks
    compute_quality,  # noqa: F401 – re-exported for test mocks
    determine_run_outcome,  # noqa: F401 – re-exported for test mocks
    format_json,  # noqa: F401 – re-exported for test mocks
    format_markdown,  # noqa: F401 – re-exported for test mocks
    format_quality_summary,  # noqa: F401 – re-exported for test mocks
    format_summary,  # noqa: F401 – looked up late by ``_output``
    format_terminal,  # noqa: F401 – re-exported for test mocks
    format_verbose_header,  # noqa: F401 – re-exported for test mocks
    write_report,  # noqa: F401 – re-exported for test mocks
)
from docvet.source import InputError, SourceCache

__all__: list[str] = []

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class OutputFormat(enum.StrEnum):
    """Output format for reports.

    Examples:
        Select terminal output for CI pipelines:

        ```python
        fmt = OutputFormat.TERMINAL  # "terminal"
        ```

        Select markdown output for saved reports:

        ```python
        fmt = OutputFormat.MARKDOWN  # "markdown"
        ```

        Select JSON output for programmatic consumption:

        ```python
        fmt = OutputFormat.JSON  # "json"
        ```
    """

    TERMINAL = "terminal"
    MARKDOWN = "markdown"
    JSON = "json"


class FreshnessMode(enum.StrEnum):
    """Freshness check strategy for the ``--mode`` option.

    Examples:
        Use diff mode for fast CI checks against recent changes:

        ```python
        mode = FreshnessMode.DIFF  # "diff"
        ```

        Use drift mode for periodic sweeps via git blame timestamps:

        ```python
        mode = FreshnessMode.DRIFT  # "drift"
        ```
    """

    DIFF = "diff"
    DRIFT = "drift"


# ---------------------------------------------------------------------------
# Shared option type aliases
# ---------------------------------------------------------------------------

StagedOption = Annotated[bool, typer.Option("--staged", help="Run on staged files.")]
AllOption = Annotated[bool, typer.Option("--all", help="Run on entire codebase.")]
FilesOption = Annotated[
    list[str] | None,
    typer.Option(
        "--files", help="Run on specific files (alternative to positional args)."
    ),
]
FilesArgument = Annotated[
    list[str] | None,
    typer.Argument(help="Files to check (positional)."),
]
ConfigOption = Annotated[
    Path | None, typer.Option("--config", help="Path to pyproject.toml.")
]

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = typer.Typer(help="Comprehensive docstring quality vetting.")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _merge_file_args(
    positional: list[str] | None,
    option: list[str] | None,
) -> list[str] | None:
    """Merge positional file arguments with the ``--files`` option.

    Returns the resolved file list: positional args, ``--files`` option,
    or *None* if neither was provided.

    Args:
        positional: File paths from positional arguments.
        option: File paths from the ``--files`` option.

    Returns:
        The merged file list, or *None* if no files were specified.

    Raises:
        typer.BadParameter: If both positional args and ``--files`` are
            provided.
    """
    if positional and option:
        raise typer.BadParameter("Cannot use both positional files and --files.")
    if positional:
        return positional
    return option


def _resolve_discovery_mode(
    staged: bool,
    all_files: bool,
    files: list[str] | None,
) -> DiscoveryMode:
    """Validate mutual exclusivity and return the selected discovery mode.

    Args:
        staged: Whether ``--staged`` was passed.
        all_files: Whether ``--all`` was passed.
        files: Explicit file list from ``--files`` or positional args,
            or *None*.

    Returns:
        The resolved :class:`DiscoveryMode`.

    Raises:
        typer.BadParameter: If more than one discovery flag is set.
    """
    flags_set = sum((staged, all_files, files is not None))
    if flags_set > 1:
        raise typer.BadParameter("Use only one of: --staged, --all, or file arguments.")
    if staged:
        return DiscoveryMode.STAGED
    if all_files:
        return DiscoveryMode.ALL
    if files is not None:
        return DiscoveryMode.FILES
    return DiscoveryMode.DIFF


def _discover_and_handle(
    ctx: typer.Context,
    mode: DiscoveryMode,
    files: list[str] | None,
) -> list[Path]:
    """Discover files and handle empty results.

    Pulls config from ``ctx.obj["docvet_config"]``, converts the raw
    ``--files`` strings to :class:`~pathlib.Path` objects, calls
    :func:`discover_files`, and handles the empty-list case with a
    user-friendly message and a complete empty JSON result. Invalid explicit
    targets are retained as structured errors for the output pipeline.
    The mode and the explicit paths are stored on ``ctx.obj`` so the
    output pipeline can suggest follow-up commands with the same scope.
    Prints file count to stderr when verbose
    is enabled and quiet is not.

    Args:
        ctx: Typer context carrying ``docvet_config``, ``verbose``,
            and ``quiet``.
        mode: The resolved discovery mode.
        files: Raw file paths from positional args or ``--files``,
            or *None*.

    Returns:
        Discovered Python file paths.

    Raises:
        typer.Exit: After reporting a legitimate empty selection (exit code 0).
    """
    config: DocvetConfig = ctx.obj["docvet_config"]
    explicit = [Path(f) for f in files] if files else ()
    errors: list[InputError] = []
    cache = SourceCache()
    ctx.obj["source_cache"] = cache
    discovered = discover_files(config, mode, files=explicit, errors=errors)
    ctx.obj["selected_paths"] = set(discovered)
    # Kept so next-step hints can suggest commands with the same selection.
    ctx.obj["discovery_mode"] = mode
    ctx.obj["explicit_files"] = files
    for error in errors:
        cache.record_error(error)

    if not discovered and not errors:
        if not ctx.obj.get("quiet"):
            typer.echo("No Python files to check.", err=True)
        _output_and_exit(ctx, {}, config, 0, [])

    if ctx.obj.get("verbose") and not ctx.obj.get("quiet"):
        typer.echo(f"Found {len(discovered)} file(s) to check", err=True)

    return discovered


from ._output import (  # noqa: E402
    _format_coverage_line,  # noqa: F401 – re-exported for tests
    _output_and_exit,
    _resolve_format,  # noqa: F401 – re-exported for tests
)
from ._runners import (  # noqa: E402
    _freshness_unavailability,
    _get_git_blame,  # noqa: F401 – re-exported for tests
    _get_git_diff,  # noqa: F401 – re-exported for tests
    _griffe_unavailability,
    _presence_unavailability,
    _run_coverage,
    _run_enrichment,
    _run_fix,
    _run_freshness,
    _run_griffe,
    _run_presence,
    _write_timing,
    _write_unavailable_notice,
)

# ---------------------------------------------------------------------------
# App callback (global options)
# ---------------------------------------------------------------------------


def _version_callback(value: bool | None) -> None:
    """Print the bare version and exit.

    The console entry point answers a lone version flag before this
    module loads; this callback covers every other route, such as a
    version flag combined with other arguments. ``-v`` is deliberately
    not an alias here: on its own the entry point answers it, but next
    to a command it reads as "verbose", and printing the version there
    would skip the command and exit 0.

    Args:
        value: Whether ``--version`` or ``-V`` was passed.

    Raises:
        typer.Exit: After printing the version string.
    """
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    summary: Annotated[
        bool,
        typer.Option("--summary", help="Print quality percentages after findings."),
    ] = False,
    fmt: Annotated[
        OutputFormat | None,
        typer.Option("--format", help="Output format."),
    ] = None,
    output: Annotated[
        Path | None, typer.Option("--output", help="Write report to file.")
    ] = None,
    fail_on_unavailable: Annotated[
        bool | None,
        typer.Option(
            "--fail-on-unavailable/--no-fail-on-unavailable",
            help="Exit 1 when a check listed in fail-on could not run"
            " (e.g. griffe is not installed). Default: on — pass"
            " --no-fail-on-unavailable to warn and exit 0 instead.",
        ),
    ] = None,
    config: ConfigOption = None,
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show version.",
        ),
    ] = None,
) -> None:
    """Global options for docvet.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status.

    Stores all global options in ``ctx.obj`` so subcommands can access
    them. The ``config`` path is stored as ``config_path`` for use by
    subcommands that need the raw pyproject.toml location.
    ``--fail-on-unavailable/--no-fail-on-unavailable`` is folded into
    the loaded :class:`~docvet.config.DocvetConfig` so every check path
    sees one resolved setting; it is tri-state, so config stays
    authoritative when neither form is passed. The keys it supplied are
    recorded in ``ctx.obj["cli_overrides"]`` so ``docvet config`` can
    name the flag as the value's source instead of mislabelling it as
    the built-in default. ``--version`` also answers to ``-V`` and
    prints the bare version string.

    Args:
        ctx: Typer invocation context.
        verbose: Enable verbose output.
        quiet: Suppress non-finding output on stderr.
        summary: Print quality percentages after findings.
        fmt: Output format (terminal, markdown, or json).
        output: Optional file path for report output.
        fail_on_unavailable: Fail the run when a check listed in
            ``fail-on`` could not execute. Overrides
            ``fail-on-unavailable`` in ``[tool.docvet]`` when either
            form is passed; *None* when neither was, leaving config
            (which itself defaults to on) authoritative.
        config: Explicit path to a ``pyproject.toml``.
        version: Show version and exit.

    Raises:
        typer.BadParameter: If the specified config file does not exist.
    """
    ctx.ensure_object(dict)
    if ctx.resilient_parsing:
        return

    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    ctx.obj["source_cache"] = SourceCache()
    ctx.obj["summary"] = summary
    ctx.obj["format"] = fmt.value if fmt is not None else None
    ctx.obj["output"] = str(output) if output is not None else None
    ctx.obj["config_path"] = config

    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        return

    try:
        loaded = load_config(config)
    except FileNotFoundError:
        raise typer.BadParameter(f"Config file not found: {config}") from None
    cli_overrides: list[str] = []
    if fail_on_unavailable is not None:
        loaded = dataclasses.replace(loaded, fail_on_unavailable=fail_on_unavailable)
        cli_overrides.append("fail-on-unavailable")
    ctx.obj["cli_overrides"] = cli_overrides
    ctx.obj["docvet_config"] = loaded


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


@app.command(help="Run all enabled checks.\n\nExample: docvet check --all")
def check(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
) -> None:
    """Run all enabled checks on the selected Python files.

    A missing git executable or a working tree outside any repository marks
    freshness unavailable under the same availability gate policy as other
    optional checks.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status.

    Runs presence (if enabled), enrichment, freshness, coverage, and
    griffe (if installed and compatible) checks in sequence. Each check
    runner returns a ``(findings, item_count)`` tuple; item counts are
    collected into ``check_counts`` for per-check quality percentage
    computation. Griffe is skipped when it is not installed or
    ``docstring-style`` is ``"sphinx"`` (incompatible parser), and a
    presence gate is skipped when ``enabled`` is ``false``; either is
    then reported as unavailable rather than
    counted as a check that ran. When the config gated on the skipped
    check -- listed in ``fail-on``, or a ``min-coverage`` floor gating
    presence -- that gate certified nothing, so the run reports an
    error and exits 1; ``fail-on-unavailable = false`` (or
    ``--no-fail-on-unavailable``) opts back out to a warning and exit
    0. A check nothing gates on is an ordinary opt-out and is not
    reported. Coverage percentage is derived
    from :attr:`PresenceStats.percentage`. Displays a progress bar on
    stderr when connected to a TTY. Uses three-tier verbosity:
    ``--quiet`` suppresses all non-finding stderr output, default shows
    the summary line with coverage percentage, ``--verbose`` adds
    per-check timing, file discovery count, and detailed coverage status.

    The summary line is written by ``_output_and_exit`` from the findings
    left after inline suppression, so it matches JSON ``summary.total``.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to check.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.
    """
    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    config = ctx.obj["docvet_config"]
    show_progress = sys.stderr.isatty()
    file_count = len(discovered)

    total_start = time.perf_counter()

    # Presence (runs first — skip if disabled)
    presence_findings: list[Finding] = []
    agg_stats: PresenceStats | None = None
    presence_unavailable = _presence_unavailability(config)
    if presence_unavailable is not None:
        _write_unavailable_notice(presence_unavailable, note=verbose and not quiet)
    if config.presence.enabled:
        start = time.perf_counter()
        presence_findings, agg_stats = _run_presence(
            discovered,
            config,
            show_progress=show_progress,
            cache=ctx.obj["source_cache"],
        )
        elapsed = time.perf_counter() - start
        _write_timing("presence", file_count, elapsed, verbose=verbose, quiet=quiet)

    start = time.perf_counter()
    enrichment_findings, enrichment_count = _run_enrichment(
        discovered, config, show_progress=show_progress, cache=ctx.obj["source_cache"]
    )
    elapsed = time.perf_counter() - start
    _write_timing("enrichment", file_count, elapsed, verbose=verbose, quiet=quiet)

    freshness_unavailable = _freshness_unavailability(config)
    freshness_findings: list[Finding] = []
    freshness_count = 0
    if freshness_unavailable is not None:
        _write_unavailable_notice(freshness_unavailable, note=verbose and not quiet)
    else:
        start = time.perf_counter()
        freshness_findings, freshness_count = _run_freshness(
            discovered,
            config,
            discovery_mode=discovery_mode,
            show_progress=show_progress,
            cache=ctx.obj["source_cache"],
        )
        elapsed = time.perf_counter() - start
        _write_timing("freshness", file_count, elapsed, verbose=verbose, quiet=quiet)

    start = time.perf_counter()
    coverage_findings, coverage_count = _run_coverage(discovered, config)
    elapsed = time.perf_counter() - start
    _write_timing("coverage", file_count, elapsed, verbose=verbose, quiet=quiet)

    griffe_unavailable = _griffe_unavailability(config)
    griffe_findings: list[Finding] = []
    griffe_count = 0
    if griffe_unavailable is not None:
        _write_unavailable_notice(griffe_unavailable, note=verbose and not quiet)
    else:
        start = time.perf_counter()
        griffe_findings, griffe_count = _run_griffe(
            discovered, config, cache=ctx.obj["source_cache"]
        )
        elapsed = time.perf_counter() - start
        _write_timing("griffe", file_count, elapsed, verbose=verbose, quiet=quiet)

    total_elapsed = time.perf_counter() - total_start

    checks: list[str] = []
    if config.presence.enabled:
        checks.append("presence")
    checks.append("enrichment")
    if freshness_unavailable is None:
        checks.append("freshness")
    checks.append("coverage")
    if griffe_unavailable is None:
        checks.append("griffe")

    coverage_pct: float | None = None
    if agg_stats is not None:
        coverage_pct = agg_stats.percentage

    findings_by_check = {
        "presence": presence_findings,
        "enrichment": enrichment_findings,
        "freshness": freshness_findings,
        "coverage": coverage_findings,
        "griffe": griffe_findings,
    }
    check_counts: dict[str, int] = {
        "enrichment": enrichment_count,
        "coverage": coverage_count,
    }
    if freshness_unavailable is None:
        check_counts["freshness"] = freshness_count
    if griffe_unavailable is None:
        check_counts["griffe"] = griffe_count
    _output_and_exit(
        ctx,
        findings_by_check,
        config,
        file_count,
        checks,
        presence_stats=agg_stats,
        check_counts=check_counts,
        elapsed=total_elapsed,
        coverage_pct=coverage_pct,
        unavailable=[
            u
            for u in (presence_unavailable, freshness_unavailable, griffe_unavailable)
            if u is not None
        ],
    )


@app.command(help="Check for missing docstrings.\n\nExample: docvet presence --all")
def presence(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
) -> None:
    """Report undocumented symbols and calculate docstring coverage.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status.

    Coverage percentage is derived from :attr:`PresenceStats.percentage`.
    Displays a progress bar on stderr when connected to a TTY.
    Uses three-tier verbosity: ``--quiet`` suppresses all non-finding
    stderr output, default shows the summary line, ``--verbose`` adds
    file discovery count.

    The summary line is written by ``_output_and_exit`` from the findings
    left after inline suppression, so it matches JSON ``summary.total``.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to check.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.
    """
    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    config = ctx.obj["docvet_config"]

    start = time.perf_counter()
    findings, agg_stats = _run_presence(
        discovered,
        config,
        show_progress=sys.stderr.isatty(),
        cache=ctx.obj["source_cache"],
    )
    elapsed = time.perf_counter() - start
    _output_and_exit(
        ctx,
        {"presence": findings},
        config,
        len(discovered),
        ["presence"],
        presence_stats=agg_stats,
        elapsed=elapsed,
        coverage_pct=agg_stats.percentage,
    )


@app.command(
    help="Check for missing docstring sections.\n\n"
    "Example: docvet enrichment src/example.py"
)
def enrichment(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
) -> None:
    """Apply enrichment rules to find missing docstring sections.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status.

    Displays a progress bar on stderr when connected to a TTY.
    Uses three-tier verbosity: ``--quiet`` suppresses all non-finding
    stderr output, default shows the summary line, ``--verbose`` adds
    file discovery count. Passes symbol count to ``_output_and_exit``
    for quality percentage computation.

    The summary line is written by ``_output_and_exit`` from the findings
    left after inline suppression, so it matches JSON ``summary.total``.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to check.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.
    """
    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    config = ctx.obj["docvet_config"]

    start = time.perf_counter()
    findings, symbol_count = _run_enrichment(
        discovered,
        config,
        show_progress=sys.stderr.isatty(),
        cache=ctx.obj["source_cache"],
    )
    elapsed = time.perf_counter() - start
    _output_and_exit(
        ctx,
        {"enrichment": findings},
        config,
        len(discovered),
        ["enrichment"],
        check_counts={"enrichment": symbol_count},
        elapsed=elapsed,
    )


@app.command(
    help="Detect stale docstrings in a Git repository.\n\n"
    "Example: docvet freshness --mode drift"
)
def freshness(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
    mode: Annotated[
        FreshnessMode, typer.Option("--mode", help="Freshness check strategy.")
    ] = FreshnessMode.DIFF,
) -> None:
    """Report stale docstrings using Git diff or blame data.

    Both diff and drift require a git executable on PATH and a repository
    containing the project root; a missing prerequisite is reported as
    unavailable before source analysis.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status.

    Displays a progress bar on stderr when connected to a TTY.
    Uses three-tier verbosity: ``--quiet`` suppresses all non-finding
    stderr output, default shows the summary line, ``--verbose`` adds
    file discovery count. Passes symbol count to ``_output_and_exit``
    for quality percentage computation.

    The summary line is written by ``_output_and_exit`` from the findings
    left after inline suppression, so it matches JSON ``summary.total``.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to check.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.
        mode: Freshness strategy (diff or drift).
    """
    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    config = ctx.obj["docvet_config"]

    unavailable = _freshness_unavailability(config)
    if unavailable is not None:
        _write_unavailable_notice(unavailable, note=not quiet)
        _output_and_exit(
            ctx, {}, config, len(discovered), [], unavailable=[unavailable]
        )

    start = time.perf_counter()
    findings, symbol_count = _run_freshness(
        discovered,
        config,
        freshness_mode=mode,
        discovery_mode=discovery_mode,
        show_progress=sys.stderr.isatty(),
        cache=ctx.obj["source_cache"],
    )
    elapsed = time.perf_counter() - start
    _output_and_exit(
        ctx,
        {"freshness": findings},
        config,
        len(discovered),
        ["freshness"],
        check_counts={"freshness": symbol_count},
        elapsed=elapsed,
    )


@app.command(help="Find files invisible to mkdocs.\n\nExample: docvet coverage --all")
def coverage(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
) -> None:
    """Report packages whose missing initializers hide files from mkdocs.

    Uses three-tier verbosity: ``--quiet`` suppresses all non-finding
    stderr output, default shows the summary line, ``--verbose`` adds
    file discovery count. Passes package directory count to
    ``_output_and_exit`` for quality percentage computation.

    The summary line is written by ``_output_and_exit`` from the findings
    left after inline suppression, so it matches JSON ``summary.total``.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to check.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.
    """
    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    config = ctx.obj["docvet_config"]

    start = time.perf_counter()
    findings, package_count = _run_coverage(discovered, config)
    elapsed = time.perf_counter() - start
    _output_and_exit(
        ctx,
        {"coverage": findings},
        config,
        len(discovered),
        ["coverage"],
        check_counts={"coverage": package_count},
        elapsed=elapsed,
    )


@app.command(
    help="Check mkdocs rendering compatibility. Requires the griffe extra.\n\n"
    "Example: docvet griffe --all"
)
def griffe(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
) -> None:
    """Check mkdocs rendering compatibility using griffe diagnostics.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status.

    Uses three-tier verbosity: ``--quiet`` suppresses all non-finding
    stderr output, default shows the summary line, ``--verbose`` adds
    file discovery count. Passes file count to ``_output_and_exit``
    for quality percentage computation. Skips the check
    when griffe is not installed or ``docstring-style`` is ``"sphinx"``
    (griffe's Google parser is incompatible with RST docstrings). When
    ``griffe`` is listed in ``fail-on`` the skip exits 1, since that
    gate never ran, unless ``fail-on-unavailable = false`` (or
    ``--no-fail-on-unavailable``) opts back out to a warning and exit
    0. A skip with ``griffe`` outside ``fail-on`` never fails the run.

    The summary line is written by ``_output_and_exit`` from the findings
    left after inline suppression, so it matches JSON ``summary.total``.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to check.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.
    """
    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    config = ctx.obj["docvet_config"]

    unavailable = _griffe_unavailability(config)
    if unavailable is not None:
        _write_unavailable_notice(unavailable, note=not quiet)
        _output_and_exit(
            ctx,
            {"griffe": []},
            config,
            len(discovered),
            ["griffe"],
            unavailable=[unavailable],
        )

    start = time.perf_counter()
    findings, griffe_file_count = _run_griffe(
        discovered, config, cache=ctx.obj["source_cache"]
    )
    elapsed = time.perf_counter() - start
    _output_and_exit(
        ctx,
        {"griffe": findings},
        config,
        len(discovered),
        ["griffe"],
        check_counts={"griffe": griffe_file_count},
        elapsed=elapsed,
    )


@app.command(
    help="Start the LSP server for real-time diagnostics.\n\n"
    "Requires the lsp extra. Example: docvet lsp"
)
def lsp() -> None:
    """Start the LSP server on stdio for real-time diagnostics.

    Launches a Language Server Protocol server on stdio that publishes
    docstring quality diagnostics on file open and save events.
    Requires the ``[lsp]`` extra (``pip install docvet[lsp]``).

    Raises:
        typer.Exit: If required LSP dependencies are not installed.
    """
    try:
        from docvet.lsp import start_server
    except ModuleNotFoundError:
        typer.echo(
            "LSP server requires pygls. Install with: pip install docvet[lsp]",
            err=True,
        )
        raise typer.Exit(code=1)
    start_server()


@app.command(
    help="Start the MCP server for docstring quality checks.\n\n"
    "Requires the mcp extra. Example: docvet mcp"
)
def mcp() -> None:
    """Start the MCP server on stdio for agentic integration.

    Launches a Model Context Protocol server on stdio that exposes
    docstring quality checks as MCP tools for AI agents.
    Requires the ``[mcp]`` extra (``pip install docvet[mcp]``).
    Catches both ``ModuleNotFoundError`` and ``ImportError`` to
    handle re-raised import failures gracefully.

    Raises:
        typer.Exit: If required MCP dependencies are not installed.
    """
    try:
        from docvet.mcp import start_server as mcp_start_server
    except ImportError:
        typer.echo(
            "MCP server requires the mcp extra: pip install docvet[mcp]",
            err=True,
        )
        raise typer.Exit(code=1)
    mcp_start_server()


@app.command(
    help="Scaffold missing docstring sections. Preview changes with --dry-run.\n\n"
    "Example: docvet fix --dry-run"
)
def fix(
    ctx: typer.Context,
    files_pos: FilesArgument = None,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Enable verbose output.")
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "-q",
            "--quiet",
            help="Suppress non-finding output (summary, timing, verbose details)."
            " Config warnings are always shown.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show changes without writing files."),
    ] = False,
    staged: StagedOption = False,
    all_files: AllOption = False,
    files: FilesOption = None,
) -> None:
    """Scaffold sections reported missing by enrichment.

    Input failures are retained in the invocation source cache and reported
    as incomplete analysis with a nonzero exit status; the terminal summary
    then carries the attempted, analyzed, and failed file counts instead of
    the fixed-file line.

    Runs enrichment to find missing sections, inserts scaffolded
    placeholders, and writes modified files.  Use ``--dry-run`` to
    preview changes as a unified diff without modifying files.

    Args:
        ctx: Typer invocation context.
        files_pos: Positional file paths to fix.
        verbose: Enable verbose output (subcommand-level).
        quiet: Suppress non-finding output on stderr (subcommand-level).
        dry_run: Show changes without writing files.
        staged: Run on staged files.
        all_files: Run on entire codebase.
        files: Run on specific files via ``--files``.

    Raises:
        typer.Exit: After outputting results (exit code 0 for dry-run,
            determined by ``fail_on`` config otherwise).
    """
    import difflib

    files = _merge_file_args(files_pos, files)
    discovery_mode = _resolve_discovery_mode(staged, all_files, files)
    verbose = verbose or ctx.obj.get("verbose", False)
    quiet = quiet or ctx.obj.get("quiet", False)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    discovered = _discover_and_handle(ctx, discovery_mode, files)
    docvet_config: DocvetConfig = ctx.obj["docvet_config"]

    start = time.perf_counter()
    findings, files_modified, sections_scaffolded, diffs = _run_fix(
        discovered,
        docvet_config,
        dry_run=dry_run,
        show_progress=sys.stderr.isatty() and not dry_run,
        cache=ctx.obj["source_cache"],
    )
    elapsed = time.perf_counter() - start
    errors = ctx.obj["source_cache"].errors
    incomplete_elapsed = elapsed if errors else None

    if dry_run and ctx.obj.get("format") == "json":
        ctx.obj["fix_diffs"] = diffs
        _output_and_exit(
            ctx,
            {"enrichment": findings},
            docvet_config,
            len(discovered),
            ["fix"],
            elapsed=incomplete_elapsed,
        )

    if dry_run:
        # Print unified diffs to stdout, summary to stderr.
        for path, original, modified in diffs:
            diff_lines = difflib.unified_diff(
                original.splitlines(keepends=True),
                modified.splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
            sys.stdout.writelines(diff_lines)
        if not quiet and not errors:
            if files_modified:
                sys.stderr.write(
                    f"Would fix {files_modified} of {len(discovered)} files"
                    f" ({sections_scaffolded} sections scaffolded). ({elapsed:.1f}s)\n"
                )
            else:
                sys.stderr.write(
                    f"No fixes needed (0 of {len(discovered)} files)."
                    f" ({elapsed:.1f}s)\n"
                )
        _output_and_exit(
            ctx,
            {"enrichment": findings},
            docvet_config,
            len(discovered),
            ["fix"],
            elapsed=incomplete_elapsed,
        )

    # Non-dry-run: report scaffold findings via output pipeline.
    if not quiet and not errors:
        if files_modified:
            sys.stderr.write(
                f"Fixed {files_modified} of {len(discovered)} files"
                f" ({sections_scaffolded} sections scaffolded)"
                f" \u2014 {len(findings)} scaffold findings. ({elapsed:.1f}s)\n"
            )
        else:
            sys.stderr.write(
                f"No fixes needed (0 of {len(discovered)} files)"
                f" \u2014 0 findings. ({elapsed:.1f}s)\n"
            )

    _output_and_exit(
        ctx,
        {"enrichment": findings},
        docvet_config,
        len(discovered),
        ["fix"],
        elapsed=incomplete_elapsed,
    )


@app.command(
    help="Show effective configuration and where each value came from.\n\n"
    "Example: docvet --format json config"
)
def config(
    ctx: typer.Context,
    show_defaults: Annotated[
        bool,
        typer.Option(
            "--show-defaults",
            help="Show effective config (accepted for backward compat).",
        ),
    ] = False,
) -> None:
    """Show the merged configuration with per-value provenance.

    Prints the merged config (user values + defaults) in TOML or JSON
    format. Each value is annotated with ``# (user)`` or
    ``# (default)`` to show its source, or with the flag that supplied
    it (for example ``# (--fail-on-unavailable)``) when a global
    command-line flag overrode both; JSON carries the same provenance
    in its ``cli_overridden`` array. Respects the global ``--config``
    flag via ``ctx.obj["config_path"]``.

    Args:
        ctx: Typer invocation context.
        show_defaults: No-op flag accepted for backward compatibility.
    """
    user_keys, pyproject_path = get_user_keys(ctx.obj.get("config_path"))
    if pyproject_path is None:
        typer.echo(
            "docvet: no pyproject.toml found — showing built-in defaults",
            err=True,
        )
    docvet_config: DocvetConfig = ctx.obj["docvet_config"]
    fmt = ctx.obj.get("format")
    cli_overrides = ctx.obj.get("cli_overrides", ())
    if fmt == "json":
        typer.echo(format_config_json(docvet_config, user_keys, cli_overrides))
    else:
        typer.echo(format_config_toml(docvet_config, user_keys, cli_overrides))
