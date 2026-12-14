"""Markdown, terminal, JSON, and summary report generation for docstring findings.

Incomplete input analysis is represented independently from finding gates.

Renders check findings as terminal output (default), markdown reports, or
structured JSON for programmatic consumption. Computes per-check quality
percentages via :func:`compute_quality` and formats them for terminal
display via :func:`format_quality_summary`. Produces an unconditional
summary line for stderr (with optional coverage percentage from the
presence check), groups findings by file, calculates summary statistics
(with required, recommended, and scaffold category breakdowns), and
determines the CLI run outcome via :func:`determine_run_outcome` from
findings, coverage threshold enforcement, and checks that could not
execute.

Examples:
    Generate a terminal report via the CLI:

    ```bash
    $ docvet check --all
    ```

    Write a markdown report to a file:

    ```bash
    $ docvet check --all --format markdown --output report.md
    ```

    Produce JSON output for agent or CI consumption:

    ```bash
    $ docvet check --all --format json
    ```

See Also:
    [`docvet.cli`][]: Subcommands that invoke report rendering.
    [`docvet.checks`][]: Check functions that produce findings.
"""

from __future__ import annotations

import dataclasses
import json
from collections import Counter
from collections.abc import Sequence
from itertools import groupby
from pathlib import Path

import typer

from docvet.checks import Finding
from docvet.checks.presence import PresenceStats
from docvet.config import DocvetConfig
from docvet.source import InputError

__all__: list[str] = []

# ---------------------------------------------------------------------------
# Quality summary data
# ---------------------------------------------------------------------------

_UNIT_BY_CHECK: dict[str, str] = {
    "enrichment": "symbols",
    "freshness": "symbols",
    "coverage": "packages",
    "griffe": "files",
}

_SYMBOL_BASED_CHECKS: frozenset[str] = frozenset({"enrichment", "freshness"})

# ---------------------------------------------------------------------------
# Run status contract
# ---------------------------------------------------------------------------

RUN_STATUS_INCOMPLETE = "incomplete"
RUN_STATUS_PASSED = "passed"
RUN_STATUS_FINDINGS = "findings"
RUN_STATUS_UNAVAILABLE = "unavailable"


@dataclasses.dataclass(frozen=True)
class UnavailableCheck:
    """A check that could not execute during this run.

    Attributes:
        check (str): Check name, e.g. ``"griffe"``.
        reason (str): Short phrase explaining why the check could not
            run, e.g. ``"griffe not installed"``.
        remedy (str): One-line instruction for making the check run.
        blocking (bool): ``True`` when this check failing to run must
            fail the run — the check was configured as a gate *and*
            ``fail-on-unavailable`` is enabled, which it is by
            default.
        configured_gate (bool): ``True`` when the config asked this
            check to gate the run: listed in ``fail-on``, or — for
            presence — enforcing a ``min-coverage`` floor, which gates
            without appearing in ``fail-on``. Named for the gate the
            config configured rather than for ``fail-on`` membership,
            because the floor gates a check that list never names. A
            configured gate that is not *blocking* is the opt-out
            path: the gate never executed, the run still exits 0, and
            the caller is warned loudly.

    Examples:
        Describe a griffe check that could not run:

        ```python
        uc = UnavailableCheck(
            check="griffe",
            reason="griffe not installed",
            remedy="pip install 'docvet[griffe]'",
            blocking=True,
            configured_gate=True,
        )
        ```
    """

    check: str
    reason: str
    remedy: str
    blocking: bool
    configured_gate: bool = False


@dataclasses.dataclass(frozen=True)
class RunOutcome:
    """Exit code and machine-readable status for a completed run.

    Attributes:
        exit_code (int): Process exit code (0 or 1).
        status (str): One of :data:`RUN_STATUS_PASSED`,
            :data:`RUN_STATUS_FINDINGS`, or
            :data:`RUN_STATUS_UNAVAILABLE`, or :data:`RUN_STATUS_INCOMPLETE`.
        reason (str): Human-readable explanation of *status*.

    Examples:
        Describe a clean run:

        ```python
        outcome = RunOutcome(
            exit_code=0,
            status=RUN_STATUS_PASSED,
            reason="no check in fail-on was unavailable or reported findings",
        )
        ```
    """

    exit_code: int
    status: str
    reason: str


