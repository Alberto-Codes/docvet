"""CLI output pipeline — format dispatch, suppression, and exit logic.

Input failures produce incomplete JSON outcomes and one terminal diagnostic.
Suppression directives for structural coverage findings are decoded without
parsing, so they never add a source failure to the shared cache.

Handles the unified output pipeline for all CLI commands: applies inline
suppression filters, resolves output format, dispatches to formatters,
writes quality summaries, and exits with the code from
[`determine_run_outcome`][docvet.reporting.determine_run_outcome], which
also supplies the ``run`` status block carried by JSON output. Terminal
and JSON output end with next-step hints built by
[`build_next_steps`][docvet.cli._hints.build_next_steps] when the run
leaves an obvious follow-up; ``--quiet`` drops them from terminal output.

See Also:
    [`docvet.cli`][]: CLI application and subcommands.
    [`docvet.cli._hints`][]: Next-step hints appended to the output.
    [`docvet.reporting`][]: Report formatters consumed by the pipeline.
    [`docvet.cli._suppression`][]: Suppression parsing and filtering.

Examples:
    The output pipeline is invoked by each CLI subcommand:

    ```python
    _output_and_exit(ctx, findings_by_check, config, file_count, checks)
    ```
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

import typer

import docvet.cli as _cli_pkg
from docvet.checks import Finding
from docvet.checks.presence import PresenceStats
from docvet.cli._suppression import (
    SuppressionMap,
    filter_findings,
    parse_suppression_directives,
)
from docvet.config import DocvetConfig
from docvet.reporting import CheckQuality, RunOutcome, UnavailableCheck
from docvet.source import InputError, SourceCache, decode_source

from ._hints import build_next_steps, format_help


def _emit_findings(
    resolved_fmt: str,
    all_findings: list[Finding],
    output_path: str | None,
    no_color: bool,
    file_count: int,
    *,
    presence_stats: PresenceStats | None = None,
    min_coverage: float = 0.0,
    quality: dict[str, CheckQuality] | None = None,
    suppressed: list[Finding] | None = None,
    run: RunOutcome | None = None,
    unavailable: Sequence[UnavailableCheck] = (),
    input_errors: Sequence[InputError] = (),
    files_attempted: int | None = None,
    files_analyzed: int | None = None,
    files_failed: int = 0,
    diffs: Sequence[tuple[str, str, str]] | None = None,
    next_steps: Sequence[str] | None = None,
) -> None:
    """Write findings to stdout or a file in the resolved format.

    Dispatches to the appropriate formatter based on ``resolved_fmt``.
    JSON format always emits output (even with zero findings). For
    non-JSON formats, findings output is skipped when there are no
    findings (no file is written). Next-step hints go into the JSON
    ``help`` array, or follow terminal findings on stdout as a
    ``help[n]:`` block; markdown and ``--output`` reports carry none.

    Args:
        next_steps: Hints for what to run next; *None* omits them.
        input_errors: Structured input failures that make this run incomplete.
        files_attempted: Unique requested inputs, including invalid targets.
        files_analyzed: Unique inputs successfully consumed by analysis.
        files_failed: Unique inputs with processing failures.
        diffs: Dry-run source replacements, without filesystem mutation.
        resolved_fmt: One of ``"terminal"``, ``"markdown"``, or ``"json"``.
        all_findings: Flattened list of findings across all checks.
        output_path: File path to write to, or ``None`` for stdout.
        no_color: Whether to suppress ANSI color in terminal output.
        file_count: Number of files checked (used by JSON format).
        presence_stats: Aggregate presence coverage stats for JSON output.
        min_coverage: Coverage threshold from config for JSON output.
        quality: Per-check quality data for JSON output, or *None*.
        suppressed: Suppressed findings for JSON output, or *None*.
        run: Run outcome for JSON output, or *None*.
        unavailable: Checks that could not execute, for JSON output.
    """
    if resolved_fmt == "json":
        json_output = _cli_pkg.format_json(
            all_findings,
            file_count,
            presence_stats=presence_stats,
            min_coverage=min_coverage,
            quality=quality,
            suppressed=suppressed,
            run=run,
            unavailable=unavailable,
            input_errors=input_errors,
            files_attempted=files_attempted,
            files_analyzed=files_analyzed,
            files_failed=files_failed,
            diffs=diffs,
            next_steps=next_steps,
        )
        if output_path:
            Path(output_path).write_text(json_output)
        else:
            sys.stdout.write(json_output)
    elif output_path:
        if all_findings:
            _cli_pkg.write_report(all_findings, Path(output_path), fmt=resolved_fmt)
    elif resolved_fmt == "markdown":
        if all_findings:
            sys.stdout.write(_cli_pkg.format_markdown(all_findings))
    else:
        text = ""
        if all_findings:
            text = _cli_pkg.format_terminal(all_findings, no_color=no_color)
        help_block = format_help(next_steps or ())
        if text and help_block:
            text += "\n"
        sys.stdout.write(text + help_block)


def _format_coverage_line(stats: PresenceStats, threshold: float) -> str:
    """Format the verbose coverage status line for stderr.

    Uses :attr:`PresenceStats.percentage` for the coverage calculation.

    Args:
        stats: Aggregate presence coverage stats.
        threshold: Minimum coverage threshold (0.0 means no threshold).

    Returns:
        Formatted coverage line ending with a newline.
    """
    pct = stats.percentage
    if threshold > 0.0:
        status = "passes" if pct >= threshold else "below"
        return (
            f"Docstring coverage: {stats.documented}/{stats.total}"
            f" symbols ({pct:.1f}%) \u2014 {status} {threshold:.1f}% threshold\n"
        )
    return (
        f"Docstring coverage: {stats.documented}/{stats.total} symbols ({pct:.1f}%)\n"
    )


def _resolve_format(fmt_opt: str | None, output_path: str | None) -> str:
    """Resolve the output format from CLI options.

    Uses a three-tier precedence chain: explicit ``--format`` first,
    then ``--output`` implies markdown, then terminal as default.

    Args:
        fmt_opt: Explicit format option value, or *None*.
        output_path: Output file path, or *None*.

    Returns:
        Resolved format string: ``"terminal"``, ``"markdown"``, or ``"json"``.
    """
    if fmt_opt is not None:
        return fmt_opt
    if output_path is not None:
        return "markdown"
    return "terminal"


def _apply_suppressions(
    findings_by_check: dict[str, list[Finding]],
    *,
    cache: SourceCache | None = None,
) -> tuple[dict[str, list[Finding]], list[Finding]]:
    """Filter suppressed findings from all checks.

    Reads source files to parse suppression directives, then partitions
    findings into active and suppressed. Source files are cached to avoid
    redundant reads when multiple checks produce findings in the same file.
    Files that cannot be read or decoded are treated as having no
    suppression directives. Files named only by structural ``coverage``
    findings are decoded without parsing, so they never add a source
    failure to the shared cache.

    Args:
        cache: Shared source documents and input failures for this invocation.
        findings_by_check: Findings grouped by check name.

    Returns:
        A tuple of ``(active_by_check, all_suppressed)`` where
        *active_by_check* mirrors the input structure with suppressed
        findings removed, and *all_suppressed* is the flat list of
        all suppressed findings across all checks.
    """
    # Collect unique file paths and cache source + suppression maps.
    all_files: set[str] = set()
    structural_files: set[str] = set()
    for check, findings in findings_by_check.items():
        target = structural_files if check == "coverage" else all_files
        for f in findings:
            target.add(f.file)

    cache = cache if cache is not None else SourceCache()
    suppression_cache: dict[str, SuppressionMap] = {}
    for file_path in all_files:
        document = cache.get(Path(file_path))
        if document is None:
            suppression_cache[file_path] = SuppressionMap()
            continue
        suppression_cache[file_path] = parse_suppression_directives(
            document.text, file_path
        )
    for file_path in structural_files - all_files:
        try:
            text, _ = decode_source(Path(file_path).read_bytes())
        except (OSError, SyntaxError, UnicodeError, LookupError):
            suppression_cache[file_path] = SuppressionMap()
            continue
        suppression_cache[file_path] = parse_suppression_directives(text, file_path)

    # Filter each check's findings.
    active_by_check: dict[str, list[Finding]] = {}
    all_suppressed: list[Finding] = []

    for check_name, findings in findings_by_check.items():
        active_for_check: list[Finding] = []
        # Group by file for efficient filtering.
        by_file: dict[str, list[Finding]] = {}
        for f in findings:
            by_file.setdefault(f.file, []).append(f)

        for file_path, file_findings in by_file.items():
            smap = suppression_cache.get(file_path, SuppressionMap())
            active, suppressed = filter_findings(file_findings, file_path, smap)
            active_for_check.extend(active)
            all_suppressed.extend(suppressed)

        active_by_check[check_name] = active_for_check

    return active_by_check, all_suppressed


def _config_path_arg(ctx: typer.Context) -> str | None:
    """Return the ``--config`` path the caller passed, as a string.

    Args:
        ctx: Typer context carrying global options in ``ctx.obj``.

    Returns:
        The path as given on the command line, or *None* when the
        config was auto-detected.
    """
    config_path = ctx.obj.get("config_path")
    return str(config_path) if config_path is not None else None


def _output_and_exit(
    ctx: typer.Context,
    findings_by_check: dict[str, list[Finding]],
    config: DocvetConfig,
    file_count: int,
    checks: list[str],
    *,
    presence_stats: PresenceStats | None = None,
    check_counts: dict[str, int] | None = None,
    unavailable: Sequence[UnavailableCheck] = (),
    elapsed: float | None = None,
    coverage_pct: float | None = None,
) -> None:
    """Resolve output options, apply suppressions, emit findings, and exit.

    Structured input errors take precedence over finding gates. Coverage is
    reported as incomplete when any requested input fails.

    Implements the unified output pipeline: applies inline suppression
    filters (``# docvet: ignore[rule]``) to partition findings into
    active and suppressed, writes the one-line run summary to stderr
    from the active findings (so it agrees with the JSON summary and
    the exit code), resolves ``no_color`` from environment and
    TTY state, optionally prints a verbose header and suppressed listing
    to stderr, resolves the output format via a three-tier precedence
    chain (explicit ``--format``, then ``--output`` implies markdown,
    then terminal default), builds next-step hints from what the run
    observed, delegates to :func:`_emit_findings` for format dispatch,
    and raises ``typer.Exit`` with the appropriate exit code.

    Args:
        ctx: Typer context carrying global options in ``ctx.obj``.
        findings_by_check: Findings grouped by check name.
        config: Loaded docvet configuration.
        file_count: Number of files that were checked.
        checks: List of check names that were run.
        presence_stats: Aggregate presence coverage stats, or *None*
            when the presence check did not run.
        check_counts: Per-check item counts for quality computation,
            or *None* when ``--summary`` is not active.
        unavailable: Checks that could not execute during this run.
            A check listed in ``fail-on`` that could not execute fails
            the run unless ``fail-on-unavailable`` is disabled.
        elapsed: Wall-clock seconds the checks took. When given and
            ``--quiet`` is off, the run summary line is written to
            stderr; *None* skips the summary line.
        coverage_pct: Docstring coverage percentage appended to the
            run summary line, or *None* to omit it.

    Raises:
        typer.Exit: With the exit code from
            :func:`~docvet.reporting.determine_run_outcome`.
    """
    output_path = ctx.obj.get("output")
    verbose = ctx.obj.get("verbose", False)
    quiet = ctx.obj.get("quiet", False)
    summary = ctx.obj.get("summary", False)
    fmt_opt = ctx.obj.get("format")

    # 1. Resolve no_color
    no_color = (
        os.environ.get("NO_COLOR", "") != ""
        or not sys.stdout.isatty()
        or output_path is not None
    )

    # 2. Apply suppressions before flattening
    cache = ctx.obj.get("source_cache", SourceCache())
    findings_by_check, all_suppressed = _apply_suppressions(
        findings_by_check, cache=cache
    )
    errors = cache.errors
    selected = ctx.obj.get("selected_paths", set())
    failed_paths = {Path(error.file).absolute() for error in errors}
    attempted = (
        {path.resolve() for path in selected}
        | set(cache.attempted_paths)
        | failed_paths
    )
    analyzed = set(cache.successful_paths)
    if "coverage" in checks:
        analyzed |= {path.resolve() for path in selected}
    if errors:
        coverage_pct = None
        for error in errors:
            sys.stderr.write(f"error: {error.file}: {error.kind}: {error.message}\n")
        sys.stderr.write(
            "Analysis incomplete; requested scope was not fully analyzed.\n"
        )

    # 3. Flatten findings
    all_findings: list[Finding] = []
    for findings in findings_by_check.values():
        all_findings.extend(findings)

    # 3b. Run summary line, counted from the post-suppression findings
    if elapsed is not None and not quiet and errors:
        sys.stderr.write(
            f"Analysis incomplete: {len(attempted)} files attempted, "
            f"{len(analyzed - failed_paths)} analyzed, {len(failed_paths)} failed; "
            f"{len(all_findings)} findings in the analyzed subset. ({elapsed:.1f}s)\n"
        )
    elif elapsed is not None and not quiet:
        sys.stderr.write(
            _cli_pkg.format_summary(
                file_count, checks, all_findings, elapsed, coverage_pct=coverage_pct
            )
        )

    # 4. Verbose header to stderr (only for multi-check runs)
    if verbose and not quiet and len(checks) > 1:
        sys.stderr.write(_cli_pkg.format_verbose_header(file_count, checks))

    # 5. Verbose coverage line
    if verbose and not quiet and presence_stats is not None and not errors:
        sys.stderr.write(
            _format_coverage_line(presence_stats, config.presence.min_coverage)
        )

    # 6. Verbose suppressed count to stderr
    if verbose and not quiet and all_suppressed:
        sys.stderr.write(f"Suppressed ({len(all_suppressed)}):\n")
        for sf in sorted(all_suppressed, key=lambda f: (f.file, f.line)):
            sys.stderr.write(
                f"  {sf.file}:{sf.line}: {sf.rule} {sf.message} [suppressed]\n"
            )

    # 7. Compute quality if --summary and counts available
    quality = None
    if summary and check_counts is not None and (not errors or analyzed - failed_paths):
        quality = _cli_pkg.compute_quality(findings_by_check, check_counts)

    # 8. Resolve the run outcome so the exit code and JSON status agree
    outcome = _cli_pkg.determine_run_outcome(
        findings_by_check,
        config,
        presence_stats=presence_stats,
        unavailable=unavailable,
        input_errors=errors,
    )

    # 9. Resolve format, emit findings
    resolved_fmt = _resolve_format(fmt_opt, output_path)
    next_steps = build_next_steps(
        command=ctx.info_name or "check",
        mode=ctx.obj.get("discovery_mode"),
        files=ctx.obj.get("explicit_files"),
        findings=all_findings,
        file_count=file_count,
        unavailable=unavailable,
        config_path=_config_path_arg(ctx),
        incomplete=bool(errors),
    )
    _emit_findings(
        resolved_fmt,
        all_findings,
        output_path,
        no_color,
        file_count,
        presence_stats=presence_stats,
        min_coverage=config.presence.min_coverage,
        quality=quality if resolved_fmt == "json" else None,
        suppressed=all_suppressed if resolved_fmt == "json" else None,
        run=outcome if resolved_fmt == "json" else None,
        unavailable=unavailable,
        input_errors=errors,
        files_attempted=len(attempted) if "selected_paths" in ctx.obj else file_count,
        files_analyzed=len(analyzed - failed_paths)
        if "selected_paths" in ctx.obj
        else file_count,
        files_failed=len(failed_paths),
        diffs=ctx.obj.get("fix_diffs"),
        # --quiet drops hints from terminal output; JSON keeps them as data.
        next_steps=next_steps if resolved_fmt == "json" or not quiet else None,
    )

    # 10. Quality summary to stderr (after findings, before exit)
    if summary and not quiet and quality is not None:
        if errors:
            sys.stderr.write("Observed subset quality (analysis incomplete):\n")
        sys.stderr.write(_cli_pkg.format_quality_summary(quality))

    raise typer.Exit(outcome.exit_code)