@dataclasses.dataclass(frozen=True)
class CheckQuality:
    """Per-check quality percentage data.

    Attributes:
        items_checked (int): Total items analyzed (symbols, packages, or files).
        items_with_findings (int): Unique items that had at least one finding.
        percentage (int): Quality percentage (0-100).
        unit (str): Unit of measurement (``"symbols"``, ``"packages"``,
            or ``"files"``).

    Examples:
        Create a quality result for enrichment:

        ```python
        cq = CheckQuality(
            items_checked=200,
            items_with_findings=8,
            percentage=96,
            unit="symbols",
        )
        ```
    """

    items_checked: int
    items_with_findings: int
    percentage: int
    unit: str


def compute_quality(
    findings_by_check: dict[str, list[Finding]],
    check_counts: dict[str, int],
) -> dict[str, CheckQuality]:
    """Compute per-check quality percentages.

    For enrichment and freshness, unique items are distinct
    ``(file, symbol)`` pairs. For coverage and griffe, unique items
    are distinct ``file`` values.

    Args:
        findings_by_check: Findings grouped by check name.
        check_counts: Total items checked per check (e.g. symbol count
            for enrichment, directory count for coverage).

    Returns:
        Quality data keyed by check name, only for checks present
        in *check_counts*.
    """
    result: dict[str, CheckQuality] = {}
    for check_name, items_checked in check_counts.items():
        findings = findings_by_check.get(check_name, [])
        if check_name in _SYMBOL_BASED_CHECKS:
            items_with_findings = len({(f.file, f.symbol) for f in findings})
        else:
            items_with_findings = len({f.file for f in findings})
        if items_checked == 0:
            pct = 100
        else:
            pct = round((items_checked - items_with_findings) / items_checked * 100)
        result[check_name] = CheckQuality(
            items_checked=items_checked,
            items_with_findings=items_with_findings,
            percentage=pct,
            unit=_UNIT_BY_CHECK.get(check_name, "items"),
        )
    return result


def format_quality_summary(quality: dict[str, CheckQuality]) -> str:
    """Format quality percentages as a compact terminal summary.

    Produces one line per check showing name, percentage, and finding
    count. Only checks present in *quality* appear.

    Args:
        quality: Quality data keyed by check name.

    Returns:
        Formatted summary string ending with a newline.
    """
    lines: list[str] = []
    for check_name, cq in quality.items():
        lines.append(
            f"  {check_name:<14s} {cq.percentage:>3d}%  ({cq.items_with_findings} findings)"
        )
    return "\n".join(lines) + "\n"


_COLORS: dict[str, str] = {
    "required": typer.colors.RED,
    "recommended": typer.colors.YELLOW,
    "scaffold": typer.colors.CYAN,
}

_CATEGORY_TO_SEVERITY: dict[str, str] = {
    "required": "high",
    "recommended": "low",
    "scaffold": "medium",
}


def _colorize(text: str, color: str, *, no_color: bool) -> str:
    """Apply ANSI color to text unless no_color is set.

    Args:
        text: The text to colorize.
        color: The typer color constant.
        no_color: If True, return text unchanged.

    Returns:
        The optionally colorized text.
    """
    if no_color:
        return text
    return typer.style(text, fg=color)


def format_terminal(findings: list[Finding], *, no_color: bool = False) -> str:
    """Format findings for terminal output.

    Each finding is printed as ``file:line: rule message [category]``,
    grouped by file. The summary line shows total count with required
    and recommended breakdowns; the scaffold count is included only
    when greater than zero.

    Args:
        findings: List of findings to format.
        no_color: If True, suppress ANSI color codes.

    Returns:
        Formatted terminal output string, or empty string if no findings.
    """
    if not findings:
        return ""

    sorted_findings = sorted(findings, key=lambda f: (f.file, f.line))
    lines: list[str] = []

    for _file_path, group in groupby(sorted_findings, key=lambda f: f.file):
        if lines:
            lines.append("")
        for finding in group:
            tag = _colorize(
                f"[{finding.category}]",
                _COLORS[finding.category],
                no_color=no_color,
            )
            lines.append(
                f"{finding.file}:{finding.line}: {finding.rule} {finding.message} {tag}"
            )

    counts = Counter(f.category for f in findings)
    lines.append("")
    parts = [
        f"{counts['required']} required",
        f"{counts['recommended']} recommended",
    ]
    if counts.get("scaffold"):
        parts.append(f"{counts['scaffold']} scaffold")
    lines.append(f"{len(findings)} findings ({', '.join(parts)})")
    return "\n".join(lines) + "\n"


def format_markdown(findings: list[Finding]) -> str:
    """Format findings as a GFM markdown table with summary footer.

    Produces a pipe-delimited table with File, Line, Rule, Symbol,
    Message, and Category columns, followed by a bold summary count
    showing required and recommended breakdowns. The scaffold count
    is included only when greater than zero.

    Args:
        findings: List of findings to format.

    Returns:
        Formatted markdown table string, or empty string if no findings.
    """
    if not findings:
        return ""

    sorted_findings = sorted(findings, key=lambda f: (f.file, f.line))
    lines: list[str] = [
        "| File | Line | Rule | Symbol | Message | Category |",
        "|------|------|------|--------|---------|----------|",
    ]

    for finding in sorted_findings:
        escaped_message = finding.message.replace("|", "\\|")
        lines.append(
            f"| {finding.file} | {finding.line} | {finding.rule} "
            f"| {finding.symbol} | {escaped_message} | {finding.category} |"
        )

    counts = Counter(f.category for f in findings)
    lines.append("")
    parts = [
        f"{counts['required']} required",
        f"{counts['recommended']} recommended",
    ]
    if counts.get("scaffold"):
        parts.append(f"{counts['scaffold']} scaffold")
    lines.append(f"**{len(findings)} findings** ({', '.join(parts)})")
    return "\n".join(lines) + "\n"


def format_json(
    findings: list[Finding],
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
) -> str:
    """Format findings as a structured JSON object.

    Produces a JSON object with a ``findings`` array and a ``summary``
    object. Each finding includes all six ``Finding`` fields plus a
    derived ``severity`` field (``"high"`` for required, ``"medium"``
    for scaffold, ``"low"`` for recommended). The ``summary.by_category``
    object always includes ``required``, ``recommended``, and ``scaffold``
    keys (defaulting to 0). When *presence_stats* is provided, a
    ``presence_coverage`` object is added using
    :attr:`PresenceStats.percentage` for documented/total counts,
    percentage, threshold, and pass/fail status. When *quality* is
    provided, a ``quality`` object is added with per-check percentage
    breakdowns. When *suppressed* is provided, a ``suppressed`` array
    is added alongside ``findings``. When *run* is provided, a ``run``
    object is added carrying ``status``, ``exit_code``, ``exit_reason``,
    and an ``unavailable_checks`` array (empty when every check ran),
    so consumers can tell a clean run from one that skipped a check.
    When *next_steps* is provided, a ``help`` array of one-line hints
    is added, empty when the output needs no follow-up.
    Always returns a valid JSON object, even when there are no findings.

    Args:
        input_errors: Structured input failures that make this run incomplete.
        files_attempted: Unique requested inputs, including invalid targets.
        files_analyzed: Unique inputs successfully consumed by analysis.
        files_failed: Unique inputs with processing failures.
        diffs: Dry-run source replacements, without filesystem mutation.
        next_steps: Hints for what to run next, emitted as the ``help``
            array, or *None* to omit the key.
        findings: List of findings to format.
        file_count: Number of files that were checked.
        presence_stats: Aggregate presence coverage stats, or *None*
            when the presence check did not run.
        min_coverage: Coverage threshold from config (0.0 means no
            threshold enforcement).
        quality: Per-check quality data, or *None* when ``--summary``
            was not used.
        suppressed: Suppressed findings list, or *None* when
            suppression data is not requested.
        run: Run outcome for the ``run`` object, or *None* to omit it.
        unavailable: Checks that could not execute, reported inside
            the ``run`` object.

    Returns:
        JSON string with ``indent=2`` formatting.

    Examples:
        Format findings for JSON output:

        ```python
        from docvet.checks import Finding

        fs = [Finding("a.py", 1, "f", "missing-raises", "msg", "required")]
        result = format_json(fs, 10)
        # '{"findings": [...], "summary": {"total": 1, ...}}'
        ```
    """
    sorted_findings = sorted(findings, key=lambda f: (f.file, f.line))
    counts = Counter(f.category for f in findings)

    obj: dict[str, object] = {
        "findings": [
            {
                "file": f.file,
                "line": f.line,
                "symbol": f.symbol,
                "rule": f.rule,
                "message": f.message,
                "category": f.category,
                "severity": _CATEGORY_TO_SEVERITY[f.category],
            }
            for f in sorted_findings
        ],
        "summary": {
            "total": len(findings),
            "by_category": {
                "required": counts.get("required", 0),
                "recommended": counts.get("recommended", 0),
                "scaffold": counts.get("scaffold", 0),
            },
            "files_checked": file_count,
            "files_attempted": file_count
            if files_attempted is None
            else files_attempted,
            "files_analyzed": file_count if files_analyzed is None else files_analyzed,
            "files_failed": files_failed,
        },
    }
    if suppressed is not None:
        sorted_suppressed = sorted(suppressed, key=lambda f: (f.file, f.line))
        obj["suppressed"] = [
            {
                "file": f.file,
                "line": f.line,
                "symbol": f.symbol,
                "rule": f.rule,
                "message": f.message,
                "category": f.category,
                "severity": _CATEGORY_TO_SEVERITY[f.category],
            }
            for f in sorted_suppressed
        ]
    if presence_stats is not None:
        pct = presence_stats.percentage
        obj["presence_coverage"] = {
            "documented": presence_stats.documented,
            "total": presence_stats.total,
            "percentage": None
            if input_errors and files_analyzed == 0
            else round(pct, 1),
            "complete": not input_errors,
            "threshold": min_coverage,
            "passed": not input_errors and pct >= min_coverage,
        }
    if quality is not None:
        obj["quality"] = {name: dataclasses.asdict(cq) for name, cq in quality.items()}
    if run is not None:
        obj["run"] = {
            "status": run.status,
            "input_errors": [dataclasses.asdict(error) for error in input_errors],
            "exit_code": run.exit_code,
            "exit_reason": run.reason,
            "unavailable_checks": [
                dataclasses.asdict(u)
                for u in sorted(unavailable, key=lambda u: u.check)
            ],
        }
    if diffs is not None:
        obj["diffs"] = [
            {"file": path, "original": original, "modified": modified}
            for path, original, modified in diffs
        ]
    if next_steps is not None:
        obj["help"] = list(next_steps)
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def format_summary(
    file_count: int,
    checks: Sequence[str],
    findings: list[Finding],
    elapsed: float,
    *,
    coverage_pct: float | None = None,
) -> str:
    """Format the unconditional summary line for stderr.

    Produces a one-line summary showing file count, checks that ran,
    finding count with category breakdown (required and recommended,
    plus scaffold when count is greater than zero), optional coverage
    percentage, and elapsed time. Uses the "Vetted" brand verb and an
    em dash separator.

    Args:
        file_count: Number of files that were checked.
        checks: List of check names that were run.
        findings: All findings across all checks.
        elapsed: Total elapsed time in seconds.
        coverage_pct: Docstring coverage percentage from the presence
            check. When not *None*, appended to the detail string.

    Returns:
        Formatted summary string ending with a newline.

    Examples:
        Zero findings:

        ```python
        format_summary(12, ["enrichment", "freshness"], [], 1.5)
        # 'Vetted 12 files [enrichment, freshness] — no findings. (1.5s)'
        ```

        With findings and coverage:

        ```python
        from docvet.checks import Finding

        fs = [Finding("f", 1, "s", "r", "m", "required")]
        format_summary(1, ["enrichment"], fs, 0.3, coverage_pct=87.0)
        # 'Vetted 1 files [enrichment] — 1 findings (...), 87.0% coverage. (0.3s)'
        ```
    """
    check_list = ", ".join(checks)
    if findings:
        counts = Counter(f.category for f in findings)
        parts = [
            f"{counts['required']} required",
            f"{counts['recommended']} recommended",
        ]
        if counts.get("scaffold"):
            parts.append(f"{counts['scaffold']} scaffold")
        detail = f"{len(findings)} findings ({', '.join(parts)})"
    else:
        detail = "no findings"
    if coverage_pct is not None:
        detail = f"{detail}, {coverage_pct:.1f}% coverage"
    return (
        f"Vetted {file_count} files [{check_list}] \u2014 {detail}. ({elapsed:.1f}s)\n"
    )


def format_verbose_header(file_count: int, checks: Sequence[str]) -> str:
    """Format the verbose mode header line.

    Args:
        file_count: Number of files being checked.
        checks: List of check names being run.

    Returns:
        Formatted header string.
    """
    return f"Checking {file_count} files [{', '.join(checks)}]\n"


def write_report(
    findings: list[Finding],
    output: Path,
    *,
    fmt: str = "markdown",
    file_count: int = 0,
) -> None:
    """Write formatted findings to a file.

    Args:
        findings: List of findings to write.
        output: Path to write the report to.
        fmt: Output format — ``"markdown"``, ``"terminal"``, or
            ``"json"``.
        file_count: Number of files checked. Only used when
            *fmt* is ``"json"`` (for the summary object).

    Raises:
        ValueError: If fmt is not a recognized format.
    """
    if fmt == "markdown":
        content = format_markdown(findings)
    elif fmt == "terminal":
        content = format_terminal(findings, no_color=True)
    elif fmt == "json":
        content = format_json(findings, file_count)
    else:
        msg = f"Unknown format: {fmt!r}. Expected 'markdown', 'terminal', or 'json'"
        raise ValueError(msg)
    output.write_text(content)


def determine_run_outcome(
    findings_by_check: dict[str, list[Finding]],
    config: DocvetConfig,
    *,
    presence_stats: PresenceStats | None = None,
    unavailable: Sequence[UnavailableCheck] = (),
    input_errors: Sequence[InputError] = (),
) -> RunOutcome:
    """Determine the exit code and run status for a completed run.

    A check listed in ``fail-on`` that could not execute fails the run
    with :data:`RUN_STATUS_UNAVAILABLE` when ``fail-on-unavailable``
    is enabled, which it is by default: the gate was configured, so a
    run that never executed it cannot report success. The exit code is
    the same 1 a findings failure uses, so *status* is what tells the
    two apart. Disabling ``fail-on-unavailable`` still exits 0 for such
    a run (the caller is warned loudly instead). The reason names the
    gate as "configured to gate the run" rather than naming ``fail-on``,
    because a ``min-coverage`` floor gates presence without that list
    ever mentioning it. An unavailable check that nothing gates on --
    neither ``fail-on`` membership nor a ``min-coverage`` floor -- never
    affects the exit code. Otherwise the run fails with :data:`RUN_STATUS_FINDINGS` when a
    ``fail-on`` check produced findings or the presence coverage
    threshold (compared via :attr:`PresenceStats.percentage`) is
    configured and not met. A run that passes while a ``fail-on``
    check could not execute names that check in its *reason*, so the
    reason never contradicts the ``unavailable_checks`` it is emitted
    beside. *status* reports which condition blocked the run, not
    everything that happened: a blocked run that also has ``fail-on``
    findings stays :data:`RUN_STATUS_UNAVAILABLE` and names both facts
    in its *reason*, so consumers read the findings total rather than
    inferring it from *status*.

    Args:
        input_errors: Structured input failures that make this run incomplete.
        findings_by_check: Findings grouped by check name.
        config: The docvet configuration with fail_on list.
        presence_stats: Aggregate presence coverage stats, or *None*
            when the presence check did not run.
        unavailable: Checks that could not execute during this run.

    Returns:
        The :class:`RunOutcome` for this run.

    Examples:
        A configured gate that could not run fails:

        ```python
        from docvet.config import DocvetConfig

        uc = UnavailableCheck(
            "griffe", "griffe not installed", "...", True, configured_gate=True
        )
        outcome = determine_run_outcome(
            {},
            DocvetConfig(fail_on=["griffe"]),
            unavailable=[uc],
        )
        # outcome.exit_code == 1, outcome.status == "unavailable"
        ```
    """
    if input_errors:
        return RunOutcome(
            1, RUN_STATUS_INCOMPLETE, "requested input analysis is incomplete"
        )
    failed = [c for c in config.fail_on if findings_by_check.get(c, [])]
    blocking = [u for u in unavailable if u.blocking]
    if blocking:
        detail = "; ".join(f"{u.check} ({u.reason})" for u in blocking)
        reason = f"checks configured to gate the run could not run: {detail}"
        if failed:
            reason += (
                "; checks configured in fail-on also have findings:"
                f" {', '.join(failed)}"
            )
        return RunOutcome(
            exit_code=1,
            status=RUN_STATUS_UNAVAILABLE,
            reason=reason,
        )

    if failed:
        return RunOutcome(
            exit_code=1,
            status=RUN_STATUS_FINDINGS,
            reason=f"checks configured in fail-on have findings: {', '.join(failed)}",
        )

    if (
        presence_stats is not None
        and config.presence.min_coverage > 0.0
        and presence_stats.percentage < config.presence.min_coverage
    ):
        return RunOutcome(
            exit_code=1,
            status=RUN_STATUS_FINDINGS,
            reason=(
                f"docstring coverage {presence_stats.percentage:.1f}% is below the"
                f" {config.presence.min_coverage:.1f}% threshold"
            ),
        )

    advisory = [u for u in unavailable if u.configured_gate]
    if advisory:
        detail = "; ".join(f"{u.check} ({u.reason})" for u in advisory)
        return RunOutcome(
            exit_code=0,
            status=RUN_STATUS_PASSED,
            reason=(
                "no check in fail-on reported findings, but these checks were"
                " configured to gate the run and could not run, with"
                f" fail-on-unavailable disabled: {detail}"
            ),
        )

    return RunOutcome(
        exit_code=0,
        status=RUN_STATUS_PASSED,
        reason="no check in fail-on was unavailable or reported findings",
    )
