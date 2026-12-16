"""Unit tests for the docvet CLI."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import ANY, MagicMock

import pytest
import typer
from typer.testing import CliRunner

from docvet.checks.presence import PresenceStats
from docvet.cli import (
    FreshnessMode,
    _merge_file_args,
    _run_coverage,
    _run_enrichment,
    _run_freshness,
    _run_griffe,
    _run_presence,
    app,
)
from docvet.config import DocvetConfig, PresenceConfig, load_config
from docvet.discovery import DiscoveryMode
from docvet.reporting import (
    RUN_STATUS_FINDINGS,
    RUN_STATUS_PASSED,
    RUN_STATUS_UNAVAILABLE,
    RunOutcome,
)

pytestmark = pytest.mark.unit


# Git location-override variables docvet must strip before shelling out
# to git, so a hook-inherited GIT_DIR cannot redirect the child process
# away from the working directory docvet passes as ``cwd``.  GIT_INDEX_FILE
# is not one of them: it selects the index git chose for the hook.
_GIT_OVERRIDES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
)


def _git_env_without_overrides() -> dict[str, str]:
    """Build the environment docvet is expected to hand to git."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_OVERRIDES}


runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _non_timing_lines(output: str) -> list[str]:
    """Return output lines excluding summary lines."""
    return [line for line in output.splitlines() if not line.startswith("Vetted ")]


# ---------------------------------------------------------------------------
# Autouse fixture — mock config loading and file discovery for all tests
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_config_and_discovery(mocker):
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mocker.patch("docvet.cli.load_config", return_value=DocvetConfig())
    mocker.patch("docvet.cli.discover_files", return_value=[Path("/fake/file.py")])
    mocker.patch(
        "docvet.cli._run_presence",
        return_value=([], PresenceStats(documented=0, total=0)),
    )
    mocker.patch("docvet.cli._run_enrichment", return_value=([], 0))
    mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    mocker.patch("docvet.cli._run_coverage", return_value=([], 0))
    mocker.patch("docvet.cli._run_griffe", return_value=([], 0))


# ---------------------------------------------------------------------------
# Help & discovery
# ---------------------------------------------------------------------------


def test_app_when_invoked_with_no_args_shows_help():
    result = runner.invoke(app, [])
    assert result.exit_code == 0
    assert "docstring quality vetting" in result.output.lower()


def test_app_when_invoked_with_help_shows_all_subcommands():
    result = runner.invoke(app, ["--help"])
    output = result.output
    assert "check" in output
    assert "presence" in output
    assert "enrichment" in output
    assert "freshness" in output
    assert "coverage" in output
    assert "griffe" in output
    assert "config" in output
    assert "lsp" in output
    assert "mcp" in output


@pytest.mark.parametrize(
    ("command", "example"),
    [
        ("check", "docvet check --all"),
        ("presence", "docvet presence --all"),
        ("enrichment", "docvet enrichment src/example.py"),
        ("freshness", "docvet freshness --mode drift"),
        ("coverage", "docvet coverage --all"),
        ("griffe", "docvet griffe --all"),
        ("lsp", "Example: docvet lsp"),
        ("mcp", "Example: docvet mcp"),
        ("fix", "docvet fix --dry-run"),
        ("config", "docvet --format json config"),
    ],
)
def test_subcommand_help_shows_usage_not_internal_docstrings(
    command: str, example: str
) -> None:
    result = runner.invoke(app, [command, "--help"], terminal_width=120)
    assert result.exit_code == 0
    output = _strip_ansi(result.output)
    assert "Args:" not in output
    assert "Raises:" not in output
    assert "_output_and_exit" not in output
    assert "ModuleNotFoundError" not in output
    assert example in output


def test_check_help_when_invoked_shows_discovery_flags():
    result = runner.invoke(app, ["check", "--help"])
    output = _strip_ansi(result.output)
    assert "--staged" in output
    assert "--all" in output
    assert "--files" in output


def test_check_help_when_invoked_shows_correct_description():
    result = runner.invoke(app, ["check", "--help"])
    assert "Run all enabled checks" in result.output


def test_enrichment_help_when_invoked_shows_correct_description():
    result = runner.invoke(app, ["enrichment", "--help"])
    assert "missing docstring sections" in result.output


def test_freshness_help_when_invoked_shows_mode_flag():
    result = runner.invoke(app, ["freshness", "--help"])
    assert "--mode" in _strip_ansi(result.output)


def test_freshness_help_when_invoked_shows_correct_description():
    result = runner.invoke(app, ["freshness", "--help"])
    assert "stale docstrings" in result.output


def test_coverage_help_when_invoked_shows_correct_description():
    result = runner.invoke(app, ["coverage", "--help"])
    assert "invisible to mkdocs" in result.output


def test_griffe_help_when_invoked_shows_correct_description():
    result = runner.invoke(app, ["griffe", "--help"])
    assert "rendering compatibility" in result.output


# ---------------------------------------------------------------------------
# --version flag
# ---------------------------------------------------------------------------


def test_app_rejects_dash_v_before_a_command_instead_of_printing_version():
    result = runner.invoke(app, ["-v", "check", "--all"])

    import importlib.metadata

    # The error text is not matched: CI forces colour, which splits it
    # with ANSI codes. A usage error with no version is the contract.
    assert result.exit_code == 2
    assert result.stdout == ""
    assert importlib.metadata.version("docvet") not in result.output


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_app_when_invoked_with_version_flag_prints_bare_version(flag):
    import importlib.metadata

    expected_version = importlib.metadata.version("docvet")
    result = runner.invoke(app, [flag])
    assert result.exit_code == 0
    assert result.output == f"{expected_version}\n"


# ---------------------------------------------------------------------------
# Subcommand exit codes & output
# ---------------------------------------------------------------------------


def test_check_when_invoked_with_no_flags_exits_successfully():
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0


def test_check_when_invoked_runs_all_checks_in_order(mocker):
    from docvet.checks import Finding

    mocker.patch(
        "docvet.cli._run_enrichment",
        return_value=(
            [
                Finding(
                    file="a.py",
                    line=1,
                    symbol="f",
                    rule="enrichment-rule",
                    message="enrichment: ok",
                    category="required",
                )
            ],
            10,
        ),
    )
    mocker.patch(
        "docvet.cli._run_freshness",
        return_value=(
            [
                Finding(
                    file="a.py",
                    line=2,
                    symbol="f",
                    rule="freshness-rule",
                    message="freshness: ok",
                    category="required",
                )
            ],
            10,
        ),
    )
    mocker.patch(
        "docvet.cli._run_coverage",
        return_value=(
            [
                Finding(
                    file="a.py",
                    line=3,
                    symbol="f",
                    rule="coverage-rule",
                    message="coverage: ok",
                    category="required",
                )
            ],
            5,
        ),
    )
    mocker.patch(
        "docvet.cli._run_griffe",
        return_value=(
            [
                Finding(
                    file="a.py",
                    line=4,
                    symbol="f",
                    rule="griffe-rule",
                    message="griffe: ok",
                    category="required",
                )
            ],
            10,
        ),
    )
    result = runner.invoke(app, ["check"])
    output = result.output
    assert output.index("enrichment:") < output.index("freshness:")
    assert output.index("freshness:") < output.index("coverage:")
    assert output.index("coverage:") < output.index("griffe:")


def test_enrichment_when_invoked_exits_successfully():
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 0


def test_freshness_when_invoked_exits_successfully():
    result = runner.invoke(app, ["freshness"])
    assert result.exit_code == 0


def test_freshness_when_invoked_with_mode_drift_exits_successfully():
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 0


def test_coverage_when_invoked_exits_successfully():
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 0


def test_griffe_when_invoked_exits_successfully():
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Discovery flag parsing
# ---------------------------------------------------------------------------


def test_check_when_invoked_with_staged_exits_successfully():
    result = runner.invoke(app, ["check", "--staged"])
    assert result.exit_code == 0


def test_check_when_invoked_with_all_exits_successfully():
    result = runner.invoke(app, ["check", "--all"])
    assert result.exit_code == 0


def test_check_when_invoked_with_single_file_exits_successfully():
    result = runner.invoke(app, ["check", "--files", "foo.py"])
    assert result.exit_code == 0


def test_check_when_invoked_with_multiple_files_exits_successfully():
    result = runner.invoke(app, ["check", "--files", "foo.py", "--files", "bar.py"])
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Mutual exclusivity
# ---------------------------------------------------------------------------


def test_check_when_invoked_with_staged_and_all_fails_with_error():
    result = runner.invoke(app, ["check", "--staged", "--all"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_check_when_invoked_with_staged_and_files_fails_with_error():
    result = runner.invoke(app, ["check", "--staged", "--files", "f.py"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_check_when_invoked_with_all_and_files_fails_with_error():
    result = runner.invoke(app, ["check", "--all", "--files", "f.py"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_check_when_invoked_with_all_three_flags_fails_with_error():
    result = runner.invoke(app, ["check", "--staged", "--all", "--files", "f.py"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_enrichment_when_invoked_with_staged_and_all_fails_with_error():
    result = runner.invoke(app, ["enrichment", "--staged", "--all"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_freshness_when_invoked_with_staged_and_all_fails_with_error():
    result = runner.invoke(app, ["freshness", "--staged", "--all"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_coverage_when_invoked_with_staged_and_all_fails_with_error():
    result = runner.invoke(app, ["coverage", "--staged", "--all"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_griffe_when_invoked_with_staged_and_all_fails_with_error():
    result = runner.invoke(app, ["griffe", "--staged", "--all"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


# ---------------------------------------------------------------------------
# Global options
# ---------------------------------------------------------------------------


def test_check_when_invoked_with_verbose_prints_verbose_header():
    result = runner.invoke(app, ["--verbose", "check"])
    assert result.exit_code == 0
    assert "Checking" in result.output


def test_check_when_invoked_with_format_markdown_exits_successfully():
    result = runner.invoke(app, ["--format", "markdown", "check"])
    assert result.exit_code == 0


def test_check_when_invoked_with_output_flag_exits_successfully():
    result = runner.invoke(app, ["--output", "report.md", "check"])
    assert result.exit_code == 0


def test_app_when_invoked_with_format_invalid_fails():
    result = runner.invoke(app, ["--format", "invalid", "check"])
    assert result.exit_code != 0


def test_app_when_invoked_with_format_uppercase_fails():
    result = runner.invoke(app, ["--format", "TERMINAL", "check"])
    assert result.exit_code != 0


def test_help_when_invoked_shows_config_flag():
    result = runner.invoke(app, ["--help"])
    assert "--config" in _strip_ansi(result.output)


def test_check_when_invoked_with_config_flag_exits_successfully(tmp_path, mocker):
    p = tmp_path / "pyproject.toml"
    p.write_text("")
    mocker.patch("docvet.cli.load_config", wraps=load_config)
    result = runner.invoke(app, ["--config", str(p), "check"])
    assert result.exit_code == 0


def test_check_when_invoked_with_config_nonexistent_path_exits_with_error(mocker):
    mocker.patch(
        "docvet.cli.load_config",
        side_effect=FileNotFoundError("/nonexistent/pyproject.toml"),
    )
    result = runner.invoke(app, ["--config", "/nonexistent/pyproject.toml", "check"])
    assert result.exit_code != 0
    assert "Config file not found" in result.output


# ---------------------------------------------------------------------------
# Default discovery mode
# ---------------------------------------------------------------------------


def test_check_when_invoked_with_no_flags_uses_diff_mode():
    # Negative assertion: placeholder until real discovery produces positive
    # evidence of DIFF mode. Verifies no other mode keywords leak into output.
    result = runner.invoke(app, ["check"])
    non_summary = _non_timing_lines(result.output)
    output = "\n".join(line.lower() for line in non_summary)
    assert "staged" not in output
    assert "all" not in output


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def test_app_entry_point_is_importable_and_callable():
    from docvet.cli import app as entry_app

    assert callable(entry_app)


# ---------------------------------------------------------------------------
# Wiring: config loading & discovery
# ---------------------------------------------------------------------------


def test_check_when_discovery_returns_empty_exits_zero_with_message(mocker):
    mocker.patch("docvet.cli.discover_files", return_value=[])
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0
    assert "No Python files to check." in result.output


def test_enrichment_when_discovery_returns_empty_exits_zero_with_message(mocker):
    mocker.patch("docvet.cli.discover_files", return_value=[])
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 0
    assert "No Python files to check." in result.output


def test_check_when_verbose_and_files_found_shows_file_count(mocker):
    mocker.patch(
        "docvet.cli.discover_files",
        return_value=[Path("/a.py"), Path("/b.py"), Path("/c.py")],
    )
    result = runner.invoke(app, ["--verbose", "check"])
    assert result.exit_code == 0
    assert "Found 3 file(s) to check" in result.output


def test_check_when_not_verbose_does_not_show_file_count():
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0
    assert "Found" not in result.output


def test_check_when_config_file_not_found_exits_with_error(mocker):
    mocker.patch("docvet.cli.load_config", side_effect=FileNotFoundError("bad.toml"))
    result = runner.invoke(app, ["check"])
    assert result.exit_code != 0
    assert "Config file not found" in result.output


def test_check_when_invoked_calls_discover_files_with_diff_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.DIFF, files=(), errors=[])


def test_check_when_invoked_with_staged_calls_discover_with_staged_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check", "--staged"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.STAGED, files=(), errors=[]
    )


def test_check_when_invoked_with_all_calls_discover_with_all_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check", "--all"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.ALL, files=(), errors=[])


def test_check_when_invoked_with_files_calls_discover_with_files_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check", "--files", "foo.py"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.FILES, files=[Path("foo.py")], errors=[]
    )


def test_check_when_invoked_passes_config_to_run_stubs(mocker):
    fake_config = DocvetConfig()
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    fake_files = [Path("/fake/file.py")]
    mocker.patch("docvet.cli.discover_files", return_value=fake_files)
    mock_enrichment = mocker.patch("docvet.cli._run_enrichment", return_value=([], 0))
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    mock_coverage = mocker.patch("docvet.cli._run_coverage", return_value=([], 0))
    mock_griffe = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    runner.invoke(app, ["check"])
    mock_enrichment.assert_called_once_with(
        fake_files, fake_config, show_progress=False, cache=mocker.ANY
    )
    mock_freshness.assert_called_once_with(
        fake_files,
        fake_config,
        discovery_mode=DiscoveryMode.DIFF,
        show_progress=False,
        cache=mocker.ANY,
    )
    mock_coverage.assert_called_once_with(fake_files, fake_config)
    mock_griffe.assert_called_once_with(fake_files, fake_config, cache=mocker.ANY)


def test_check_when_discovery_returns_empty_does_not_call_stubs(mocker):
    mocker.patch("docvet.cli.discover_files", return_value=[])
    mock_enrichment = mocker.patch("docvet.cli._run_enrichment", return_value=([], 0))
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    mock_coverage = mocker.patch("docvet.cli._run_coverage", return_value=([], 0))
    mock_griffe = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    runner.invoke(app, ["check"])
    mock_enrichment.assert_not_called()
    mock_freshness.assert_not_called()
    mock_coverage.assert_not_called()
    mock_griffe.assert_not_called()


def test_check_when_invoked_with_multiple_files_converts_all_paths(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check", "--files", "foo.py", "--files", "bar.py"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.FILES, files=[Path("foo.py"), Path("bar.py")], errors=[]
    )


def test_freshness_when_invoked_with_drift_passes_freshness_mode(mocker):
    mocker.patch("docvet.cli.discover_files", return_value=[Path("/fake/file.py")])
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    runner.invoke(app, ["freshness", "--mode", "drift"])
    mock_freshness.assert_called_once_with(
        ANY,
        ANY,
        freshness_mode=FreshnessMode.DRIFT,
        discovery_mode=DiscoveryMode.DIFF,
        show_progress=False,
        cache=mocker.ANY,
    )


def test_coverage_when_invoked_calls_discover_and_run_coverage(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    mock_run = mocker.patch("docvet.cli._run_coverage", return_value=([], 0))
    runner.invoke(app, ["coverage"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.DIFF, files=(), errors=[])
    mock_run.assert_called_once_with([Path("/fake/file.py")], ANY)


def test_coverage_when_invoked_with_all_calls_discover_with_all_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["coverage", "--all"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.ALL, files=(), errors=[])


def test_coverage_when_invoked_with_staged_calls_discover_with_staged_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["coverage", "--staged"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.STAGED, files=(), errors=[]
    )


def test_griffe_when_invoked_calls_discover_and_run_griffe(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    mock_run = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    runner.invoke(app, ["griffe"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.DIFF, files=(), errors=[])
    mock_run.assert_called_once_with([Path("/fake/file.py")], ANY, cache=mocker.ANY)


def test_griffe_subcommand_sphinx_mode_skips_with_message(mocker):
    mocker.patch(
        "docvet.cli.load_config",
        return_value=DocvetConfig(docstring_style="sphinx"),
    )
    mock_run = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    assert "incompatible with sphinx" in result.output
    mock_run.assert_not_called()


def test_check_command_sphinx_mode_skips_griffe(mocker):
    mocker.patch(
        "docvet.cli.load_config",
        return_value=DocvetConfig(docstring_style="sphinx"),
    )
    mock_run = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0
    mock_run.assert_not_called()


def test_check_command_google_mode_runs_griffe(mocker):
    mocker.patch(
        "docvet.cli.load_config",
        return_value=DocvetConfig(),
    )
    mock_run = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    runner.invoke(app, ["check"])
    mock_run.assert_called_once()


def test_enrichment_when_invoked_with_staged_calls_discover_with_staged_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["enrichment", "--staged"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.STAGED, files=(), errors=[]
    )


def test_freshness_when_verbose_and_files_found_shows_file_count(mocker):
    mocker.patch(
        "docvet.cli.discover_files",
        return_value=[Path("/a.py"), Path("/b.py")],
    )
    result = runner.invoke(app, ["--verbose", "freshness"])
    assert result.exit_code == 0
    assert "Found 2 file(s) to check" in result.output


def test_check_when_invoked_calls_load_config_once(mocker):
    mock_load = mocker.patch("docvet.cli.load_config", return_value=DocvetConfig())
    runner.invoke(app, ["check"])
    assert mock_load.call_count == 1


# ---------------------------------------------------------------------------
# _run_enrichment behavior tests
# ---------------------------------------------------------------------------


def test_run_enrichment_when_file_has_findings_prints_formatted_output(mocker):
    mocker.patch("docvet.cli._run_enrichment", side_effect=_run_enrichment)
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="do_stuff",
            rule="missing-raises",
            message="Missing Raises: ValueError",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_enrichment", return_value=findings)
    mocker.patch.object(Path, "read_bytes", return_value=b"def do_stuff(): pass\n")
    mocker.patch("docvet.cli.discover_files", return_value=[Path("src/app.py")])
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 0
    assert "src/app.py:10: missing-raises Missing Raises: ValueError" in result.output


def test_run_enrichment_when_no_findings_produces_no_output(mocker):
    mocker.patch("docvet.cli._run_enrichment", side_effect=_run_enrichment)
    mocker.patch("docvet.cli.check_enrichment", return_value=[])
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 0
    assert _non_timing_lines(result.output) == []


def test_run_enrichment_when_syntax_error_skips_file_with_warning(mocker):
    mocker.patch("docvet.cli._run_enrichment", side_effect=_run_enrichment)
    mocker.patch.object(Path, "read_bytes", return_value=b"def bad(:\n")
    mock_check = mocker.patch("docvet.cli.check_enrichment", return_value=[])
    mocker.patch("docvet.cli.ast.parse", side_effect=SyntaxError("invalid syntax"))
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 1
    # Warning is emitted with err=True; consider both stdout and stderr.
    output = result.output + getattr(result, "stderr", "")
    assert "error:" in output
    assert ": parse:" in output
    mock_check.assert_not_called()


def test_run_enrichment_when_multiple_files_processes_all(mocker):
    mocker.patch("docvet.cli._run_enrichment", side_effect=_run_enrichment)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mock_check = mocker.patch("docvet.cli.check_enrichment", return_value=[])
    files = [Path("/a.py"), Path("/b.py"), Path("/c.py")]
    mocker.patch("docvet.cli.discover_files", return_value=files)
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 0
    assert mock_check.call_count == 3


def test_run_enrichment_passes_config_enrichment_and_str_file_path(mocker):
    mocker.patch("docvet.cli._run_enrichment", side_effect=_run_enrichment)
    fake_config = DocvetConfig()
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mock_check = mocker.patch("docvet.cli.check_enrichment", return_value=[])
    file_path = Path("/fake/file.py")
    mocker.patch("docvet.cli.discover_files", return_value=[file_path])
    result = runner.invoke(app, ["enrichment"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(
        "x = 1\n",
        ANY,
        fake_config.enrichment,
        str(file_path),
        style=fake_config.docstring_style,
    )


# ---------------------------------------------------------------------------
# _run_freshness behavior tests
# ---------------------------------------------------------------------------


def test_run_freshness_when_file_has_findings_prints_formatted_output(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="do_stuff",
            rule="stale-docstring",
            message="Docstring may be stale: body changed",
            category="recommended",
        ),
    ]
    mocker.patch("docvet.cli.check_freshness_diff", return_value=findings)
    mocker.patch("docvet.cli.subprocess.run")
    mocker.patch.object(Path, "read_bytes", return_value=b"def do_stuff(): pass\n")
    mocker.patch("docvet.cli.discover_files", return_value=[Path("src/app.py")])
    result = runner.invoke(app, ["freshness"])
    assert result.exit_code == 0
    assert (
        "src/app.py:10: stale-docstring Docstring may be stale: body changed"
        in result.output
    )


def test_run_freshness_when_no_findings_produces_no_output(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch("docvet.cli.check_freshness_diff", return_value=[])
    mocker.patch("docvet.cli.subprocess.run")
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    result = runner.invoke(app, ["freshness"])
    assert result.exit_code == 0
    assert _non_timing_lines(result.output) == []


def test_run_freshness_when_syntax_error_skips_file_with_warning(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch.object(Path, "read_bytes", return_value=b"def bad(:\n")
    mock_check = mocker.patch("docvet.cli.check_freshness_diff", return_value=[])
    mocker.patch("docvet.cli.ast.parse", side_effect=SyntaxError("invalid syntax"))
    result = runner.invoke(app, ["freshness"])
    assert result.exit_code == 1
    output = result.output + getattr(result, "stderr", "")
    assert "error:" in output
    assert ": parse:" in output
    mock_check.assert_not_called()


def test_run_freshness_when_multiple_files_processes_all(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mocker.patch("docvet.cli.subprocess.run")
    mock_check = mocker.patch("docvet.cli.check_freshness_diff", return_value=[])
    files = [Path("/a.py"), Path("/b.py"), Path("/c.py")]
    mocker.patch("docvet.cli.discover_files", return_value=files)
    result = runner.invoke(app, ["freshness"])
    assert result.exit_code == 0
    assert mock_check.call_count == 3


def test_run_freshness_passes_file_path_diff_output_and_tree(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "diff --git a/f.py b/f.py\n"
    mock_check = mocker.patch("docvet.cli.check_freshness_diff", return_value=[])
    file_path = Path("/fake/file.py")
    mocker.patch("docvet.cli.discover_files", return_value=[file_path])
    result = runner.invoke(app, ["freshness"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(
        str(file_path), "diff --git a/f.py b/f.py\n", ANY
    )


# ---------------------------------------------------------------------------
# _run_freshness drift mode behavior tests
# ---------------------------------------------------------------------------


def test_run_freshness_drift_calls_check_freshness_drift_per_file(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mock_blame = mocker.patch("docvet.cli._get_git_blame", return_value="blame data")
    mock_check = mocker.patch("docvet.cli.check_freshness_drift", return_value=[])
    mock_diff_check = mocker.patch("docvet.cli.check_freshness_diff", return_value=[])
    file_path = Path("/fake/file.py")
    mocker.patch("docvet.cli.discover_files", return_value=[file_path])
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 0
    mock_blame.assert_called_once_with(file_path, ANY)
    mock_check.assert_called_once_with(str(file_path), "blame data", ANY, ANY)
    mock_diff_check.assert_not_called()


def test_run_freshness_drift_prints_findings_in_correct_format(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="do_stuff",
            rule="stale-drift",
            message="Function 'do_stuff' code modified 2025-12-14, "
            "docstring last modified 2025-10-02 (73 days drift)",
            category="recommended",
        ),
    ]
    mocker.patch("docvet.cli.check_freshness_drift", return_value=findings)
    mocker.patch("docvet.cli._get_git_blame", return_value="blame data")
    mocker.patch.object(Path, "read_bytes", return_value=b"def do_stuff(): pass\n")
    mocker.patch("docvet.cli.discover_files", return_value=[Path("src/app.py")])
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 0
    assert "src/app.py:10: stale-drift" in result.output
    assert "73 days drift" in result.output


def test_run_freshness_drift_no_findings_produces_no_output(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch("docvet.cli.check_freshness_drift", return_value=[])
    mocker.patch("docvet.cli._get_git_blame", return_value="blame data")
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 0
    assert _non_timing_lines(result.output) == []


def test_run_freshness_drift_passes_config_freshness_to_check(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    from docvet.config import FreshnessConfig

    fake_config = DocvetConfig(
        freshness=FreshnessConfig(drift_threshold=15, age_threshold=45)
    )
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mocker.patch("docvet.cli._get_git_blame", return_value="blame data")
    mock_check = mocker.patch("docvet.cli.check_freshness_drift", return_value=[])
    file_path = Path("/fake/file.py")
    mocker.patch("docvet.cli.discover_files", return_value=[file_path])
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(
        str(file_path), "blame data", ANY, fake_config.freshness
    )


def test_run_freshness_drift_handles_syntax_error_with_warning(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch.object(Path, "read_bytes", return_value=b"def bad(:\n")
    mock_check = mocker.patch("docvet.cli.check_freshness_drift", return_value=[])
    mocker.patch("docvet.cli.ast.parse", side_effect=SyntaxError("invalid syntax"))
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 1
    output = result.output + getattr(result, "stderr", "")
    assert "error:" in output
    assert ": parse:" in output
    mock_check.assert_not_called()


def test_run_freshness_drift_processes_multiple_files(mocker):
    mocker.patch("docvet.cli._run_freshness", side_effect=_run_freshness)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    mocker.patch(
        "docvet.cli._get_git_blame",
        side_effect=lambda fp, _root: f"blame-{fp.stem}",
    )
    mock_check = mocker.patch("docvet.cli.check_freshness_drift", return_value=[])
    files = [Path("/a.py"), Path("/b.py"), Path("/c.py")]
    mocker.patch("docvet.cli.discover_files", return_value=files)
    result = runner.invoke(app, ["freshness", "--mode", "drift"])
    assert result.exit_code == 0
    assert mock_check.call_count == 3
    for file_path in files:
        mock_check.assert_any_call(str(file_path), f"blame-{file_path.stem}", ANY, ANY)


# ---------------------------------------------------------------------------
# _get_git_diff tests
# ---------------------------------------------------------------------------


def test_get_git_diff_when_diff_mode_runs_git_diff(mocker):
    from docvet.cli import _get_git_diff

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "diff output"
    result = _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.DIFF)
    assert result == "diff output"
    mock_subprocess.assert_called_once_with(
        ["git", "diff", "--", str(Path("/f.py"))],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path("/project"),
        env=_git_env_without_overrides(),
        encoding="utf-8",
        errors="replace",
    )


def test_get_git_diff_when_files_mode_runs_git_diff(mocker):
    from docvet.cli import _get_git_diff

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "diff output"
    result = _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.FILES)
    assert result == "diff output"
    mock_subprocess.assert_called_once_with(
        ["git", "diff", "--", str(Path("/f.py"))],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path("/project"),
        env=_git_env_without_overrides(),
        encoding="utf-8",
        errors="replace",
    )


def test_get_git_diff_when_staged_mode_runs_git_diff_cached(mocker):
    from docvet.cli import _get_git_diff

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "cached diff"
    result = _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.STAGED)
    assert result == "cached diff"
    mock_subprocess.assert_called_once_with(
        ["git", "diff", "--cached", "--", str(Path("/f.py"))],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path("/project"),
        env=_git_env_without_overrides(),
        encoding="utf-8",
        errors="replace",
    )


def test_get_git_diff_when_all_mode_runs_git_diff_head(mocker):
    from docvet.cli import _get_git_diff

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "head diff"
    result = _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.ALL)
    assert result == "head diff"
    mock_subprocess.assert_called_once_with(
        ["git", "diff", "HEAD", "--", str(Path("/f.py"))],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path("/project"),
        env=_git_env_without_overrides(),
        encoding="utf-8",
        errors="replace",
    )


def test_get_git_diff_when_git_fails_returns_empty_string(mocker):
    from docvet.cli import _get_git_diff

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 128
    mock_subprocess.return_value.stdout = ""
    result = _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.DIFF)
    assert result == ""


# ---------------------------------------------------------------------------
# _get_git_blame tests
# ---------------------------------------------------------------------------


def test_get_git_blame_runs_correct_command(mocker):
    from docvet.cli import _get_git_blame

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "blame output"
    result = _get_git_blame(Path("/f.py"), Path("/project"))
    assert result == "blame output"
    mock_subprocess.assert_called_once_with(
        ["git", "blame", "--line-porcelain", "--", str(Path("/f.py"))],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path("/project"),
        env=_git_env_without_overrides(),
        encoding="utf-8",
        errors="replace",
    )


def test_get_git_diff_strips_inherited_git_dir(mocker, monkeypatch):
    """An inherited GIT_DIR never reaches the git child process."""
    from docvet.cli import _get_git_diff

    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git/worktrees/wt")
    monkeypatch.setenv("GIT_WORK_TREE", "/elsewhere")
    monkeypatch.setenv("GIT_COMMON_DIR", "/elsewhere/.git")
    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = ""

    _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.DIFF)

    env = mock_subprocess.call_args.kwargs["env"]
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_COMMON_DIR" not in env


def test_get_git_diff_preserves_inherited_git_index_file(mocker, monkeypatch):
    """A hook-supplied GIT_INDEX_FILE reaches git for staged diffs.

    During a partial commit git points the hook at a temporary
    ``next-index`` holding exactly the tree being committed. Dropping it
    would make ``--staged`` diff the real index instead.
    """
    from docvet.cli import _get_git_diff

    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git/worktrees/wt")
    monkeypatch.setenv("GIT_INDEX_FILE", "/elsewhere/.git/next-index-4242.lock")
    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = ""

    _get_git_diff(Path("/f.py"), Path("/project"), DiscoveryMode.STAGED)

    env = mock_subprocess.call_args.kwargs["env"]
    assert env["GIT_INDEX_FILE"] == "/elsewhere/.git/next-index-4242.lock"
    assert "GIT_DIR" not in env


def test_get_git_blame_strips_inherited_git_dir(mocker, monkeypatch):
    """Run git blame without an inherited GIT_DIR redirecting it."""
    from docvet.cli import _get_git_blame

    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git/worktrees/wt")
    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = ""

    _get_git_blame(Path("/f.py"), Path("/project"))

    assert "GIT_DIR" not in mock_subprocess.call_args.kwargs["env"]


def test_get_git_blame_returns_stdout_on_success(mocker):
    from docvet.cli import _get_git_blame

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 0
    mock_subprocess.return_value.stdout = "porcelain blame data\n"
    result = _get_git_blame(Path("/f.py"), Path("/project"))
    assert result == "porcelain blame data\n"


def test_get_git_blame_returns_empty_on_failure(mocker):
    from docvet.cli import _get_git_blame

    mock_subprocess = mocker.patch("docvet.cli.subprocess.run")
    mock_subprocess.return_value.returncode = 128
    mock_subprocess.return_value.stdout = ""
    result = _get_git_blame(Path("/f.py"), Path("/project"))
    assert result == ""


def test_freshness_subcommand_passes_discovery_mode_to_run_freshness(mocker):
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    runner.invoke(app, ["freshness", "--staged"])
    mock_freshness.assert_called_once_with(
        ANY,
        ANY,
        freshness_mode=FreshnessMode.DIFF,
        discovery_mode=DiscoveryMode.STAGED,
        show_progress=False,
        cache=mocker.ANY,
    )


def test_check_subcommand_passes_discovery_mode_to_run_freshness(mocker):
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    runner.invoke(app, ["check", "--all"])
    mock_freshness.assert_called_once_with(
        ANY,
        ANY,
        discovery_mode=DiscoveryMode.ALL,
        show_progress=False,
        cache=mocker.ANY,
    )


def test_check_subcommand_passes_show_progress_true_when_tty(mocker):
    mock_sys = mocker.patch("docvet.cli.sys")
    mock_sys.stderr.isatty.return_value = True
    mock_sys.stdout.isatty.return_value = True
    mock_enrichment = mocker.patch("docvet.cli._run_enrichment", return_value=([], 0))
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    runner.invoke(app, ["check"])
    mock_enrichment.assert_called_once_with(
        ANY, ANY, show_progress=True, cache=mocker.ANY
    )
    mock_freshness.assert_called_once_with(
        ANY,
        ANY,
        discovery_mode=DiscoveryMode.DIFF,
        show_progress=True,
        cache=mocker.ANY,
    )


def test_enrichment_subcommand_passes_show_progress_true_when_tty(mocker):
    mock_sys = mocker.patch("docvet.cli.sys")
    mock_sys.stderr.isatty.return_value = True
    mock_sys.stdout.isatty.return_value = True
    mock_enrichment = mocker.patch("docvet.cli._run_enrichment", return_value=([], 0))
    runner.invoke(app, ["enrichment"])
    mock_enrichment.assert_called_once_with(
        ANY, ANY, show_progress=True, cache=mocker.ANY
    )


def test_freshness_subcommand_passes_show_progress_true_when_tty(mocker):
    mock_sys = mocker.patch("docvet.cli.sys")
    mock_sys.stderr.isatty.return_value = True
    mock_sys.stdout.isatty.return_value = True
    mock_freshness = mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
    runner.invoke(app, ["freshness"])
    mock_freshness.assert_called_once_with(
        ANY,
        ANY,
        freshness_mode=FreshnessMode.DIFF,
        discovery_mode=DiscoveryMode.DIFF,
        show_progress=True,
        cache=mocker.ANY,
    )


# ---------------------------------------------------------------------------
# _run_coverage behavior tests
# ---------------------------------------------------------------------------


def test_run_coverage_when_files_have_missing_init_prints_formatted_output(mocker):
    mocker.patch("docvet.cli._run_coverage", side_effect=_run_coverage)
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/pkg/sub/module.py",
            line=1,
            symbol="pkg.sub",
            rule="missing-init",
            message="Directory 'pkg/sub' lacks __init__.py (1 file affected)",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_coverage", return_value=findings)
    mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("src/pkg/sub/module.py")]
    )
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 0
    assert "src/pkg/sub/module.py:1: missing-init" in result.output
    assert "Directory 'pkg/sub' lacks __init__.py (1 file affected)" in result.output


def test_run_coverage_when_no_findings_produces_no_output(mocker):
    mocker.patch("docvet.cli._run_coverage", side_effect=_run_coverage)
    mocker.patch("docvet.cli.check_coverage", return_value=[])
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 0
    assert _non_timing_lines(result.output) == []


def test_run_coverage_passes_correct_src_root_path(mocker):
    mocker.patch("docvet.cli._run_coverage", side_effect=_run_coverage)
    fake_config = DocvetConfig(src_root="src", project_root=Path("/project"))
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_coverage", return_value=[])
    mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/project/src/app.py")]
    )
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(Path("/project/src"), ANY)


def test_run_coverage_with_default_config_uses_project_root_as_src_root(mocker):
    mocker.patch("docvet.cli._run_coverage", side_effect=_run_coverage)
    fake_config = DocvetConfig(project_root=Path("/project"))
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_coverage", return_value=[])
    mocker.patch("docvet.cli.discover_files", return_value=[Path("/project/app.py")])
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(Path("/project/."), ANY)


def test_run_coverage_passes_discovered_files(mocker):
    mocker.patch("docvet.cli._run_coverage", side_effect=_run_coverage)
    files = [Path("/a.py"), Path("/b.py")]
    mocker.patch("docvet.cli.discover_files", return_value=files)
    mock_check = mocker.patch("docvet.cli.check_coverage", return_value=[])
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(ANY, files)


def test_check_command_includes_coverage_findings(mocker):
    mocker.patch("docvet.cli._run_coverage", side_effect=_run_coverage)
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/pkg/mod.py",
            line=1,
            symbol="pkg",
            rule="missing-init",
            message="Directory 'pkg' lacks __init__.py (1 file affected)",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_coverage", return_value=findings)
    mocker.patch("docvet.cli.discover_files", return_value=[Path("src/pkg/mod.py")])
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0
    assert "missing-init" in result.output


# ---------------------------------------------------------------------------
# _run_griffe behavior tests
# ---------------------------------------------------------------------------


def test_run_griffe_when_file_has_findings_prints_formatted_output(tmp_path, mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    from docvet.checks import Finding

    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    fake_config = DocvetConfig(project_root=tmp_path)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    findings = [
        Finding(
            file="src/app.py",
            line=15,
            symbol="do_stuff",
            rule="griffe-unknown-param",
            message="Function 'do_stuff' does not appear in the function signature",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_griffe_compat", return_value=findings)
    mocker.patch("docvet.cli.discover_files", return_value=[Path("src/app.py")])
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    assert (
        "src/app.py:15: griffe-unknown-param "
        "Function 'do_stuff' does not appear in the function signature"
    ) in result.output


def test_run_griffe_when_no_findings_produces_no_output(tmp_path, mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    fake_config = DocvetConfig(project_root=tmp_path)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    assert _non_timing_lines(result.output) == []


def test_run_griffe_passes_correct_src_root_path(tmp_path, mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    fake_config = DocvetConfig(src_root="src", project_root=tmp_path)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    mocker.patch("docvet.cli.discover_files", return_value=[src_dir / "app.py"])
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(src_dir, ANY, source_cache=mocker.ANY)


def test_run_griffe_with_default_config_uses_project_root_dot(tmp_path, mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    fake_config = DocvetConfig(project_root=tmp_path)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    mocker.patch("docvet.cli.discover_files", return_value=[tmp_path / "app.py"])
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(tmp_path / ".", ANY, source_cache=mocker.ANY)


def test_run_griffe_passes_discovered_files(tmp_path, mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    fake_config = DocvetConfig(project_root=tmp_path)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    files = [Path("/a.py"), Path("/b.py")]
    mocker.patch("docvet.cli.discover_files", return_value=files)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    mock_check.assert_called_once_with(ANY, files, source_cache=mocker.ANY)


def test_run_griffe_when_griffe_not_installed_skips_without_failing(mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert result.exit_code == 0
    assert "griffe: skipped (griffe not installed)" in output
    mock_check.assert_not_called()


def test_run_griffe_when_griffe_not_installed_and_verbose_emits_note(mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["--verbose", "griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert "griffe: skipped (griffe not installed)" in output
    mock_check.assert_not_called()


def test_run_griffe_when_griffe_not_installed_and_opted_out_warns_but_exits_zero(
    mocker,
):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    fake_config = DocvetConfig(fail_on=["griffe"], fail_on_unavailable=False)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert result.exit_code == 0
    assert "error:" not in output
    assert (
        "warning: griffe check was configured to gate the run but could not run"
        " (griffe not installed), so that gate never executed" in output
    )
    assert "remedy: pip install 'docvet[griffe]'" in output
    assert (
        "this did not fail the run because fail-on-unavailable is disabled"
        " for this run" in output
    )
    assert "--fail-on-unavailable" in output
    assert "this project" not in output
    mock_check.assert_not_called()


def test_run_griffe_when_griffe_not_installed_and_fail_on_errors_by_default(mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    fake_config = DocvetConfig(fail_on=["griffe"])
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert result.exit_code == 1
    assert (
        "error: griffe check was configured to gate the run but could not run"
        " (griffe not installed)" in output
    )
    assert "remedy: pip install 'docvet[griffe]'" in output
    assert "warning: griffe" not in output
    mock_check.assert_not_called()


def test_fail_on_unavailable_flag_overrides_an_opt_out_config(mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    fake_config = DocvetConfig(fail_on=["griffe"], fail_on_unavailable=False)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["--fail-on-unavailable", "griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert result.exit_code == 1
    assert (
        "error: griffe check was configured to gate the run but could not run" in output
    )
    assert "warning: griffe" not in output
    mock_check.assert_not_called()


def test_no_fail_on_unavailable_flag_overrides_the_default(mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    fake_config = DocvetConfig(fail_on=["griffe"])
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["--no-fail-on-unavailable", "griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert result.exit_code == 0
    assert "error:" not in output
    assert (
        "warning: griffe check was configured to gate the run but could not run"
        in output
    )
    mock_check.assert_not_called()


def test_run_griffe_when_src_root_not_exists_returns_silently(mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    fake_config = DocvetConfig(project_root=Path("/nonexistent"), src_root="nope")
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    mocker.patch("docvet.cli.discover_files", return_value=[Path("/fake.py")])
    result = runner.invoke(app, ["griffe"])
    assert result.exit_code == 0
    assert _non_timing_lines(result.output) == []
    mock_check.assert_not_called()


def test_check_command_includes_griffe_findings(tmp_path, mocker):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    from docvet.checks import Finding

    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    fake_config = DocvetConfig(project_root=tmp_path)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    findings = [
        Finding(
            file="src/mod.py",
            line=5,
            symbol="func",
            rule="griffe-unknown-param",
            message="Function 'func' does not appear in the function signature",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_griffe_compat", return_value=findings)
    mocker.patch("docvet.cli.discover_files", return_value=[Path("src/mod.py")])
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0
    assert "griffe-unknown-param" in result.output


def test_check_runs_griffe_when_available(mocker):
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    mock_griffe = mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    runner.invoke(app, ["--verbose", "check"])
    mock_griffe.assert_called_once_with(ANY, ANY, cache=mocker.ANY)


def test_griffe_when_invoked_with_all_calls_discover_with_all_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["griffe", "--all"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.ALL, files=(), errors=[])


def test_griffe_when_invoked_with_staged_calls_discover_with_staged_mode(mocker):
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["griffe", "--staged"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.STAGED, files=(), errors=[]
    )


def test_run_griffe_when_griffe_not_installed_fail_on_takes_priority_over_verbose(
    mocker,
):
    mocker.patch("docvet.cli._run_griffe", side_effect=_run_griffe)
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    fake_config = DocvetConfig(fail_on=["griffe"], fail_on_unavailable=True)
    mocker.patch("docvet.cli.load_config", return_value=fake_config)
    mock_check = mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    result = runner.invoke(app, ["--verbose", "griffe"])
    output = result.output + getattr(result, "stderr", "")
    assert (
        "error: griffe check was configured to gate the run but could not run" in output
    )
    assert "griffe: skipped (griffe not installed)" not in output
    mock_check.assert_not_called()


def _patch_check_run(mocker, tmp_path, *, fail_on_unavailable: bool | None = None):
    """Patch every check runner so ``check`` exercises only griffe.

    Args:
        mocker: pytest-mock fixture.
        tmp_path: Project root for the fake config.
        fail_on_unavailable: Value for ``fail-on-unavailable``, or
            *None* to leave :class:`DocvetConfig`'s own default in
            place so the caller exercises the real default rather than
            a restatement of it.
    """
    overrides: dict[str, Any] = (
        {}
        if fail_on_unavailable is None
        else {"fail_on_unavailable": fail_on_unavailable}
    )
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    mocker.patch("docvet.cli._freshness_unavailability", return_value=None)
    mocker.patch(
        "docvet.cli.load_config",
        return_value=DocvetConfig(
            fail_on=["griffe"],
            project_root=tmp_path,
            **overrides,
        ),
    )
    mocker.patch("docvet.cli.discover_files", return_value=[])
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/fake.py")])
    mocker.patch("docvet.cli._run_presence", return_value=([], PresenceStats(1, 1)))
    for runner_name in ("_run_enrichment", "_run_freshness", "_run_coverage"):
        mocker.patch(f"docvet.cli.{runner_name}", return_value=([], 0))


def test_check_reports_unavailable_status_in_json_by_default(tmp_path, mocker):
    _patch_check_run(mocker, tmp_path)
    result = runner.invoke(app, ["--format", "json", "check", "--all"])
    assert result.exit_code == 1
    run = json.loads(result.stdout)["run"]
    assert run["status"] == RUN_STATUS_UNAVAILABLE
    assert run["exit_code"] == 1
    assert run["unavailable_checks"][0]["check"] == "griffe"
    assert run["unavailable_checks"][0]["blocking"] is True
    assert run["unavailable_checks"][0]["configured_gate"] is True


def test_check_reports_passed_status_in_json_when_opted_out(tmp_path, mocker):
    _patch_check_run(mocker, tmp_path, fail_on_unavailable=False)
    result = runner.invoke(app, ["--format", "json", "check", "--all"])
    assert result.exit_code == 0
    run = json.loads(result.stdout)["run"]
    assert run["status"] == RUN_STATUS_PASSED
    assert run["exit_code"] == 0
    assert run["unavailable_checks"][0]["check"] == "griffe"
    assert run["unavailable_checks"][0]["blocking"] is False
    assert run["unavailable_checks"][0]["configured_gate"] is True


# ---------------------------------------------------------------------------
# Direct-call tests: _run_enrichment returns list[Finding]
# ---------------------------------------------------------------------------


def test_run_enrichment_direct_returns_list_of_findings(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="do_stuff",
            rule="missing-raises",
            message="Missing Raises: ValueError",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_enrichment", return_value=findings)
    mocker.patch.object(Path, "read_bytes", return_value=b"def do_stuff(): pass\n")
    result, count = _run_enrichment([Path("src/app.py")], DocvetConfig())
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].file == "src/app.py"
    assert result[0].line == 10
    assert result[0].symbol == "do_stuff"
    assert result[0].rule == "missing-raises"
    assert result[0].message == "Missing Raises: ValueError"
    assert result[0].category == "required"
    assert count > 0


def test_run_enrichment_direct_empty_findings_returns_empty_list(mocker):
    mocker.patch("docvet.cli.check_enrichment", return_value=[])
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    result, count = _run_enrichment([Path("src/app.py")], DocvetConfig())
    assert result == []
    assert count > 0


def test_run_enrichment_direct_syntax_error_skips_file(mocker):
    mocker.patch.object(Path, "read_bytes", return_value=b"def bad(:\n")
    mocker.patch("docvet.cli.ast.parse", side_effect=SyntaxError("invalid syntax"))
    mock_check = mocker.patch("docvet.cli.check_enrichment", return_value=[])
    result, count = _run_enrichment([Path("src/bad.py")], DocvetConfig())
    assert result == []
    assert count == 0
    mock_check.assert_not_called()


def test_run_enrichment_direct_multiple_files_accumulates_findings(mocker):
    from docvet.checks import Finding

    call_count = 0

    def _fake_check(source, tree, enrichment_config, file_path, *, style="google"):
        nonlocal call_count
        call_count += 1
        return [
            Finding(
                file=file_path,
                line=call_count,
                symbol="func",
                rule="test-rule",
                message=f"finding {call_count}",
                category="required",
            )
        ]

    mocker.patch("docvet.cli.check_enrichment", side_effect=_fake_check)
    mocker.patch.object(Path, "read_bytes", return_value=b"x = 1\n")
    result, count = _run_enrichment(
        [Path("a.py"), Path("b.py"), Path("c.py")], DocvetConfig()
    )
    assert len(result) == 3
    assert result[0].file == "a.py"
    assert result[1].file == "b.py"
    assert result[2].file == "c.py"
    assert count > 0


# ---------------------------------------------------------------------------
# Direct-call tests: _run_freshness returns list[Finding]
# ---------------------------------------------------------------------------


def test_run_freshness_diff_direct_returns_list_of_findings(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="do_stuff",
            rule="stale-docstring",
            message="Docstring may be stale: body changed",
            category="recommended",
        ),
    ]
    mocker.patch("docvet.cli.check_freshness_diff", return_value=findings)
    mocker.patch("docvet.cli.subprocess.run")
    mocker.patch.object(Path, "read_bytes", return_value=b"def do_stuff(): pass\n")
    result, count = _run_freshness([Path("src/app.py")], DocvetConfig())
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].rule == "stale-docstring"
    assert result[0].file == "src/app.py"
    assert result[0].line == 10
    assert result[0].symbol == "do_stuff"
    assert result[0].message == "Docstring may be stale: body changed"
    assert result[0].category == "recommended"
    assert count > 0


def test_run_freshness_drift_direct_returns_list_of_findings(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="do_stuff",
            rule="stale-drift",
            message="73 days drift",
            category="recommended",
        ),
    ]
    mocker.patch("docvet.cli.check_freshness_drift", return_value=findings)
    mocker.patch("docvet.cli._get_git_blame", return_value="blame data")
    mocker.patch.object(Path, "read_bytes", return_value=b"def do_stuff(): pass\n")
    result, count = _run_freshness(
        [Path("src/app.py")], DocvetConfig(), freshness_mode=FreshnessMode.DRIFT
    )
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].file == "src/app.py"
    assert result[0].line == 10
    assert result[0].symbol == "do_stuff"
    assert result[0].rule == "stale-drift"
    assert result[0].message == "73 days drift"
    assert result[0].category == "recommended"
    assert count > 0


def test_run_freshness_drift_direct_mixed_files_skips_syntax_errors(mocker):
    from docvet.checks import Finding

    good_findings = [
        Finding(
            file="good.py",
            line=5,
            symbol="func",
            rule="stale-drift",
            message="drift found",
            category="recommended",
        ),
    ]

    def _fake_read(self, encoding="utf-8"):
        if "bad" in str(self):
            return "def bad(:\n"
        return "def func(): pass\n"

    mocker.patch.object(Path, "read_bytes", lambda self: _fake_read(self).encode())
    mocker.patch("docvet.cli._get_git_blame", return_value="blame data")
    mocker.patch("docvet.cli.check_freshness_drift", return_value=good_findings)
    result, _count = _run_freshness(
        [Path("good.py"), Path("bad.py")],
        DocvetConfig(),
        freshness_mode=FreshnessMode.DRIFT,
    )
    assert len(result) == 1
    assert result[0].file == "good.py"


# ---------------------------------------------------------------------------
# Direct-call tests: _run_coverage returns list[Finding]
# ---------------------------------------------------------------------------


def test_run_coverage_direct_returns_list_of_findings(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/pkg/mod.py",
            line=1,
            symbol="pkg",
            rule="missing-init",
            message="Directory 'pkg' lacks __init__.py (1 file affected)",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_coverage", return_value=findings)
    result, pkg_count = _run_coverage([Path("src/pkg/mod.py")], DocvetConfig())
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].rule == "missing-init"
    assert result[0].file == "src/pkg/mod.py"
    assert result[0].line == 1
    assert result[0].symbol == "pkg"
    assert result[0].message == "Directory 'pkg' lacks __init__.py (1 file affected)"
    assert result[0].category == "required"
    assert pkg_count == 1


def test_run_coverage_direct_no_findings_returns_empty_list(mocker):
    mocker.patch("docvet.cli.check_coverage", return_value=[])
    result, pkg_count = _run_coverage([Path("src/app.py")], DocvetConfig())
    assert result == []
    assert pkg_count == 1


# ---------------------------------------------------------------------------
# Direct-call tests: _run_griffe returns list[Finding]
# ---------------------------------------------------------------------------


def test_run_griffe_direct_returns_list_of_findings(tmp_path, mocker):
    from docvet.checks import Finding

    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    findings = [
        Finding(
            file="src/app.py",
            line=15,
            symbol="do_stuff",
            rule="griffe-unknown-param",
            message="Function 'do_stuff' unknown param",
            category="required",
        ),
    ]
    mocker.patch("docvet.cli.check_griffe_compat", return_value=findings)
    config = DocvetConfig(project_root=tmp_path)
    result, file_count = _run_griffe([Path("src/app.py")], config)
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].rule == "griffe-unknown-param"
    assert result[0].file == "src/app.py"
    assert result[0].line == 15
    assert result[0].symbol == "do_stuff"
    assert result[0].message == "Function 'do_stuff' unknown param"
    assert result[0].category == "required"
    assert file_count == 1


def test_run_griffe_direct_griffe_not_installed_returns_empty_list(mocker):
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
    result, file_count = _run_griffe([Path("src/app.py")], DocvetConfig())
    assert result == []
    assert file_count == 0


def test_run_griffe_direct_src_root_not_exists_returns_empty_list(mocker):
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    config = DocvetConfig(project_root=Path("/nonexistent"), src_root="nope")
    result, file_count = _run_griffe([Path("src/app.py")], config)
    assert result == []
    assert file_count == 0


def test_run_griffe_direct_no_findings_returns_empty_list(tmp_path, mocker):
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    mocker.patch("docvet.cli.check_griffe_compat", return_value=[])
    config = DocvetConfig(project_root=tmp_path)
    result, file_count = _run_griffe([Path("src/app.py")], config)
    assert result == []
    assert file_count == 1


# ---------------------------------------------------------------------------
# _output_and_exit unit tests
# ---------------------------------------------------------------------------


class TestOutputAndExit:
    """Tests for the _output_and_exit helper function."""

    @pytest.fixture(autouse=True)
    def _mock_reporting(self, mocker):
        """Mock all reporting functions to isolate _output_and_exit logic."""
        self.mock_format_terminal = mocker.patch(
            "docvet.cli.format_terminal", return_value="terminal output\n"
        )
        self.mock_format_markdown = mocker.patch(
            "docvet.cli.format_markdown", return_value="| markdown output |\n"
        )
        self.mock_format_verbose_header = mocker.patch(
            "docvet.cli.format_verbose_header",
            return_value="Checking 1 files [enrichment]\n",
        )
        self.mock_format_json = mocker.patch(
            "docvet.cli.format_json", return_value='{"findings":[]}\n'
        )
        self.mock_write_report = mocker.patch("docvet.cli.write_report")
        self.passed_outcome = RunOutcome(0, RUN_STATUS_PASSED, "passed")
        self.mock_determine_run_outcome = mocker.patch(
            "docvet.cli.determine_run_outcome", return_value=self.passed_outcome
        )

    def _make_ctx(self, verbose=False, fmt=None, output=None):
        """Build a minimal typer.Context-like with obj dict."""
        ctx = MagicMock()
        ctx.obj = {
            "verbose": verbose,
            "format": fmt,
            "output": output,
        }
        return ctx

    def _call(self, ctx, findings_by_check, config, file_count, checks):
        """Call _output_and_exit and return the exit code."""
        from docvet.cli import _output_and_exit

        # Catch typer.Exit, not click.exceptions.Exit: typer vendors its own click
        # copy (typer._click), so the two are distinct classes as of typer 0.27.
        with pytest.raises(typer.Exit) as exc_info:
            _output_and_exit(ctx, findings_by_check, config, file_count, checks)
        return exc_info.value.exit_code

    def test_terminal_format_is_default_when_format_not_set(self, make_finding):
        finding = make_finding()
        ctx = self._make_ctx()
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        self.mock_format_terminal.assert_called_once_with([finding], no_color=ANY)
        self.mock_format_markdown.assert_not_called()

    def test_format_markdown_selects_format_markdown(self, make_finding):
        finding = make_finding()
        ctx = self._make_ctx(fmt="markdown")
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        self.mock_format_markdown.assert_called_once_with([finding])
        self.mock_format_terminal.assert_not_called()

    def test_output_writes_file_via_write_report(self, make_finding):
        finding = make_finding()
        ctx = self._make_ctx(output="report.md")
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        self.mock_write_report.assert_called_once_with(
            [finding], Path("report.md"), fmt="markdown"
        )
        self.mock_format_terminal.assert_not_called()
        self.mock_format_markdown.assert_not_called()

    def test_output_without_format_defaults_to_markdown_for_file(self, make_finding):
        finding = make_finding()
        ctx = self._make_ctx(output="report.md")
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        self.mock_write_report.assert_called_once_with(
            [finding], Path("report.md"), fmt="markdown"
        )

    def test_output_with_explicit_format_terminal_writes_terminal_to_file(
        self, make_finding
    ):
        finding = make_finding()
        ctx = self._make_ctx(fmt="terminal", output="report.md")
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        self.mock_write_report.assert_called_once_with(
            [finding], Path("report.md"), fmt="terminal"
        )

    def test_output_with_zero_findings_skips_write_report(self):
        ctx = self._make_ctx(output="report.md")
        self._call(ctx, {"enrichment": []}, DocvetConfig(), 1, ["enrichment"])
        self.mock_write_report.assert_not_called()

    def test_output_verbose_zero_findings_no_file_header_stderr_no_stdout(self, capsys):
        self.mock_format_verbose_header.return_value = (
            "Checking 1 files [enrichment, freshness]\n"
        )
        ctx = self._make_ctx(verbose=True, output="report.md")
        self._call(
            ctx,
            {"enrichment": [], "freshness": []},
            DocvetConfig(),
            1,
            ["enrichment", "freshness"],
        )
        self.mock_write_report.assert_not_called()
        captured = capsys.readouterr()
        assert "Checking 1 files [enrichment, freshness]" in captured.err
        assert captured.out == ""

    def test_verbose_with_findings_prints_header_to_stderr(self, capsys, make_finding):
        self.mock_format_verbose_header.return_value = (
            "Checking 1 files [enrichment, freshness]\n"
        )
        ctx = self._make_ctx(verbose=True)
        self._call(
            ctx,
            {"enrichment": [make_finding()], "freshness": []},
            DocvetConfig(),
            1,
            ["enrichment", "freshness"],
        )
        captured = capsys.readouterr()
        assert "Checking 1 files [enrichment, freshness]" in captured.err
        assert "terminal output" in captured.out

    def test_verbose_with_zero_findings_prints_header_stderr_nothing_stdout(
        self, capsys
    ):
        self.mock_format_verbose_header.return_value = (
            "Checking 1 files [enrichment, freshness]\n"
        )
        ctx = self._make_ctx(verbose=True)
        self._call(
            ctx,
            {"enrichment": [], "freshness": []},
            DocvetConfig(),
            1,
            ["enrichment", "freshness"],
        )
        captured = capsys.readouterr()
        assert "Checking 1 files [enrichment, freshness]" in captured.err
        assert captured.out == ""

    def test_verbose_single_check_suppresses_header(self, capsys):
        ctx = self._make_ctx(verbose=True)
        self._call(ctx, {"enrichment": []}, DocvetConfig(), 1, ["enrichment"])
        captured = capsys.readouterr()
        assert "Checking" not in captured.err
        self.mock_format_verbose_header.assert_not_called()

    def test_exit_code_1_when_fail_on_check_has_findings(self, make_finding):
        self.mock_determine_run_outcome.return_value = RunOutcome(
            1, RUN_STATUS_FINDINGS, "findings"
        )
        finding = make_finding()
        ctx = self._make_ctx()
        config = DocvetConfig(fail_on=["enrichment"])
        code = self._call(ctx, {"enrichment": [finding]}, config, 1, ["enrichment"])
        assert code == 1
        self.mock_determine_run_outcome.assert_called_once_with(
            {"enrichment": [finding]},
            config,
            presence_stats=None,
            unavailable=(),
            input_errors=(),
        )

    def test_exit_code_0_when_fail_on_check_has_no_findings(self):
        ctx = self._make_ctx()
        config = DocvetConfig(fail_on=["enrichment"])
        findings_by_check = {"enrichment": []}
        code = self._call(ctx, findings_by_check, config, 1, ["enrichment"])
        assert code == 0
        self.mock_determine_run_outcome.assert_called_once_with(
            findings_by_check,
            config,
            presence_stats=None,
            unavailable=(),
            input_errors=(),
        )

    def test_exit_code_0_when_fail_on_is_empty(self, make_finding):
        finding = make_finding()
        ctx = self._make_ctx()
        config = DocvetConfig()
        findings_by_check = {"enrichment": [finding]}
        code = self._call(ctx, findings_by_check, config, 1, ["enrichment"])
        assert code == 0
        self.mock_determine_run_outcome.assert_called_once_with(
            findings_by_check,
            config,
            presence_stats=None,
            unavailable=(),
            input_errors=(),
        )

    def test_no_color_env_var_suppresses_ansi(self, monkeypatch, make_finding):
        monkeypatch.setenv("NO_COLOR", "1")
        ctx = self._make_ctx()
        self._call(
            ctx, {"enrichment": [make_finding()]}, DocvetConfig(), 1, ["enrichment"]
        )
        self.mock_format_terminal.assert_called_once_with(ANY, no_color=True)

    def test_non_tty_stdout_suppresses_ansi(self, monkeypatch, make_finding):
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        ctx = self._make_ctx()
        self._call(
            ctx, {"enrichment": [make_finding()]}, DocvetConfig(), 1, ["enrichment"]
        )
        self.mock_format_terminal.assert_called_once_with(ANY, no_color=True)

    def test_output_flag_forces_no_color_true(self, make_finding):
        finding = make_finding()
        ctx = self._make_ctx(fmt="terminal", output="report.md")
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        self.mock_write_report.assert_called_once_with(
            [finding], Path("report.md"), fmt="terminal"
        )
        self.mock_format_terminal.assert_not_called()
        self.mock_format_markdown.assert_not_called()

    def test_standalone_subcommand_exit_code_when_check_not_in_fail_on(
        self, make_finding
    ):
        finding = make_finding()
        ctx = self._make_ctx()
        config = DocvetConfig(fail_on=["freshness"])
        findings_by_check = {"enrichment": [finding]}
        code = self._call(ctx, findings_by_check, config, 1, ["enrichment"])
        assert code == 0
        self.mock_determine_run_outcome.assert_called_once_with(
            findings_by_check,
            config,
            presence_stats=None,
            unavailable=(),
            input_errors=(),
        )

    def test_format_json_calls_format_json_with_findings(self, capsys, make_finding):
        """AC#1: --format json routes to format_json and emits to stdout."""
        finding = make_finding()
        ctx = self._make_ctx(fmt="json")
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 5, ["enrichment"])
        self.mock_format_json.assert_called_once_with(
            [finding],
            5,
            presence_stats=None,
            min_coverage=0.0,
            quality=None,
            suppressed=[],
            files_attempted=5,
            files_analyzed=5,
            files_failed=0,
            diffs=None,
            next_steps=[],
            run=self.passed_outcome,
            unavailable=(),
            input_errors=(),
        )
        captured = capsys.readouterr()
        assert captured.out == '{"findings":[]}\n'

    def test_format_json_emits_even_with_zero_findings(self, capsys):
        """AC#6: --format json always emits JSON, even with no findings."""
        ctx = self._make_ctx(fmt="json")
        self._call(ctx, {"enrichment": []}, DocvetConfig(), 5, ["enrichment"])
        self.mock_format_json.assert_called_once_with(
            [],
            5,
            presence_stats=None,
            min_coverage=0.0,
            quality=None,
            suppressed=[],
            files_attempted=5,
            files_analyzed=5,
            files_failed=0,
            diffs=None,
            next_steps=[],
            run=self.passed_outcome,
            unavailable=(),
            input_errors=(),
        )
        captured = capsys.readouterr()
        assert captured.out == '{"findings":[]}\n'

    def test_format_json_writes_to_file_when_output_set(self, tmp_path, make_finding):
        """AC#1: --format json --output writes JSON to file."""
        output_file = tmp_path / "report.json"
        finding = make_finding()
        ctx = self._make_ctx(fmt="json", output=str(output_file))
        self._call(ctx, {"enrichment": [finding]}, DocvetConfig(), 1, ["enrichment"])
        assert output_file.read_text() == '{"findings":[]}\n'

    def test_format_json_writes_empty_to_file_when_output_set(self, tmp_path):
        """AC#6: --format json --output writes valid JSON even with zero findings."""
        output_file = tmp_path / "report.json"
        ctx = self._make_ctx(fmt="json", output=str(output_file))
        self._call(ctx, {"enrichment": []}, DocvetConfig(), 3, ["enrichment"])
        assert output_file.read_text() == '{"findings":[]}\n'


# ---------------------------------------------------------------------------
# Story 21.3: Verbose & Quiet Flag Redesign
# ---------------------------------------------------------------------------


# --- Task 1.3: quiet flag sets ctx.obj ---


def test_check_when_invoked_with_quiet_flag_sets_ctx_obj_quiet(mocker):
    captured = {}
    original_discover = mocker.patch(
        "docvet.cli._discover_and_handle",
        return_value=[Path("/fake/file.py")],
    )

    def _capture_ctx(ctx, *a, **kw):
        captured["quiet"] = ctx.obj.get("quiet")
        return original_discover.return_value

    original_discover.side_effect = _capture_ctx
    mocker.patch("docvet.cli._output_and_exit")
    result = runner.invoke(app, ["-q", "check", "--all"])
    assert result.exit_code == 0
    assert captured["quiet"] is True


# --- Task 2.6: subcommand-level verbose ---


def test_check_when_verbose_on_subcommand_produces_verbose_output():
    result = runner.invoke(app, ["check", "--all", "--verbose"])
    assert result.exit_code == 0
    assert "Checking" in result.output
    assert "Found" in result.output
    assert "files in" in result.output


# --- Task 2.7: both positions verbose ---


def test_check_when_verbose_on_both_positions_produces_verbose_output():
    result = runner.invoke(app, ["--verbose", "check", "--all", "--verbose"])
    assert result.exit_code == 0
    assert "Checking" in result.output
    assert "Found" in result.output
    assert "files in" in result.output


# --- Task 2.8: quiet suppresses summary and timing ---


def test_check_when_quiet_suppresses_summary_on_stderr(mocker):
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli._output._emit_findings")
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["check", "--all", "-q"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output


def test_check_when_quiet_suppresses_timing_on_stderr(mocker):
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli._output_and_exit")
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["--verbose", "check", "--all", "-q"])
    assert result.exit_code == 0
    assert "files in" not in result.output


# --- Task 2.9: quiet wins over verbose ---


def test_check_when_quiet_and_verbose_quiet_wins(mocker):
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli._output._emit_findings")
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["check", "--all", "-q", "--verbose"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output
    assert "Checking" not in result.output
    assert "files in" not in result.output


# --- Task 3.5: file discovery count gating ---


def test_check_when_quiet_suppresses_file_count(mocker):
    mocker.patch(
        "docvet.cli.discover_files",
        return_value=[Path("/a.py"), Path("/b.py"), Path("/c.py")],
    )
    result = runner.invoke(app, ["--verbose", "-q", "check"])
    assert result.exit_code == 0
    assert "Found" not in result.output


def test_check_when_verbose_and_not_quiet_shows_file_count(mocker):
    mocker.patch(
        "docvet.cli.discover_files",
        return_value=[Path("/a.py"), Path("/b.py"), Path("/c.py")],
    )
    result = runner.invoke(app, ["--verbose", "check"])
    assert result.exit_code == 0
    assert "Found 3 file(s) to check" in result.output


# --- Task 4.1: --help includes --verbose and --quiet ---


def test_check_help_shows_verbose_and_quiet_flags():
    result = runner.invoke(app, ["check", "--help"])
    output = _strip_ansi(result.output)
    assert "--verbose" in output
    assert "--quiet" in output
    assert "-q" in output


# --- Task 4.2: app --help includes --verbose and --quiet ---


def test_app_help_shows_verbose_and_quiet_flags():
    result = runner.invoke(app, ["--help"])
    output = _strip_ansi(result.output)
    assert "--verbose" in output
    assert "--quiet" in output
    assert "-q" in output


# --- Task 5.1: quiet mode with findings ---


def test_check_when_quiet_with_findings_shows_findings_on_stdout(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="f",
            rule="missing-raises",
            message="Missing Raises: ValueError",
            category="required",
        )
    ]
    mocker.patch("docvet.cli._run_enrichment", return_value=(findings, 10))
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["check", "--all", "-q"])
    assert "missing-raises" in result.output
    assert "Vetted" not in result.output


# --- Task 5.2: quiet with --format markdown ---


def test_check_when_quiet_with_format_markdown_shows_output_no_stderr(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="f",
            rule="missing-raises",
            message="Missing Raises: ValueError",
            category="required",
        )
    ]
    mocker.patch("docvet.cli._run_enrichment", return_value=(findings, 10))
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["--format", "markdown", "check", "--all", "-q"])
    assert "missing-raises" in result.stdout
    assert "Vetted" not in result.stderr


# --- Task 5.3: quiet with --output ---


def test_check_when_quiet_with_output_flag_writes_file_no_stderr(mocker, tmp_path):
    from docvet.checks import Finding

    out = tmp_path / "report.md"
    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="f",
            rule="missing-raises",
            message="Missing Raises: ValueError",
            category="required",
        )
    ]
    mocker.patch("docvet.cli._run_enrichment", return_value=(findings, 10))
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["--output", str(out), "check", "--all", "-q"])
    assert out.exists()
    assert "Vetted" not in result.stderr


# --- Task 5.4: app-level quiet + subcommand-level verbose ---


def test_check_when_app_quiet_and_subcommand_verbose_quiet_wins(mocker):
    mocker.patch("docvet.cli._discover_and_handle", return_value=[Path("/f.py")])
    mocker.patch("docvet.cli._output._emit_findings")
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["-q", "check", "--all", "--verbose"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output
    assert "Checking" not in result.output
    assert "files in" not in result.output


# --- Task 5.5: exit code in quiet mode with findings ---


def test_check_when_quiet_with_findings_exits_nonzero(mocker):
    from docvet.checks import Finding

    findings = [
        Finding(
            file="src/app.py",
            line=10,
            symbol="f",
            rule="missing-raises",
            message="Missing Raises: ValueError",
            category="required",
        )
    ]
    mocker.patch("docvet.cli._run_enrichment", return_value=(findings, 10))
    mocker.patch(
        "docvet.cli.load_config", return_value=DocvetConfig(fail_on=["enrichment"])
    )
    result = runner.invoke(app, ["check", "--all", "-q"])
    assert result.exit_code == 1


# ---------------------------------------------------------------------------
# Story 21.4, Task 5: Summary line on each subcommand
# ---------------------------------------------------------------------------


def test_enrichment_subcommand_shows_vetted_summary_on_stderr():
    result = runner.invoke(app, ["enrichment", "--all"])
    assert result.exit_code == 0
    assert "Vetted" in result.output
    assert "[enrichment]" in result.output


def test_freshness_subcommand_shows_vetted_summary_on_stderr():
    result = runner.invoke(app, ["freshness", "--all"])
    assert result.exit_code == 0
    assert "Vetted" in result.output
    assert "[freshness]" in result.output


def test_coverage_subcommand_shows_vetted_summary_on_stderr():
    result = runner.invoke(app, ["coverage", "--all"])
    assert result.exit_code == 0
    assert "Vetted" in result.output
    assert "[coverage]" in result.output


def test_griffe_subcommand_shows_vetted_summary_on_stderr(mocker):
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    result = runner.invoke(app, ["griffe", "--all"])
    assert result.exit_code == 0
    assert "Vetted" in result.output
    assert "[griffe]" in result.output


def test_freshness_subcommand_with_findings_shows_findings_and_summary(
    mocker, make_finding
):
    findings = [make_finding(rule="stale-signature", category="required")]
    mocker.patch("docvet.cli._run_freshness", return_value=(findings, 10))
    result = runner.invoke(app, ["freshness", "--all"])
    assert "test.py:1:" in result.output
    summary = [line for line in result.output.splitlines() if line.startswith("Vetted")]
    assert len(summary) == 1
    assert "1 finding" in summary[0]
    assert "[freshness]" in summary[0]


# ---------------------------------------------------------------------------
# Story 21.4, Task 6: Verbose/quiet on subcommands
# ---------------------------------------------------------------------------


def test_enrichment_subcommand_verbose_shows_file_count_and_summary(mocker):
    mocker.patch(
        "docvet.cli.discover_files",
        return_value=[Path("/a.py"), Path("/b.py"), Path("/c.py")],
    )
    result = runner.invoke(app, ["enrichment", "--all", "--verbose"])
    assert result.exit_code == 0
    assert "Found 3 file(s) to check" in result.output
    assert "Vetted" in result.output
    assert "Checking" not in result.output


def test_enrichment_app_level_verbose_shows_file_count_and_summary(mocker):
    mocker.patch(
        "docvet.cli.discover_files",
        return_value=[Path("/a.py"), Path("/b.py")],
    )
    result = runner.invoke(app, ["--verbose", "enrichment", "--all"])
    assert result.exit_code == 0
    assert "Found 2 file(s) to check" in result.output
    assert "Vetted" in result.output


def test_enrichment_subcommand_quiet_suppresses_summary():
    result = runner.invoke(app, ["enrichment", "--all", "-q"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output


def test_enrichment_subcommand_quiet_wins_over_verbose():
    result = runner.invoke(app, ["enrichment", "--all", "-q", "--verbose"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output
    assert "Found" not in result.output


def test_coverage_subcommand_quiet_suppresses_summary():
    result = runner.invoke(app, ["coverage", "--all", "-q"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output


# ---------------------------------------------------------------------------
# Story 21.5, Task 4: Edge-case tests for subcommand quiet and staged
# ---------------------------------------------------------------------------


def test_freshness_subcommand_quiet_suppresses_summary():
    """Freshness -q suppresses Vetted summary."""
    result = runner.invoke(app, ["freshness", "--all", "-q"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output


def test_griffe_subcommand_quiet_suppresses_summary(mocker):
    """Griffe -q suppresses Vetted summary."""
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    result = runner.invoke(app, ["griffe", "--all", "-q"])
    assert result.exit_code == 0
    assert "Vetted" not in result.output


def test_check_staged_zero_files_exits_cleanly(mocker):
    """Check --staged with zero files exits 0 with no-files message."""
    mocker.patch("docvet.cli.discover_files", return_value=[])
    result = runner.invoke(app, ["check", "--staged"])
    assert result.exit_code == 0
    assert "No Python files to check." in result.output
    assert "Vetted" not in result.output


# ---------------------------------------------------------------------------
# _merge_file_args unit tests
# ---------------------------------------------------------------------------


def test_merge_file_args_returns_positional_when_only_positional_provided():
    """Positional args are returned when no --files option is given."""
    result = _merge_file_args(["a.py", "b.py"], None)
    assert result == ["a.py", "b.py"]


def test_merge_file_args_returns_option_when_only_option_provided():
    """--files option is returned when no positional args are given."""
    result = _merge_file_args(None, ["c.py"])
    assert result == ["c.py"]


def test_merge_file_args_returns_none_when_neither_provided():
    """Returns None when no file arguments are given at all."""
    result = _merge_file_args(None, None)
    assert result is None


def test_merge_file_args_raises_when_both_provided():
    """Raises BadParameter when both positional and --files are given."""
    with pytest.raises(typer.BadParameter, match="positional files"):
        _merge_file_args(["a.py"], ["b.py"])


def test_merge_file_args_falls_through_to_option_when_positional_is_empty():
    """Empty positional list (falsy) falls through to option."""
    result = _merge_file_args([], ["x.py"])
    assert result == ["x.py"]


def test_merge_file_args_returns_none_when_positional_empty_and_option_absent():
    """Empty positional list and option=None return None (no file args)."""
    result = _merge_file_args([], None)
    assert result is None


# ---------------------------------------------------------------------------
# Positional file arguments — CLI integration
# ---------------------------------------------------------------------------


def test_check_when_invoked_with_positional_args_exits_successfully():
    """Positional file arguments are accepted by the check subcommand."""
    result = runner.invoke(app, ["check", "foo.py", "bar.py"])
    assert result.exit_code == 0


def test_check_when_invoked_with_positional_args_calls_discover_with_files_mode(mocker):
    """Positional args trigger FILES discovery mode with correct paths."""
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check", "foo.py", "bar.py"])
    mock_discover.assert_called_once_with(
        ANY, DiscoveryMode.FILES, files=[Path("foo.py"), Path("bar.py")], errors=[]
    )


def test_check_when_invoked_with_positional_and_files_flag_fails_with_error():
    """Using both positional args and --files produces an error."""
    result = runner.invoke(app, ["check", "foo.py", "--files", "bar.py"])
    assert result.exit_code != 0
    assert "positional files" in result.output.lower()


def test_check_when_invoked_without_args_uses_diff_mode(mocker):
    """No positional args and no --files falls back to DIFF mode."""
    mock_discover = mocker.patch(
        "docvet.cli.discover_files", return_value=[Path("/fake/file.py")]
    )
    runner.invoke(app, ["check"])
    mock_discover.assert_called_once_with(ANY, DiscoveryMode.DIFF, files=(), errors=[])


def test_enrichment_when_invoked_with_positional_args_exits_successfully():
    """Positional file arguments are accepted by the enrichment subcommand."""
    result = runner.invoke(app, ["enrichment", "foo.py"])
    assert result.exit_code == 0


def test_freshness_when_invoked_with_positional_args_exits_successfully():
    """Positional file arguments are accepted by the freshness subcommand."""
    result = runner.invoke(app, ["freshness", "foo.py"])
    assert result.exit_code == 0


def test_coverage_when_invoked_with_positional_args_exits_successfully():
    """Positional file arguments are accepted by the coverage subcommand."""
    result = runner.invoke(app, ["coverage", "foo.py"])
    assert result.exit_code == 0


def test_griffe_when_invoked_with_positional_args_exits_successfully(mocker):
    """Positional file arguments are accepted by the griffe subcommand."""
    mocker.patch("docvet.cli.importlib.util.find_spec", return_value=MagicMock())
    mocker.patch("docvet.cli._run_griffe", return_value=([], 0))
    result = runner.invoke(app, ["griffe", "foo.py"])
    assert result.exit_code == 0


def test_files_option_continues_to_work_for_backward_compatibility():
    """The --files option still works identically for backward compat."""
    result = runner.invoke(app, ["check", "--files", "foo.py"])
    assert result.exit_code == 0


def test_check_when_invoked_with_positional_and_staged_fails_with_error():
    """Positional args and --staged are mutually exclusive."""
    result = runner.invoke(app, ["check", "foo.py", "--staged"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


def test_check_when_invoked_with_positional_and_all_fails_with_error():
    """Positional args and --all are mutually exclusive."""
    result = runner.invoke(app, ["check", "foo.py", "--all"])
    assert result.exit_code != 0
    assert "only one of" in result.output.lower()


# ---------------------------------------------------------------------------
# Story 23.3: JSON format CLI-level tests
# ---------------------------------------------------------------------------


def _extract_json(output: str) -> dict[str, Any]:
    """Extract JSON object from mixed CLI output (may contain stderr text)."""
    start = output.index("{")
    end = output.rindex("}") + 1
    return json.loads(output[start:end])


def test_check_when_invoked_with_format_json_exits_successfully():
    """AC#4: --format json accepted by check subcommand."""
    result = runner.invoke(app, ["--format", "json", "check"])
    assert result.exit_code == 0


def test_enrichment_when_invoked_with_format_json_exits_successfully():
    """AC#4: --format json accepted by enrichment subcommand."""
    result = runner.invoke(app, ["--format", "json", "enrichment"])
    assert result.exit_code == 0


def test_freshness_when_invoked_with_format_json_exits_successfully():
    """AC#4: --format json accepted by freshness subcommand."""
    result = runner.invoke(app, ["--format", "json", "freshness"])
    assert result.exit_code == 0


def test_coverage_when_invoked_with_format_json_exits_successfully():
    """AC#4: --format json accepted by coverage subcommand."""
    result = runner.invoke(app, ["--format", "json", "coverage"])
    assert result.exit_code == 0


def test_griffe_when_invoked_with_format_json_exits_successfully():
    """AC#4: --format json accepted by griffe subcommand."""
    result = runner.invoke(app, ["--format", "json", "griffe"])
    assert result.exit_code == 0


def test_check_with_format_json_valid_json_output():
    """AC#1: --format json produces valid JSON on stdout."""
    result = runner.invoke(app, ["--format", "json", "check"])
    assert result.exit_code == 0
    parsed = _extract_json(result.output)
    assert "findings" in parsed
    assert "summary" in parsed


def test_check_with_format_json_empty_findings_returns_empty_array():
    """AC#6: --format json with no findings returns empty array."""
    result = runner.invoke(app, ["--format", "json", "check"])
    assert result.exit_code == 0
    parsed = _extract_json(result.output)
    assert parsed["findings"] == []
    assert parsed["summary"]["total"] == 0


def test_check_with_format_json_exit_code_1_when_findings(mocker):
    """AC#3: --format json returns exit code 1 when findings exist."""
    from docvet.checks import Finding

    finding = Finding("f.py", 1, "s", "missing-raises", "msg", "required")
    mocker.patch("docvet.cli._run_enrichment", return_value=([finding], 10))
    mocker.patch(
        "docvet.cli.load_config",
        return_value=DocvetConfig(fail_on=["enrichment"]),
    )
    result = runner.invoke(app, ["--format", "json", "check", "--all"])
    assert result.exit_code == 1
    parsed = _extract_json(result.output)
    assert len(parsed["findings"]) >= 1


def test_check_with_format_text_output_unchanged():
    """AC#5: Default text format is unchanged."""
    result = runner.invoke(app, ["check"])
    assert result.exit_code == 0
    assert '{"findings"' not in result.output


# ---------------------------------------------------------------------------
# Presence subcommand and integration tests (Story 28.2)
# ---------------------------------------------------------------------------


class TestRunPresence:
    """Tests for the _run_presence private runner."""

    @pytest.fixture(autouse=True)
    def _unmock_run_presence(self, mocker):
        """Restore the real _run_presence for this test class."""
        mocker.stopall()
        mocker.patch("docvet.cli.load_config", return_value=DocvetConfig())
        mocker.patch("docvet.cli.discover_files", return_value=[Path("/fake/file.py")])
        mocker.patch("docvet.cli._run_enrichment", return_value=([], 0))
        mocker.patch("docvet.cli._run_freshness", return_value=([], 0))
        mocker.patch("docvet.cli._run_coverage", return_value=([], 0))
        mocker.patch("docvet.cli._run_griffe", return_value=([], 0))

    def test_returns_findings_and_aggregated_stats(self, mocker, make_finding):
        """10.1: _run_presence returns findings and aggregated stats."""
        finding1 = make_finding(rule="missing-docstring", file="a.py")
        finding2 = make_finding(rule="missing-docstring", file="b.py")
        stats1 = PresenceStats(documented=3, total=5)
        stats2 = PresenceStats(documented=2, total=3)
        mocker.patch(
            "docvet.cli.check_presence",
            side_effect=[([finding1], stats1), ([finding2], stats2)],
        )
        mocker.patch("pathlib.Path.read_bytes", return_value=b"x = 1")

        findings, agg = _run_presence([Path("a.py"), Path("b.py")], DocvetConfig())
        assert len(findings) == 2
        assert agg.documented == 5
        assert agg.total == 8

    def test_catches_syntax_error_and_continues(self, mocker, make_finding):
        """10.2: _run_presence catches SyntaxError and continues."""
        finding = make_finding(rule="missing-docstring")
        stats = PresenceStats(documented=1, total=2)
        mocker.patch(
            "docvet.cli.check_presence",
            return_value=([finding], stats),
        )

        call_count = 0
        original_parse = __import__("ast").parse

        def _fake_parse(source, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise SyntaxError("bad")
            return original_parse(source, *args, **kwargs)

        mocker.patch("docvet.cli.ast.parse", side_effect=_fake_parse)
        mocker.patch("pathlib.Path.read_bytes", return_value=b"x = 1")

        findings, agg = _run_presence([Path("bad.py"), Path("good.py")], DocvetConfig())
        assert len(findings) == 1
        assert agg.documented == 1
        assert agg.total == 2

    def test_empty_file_list_returns_zero_stats(self):
        """10.3: _run_presence with empty file list returns empty and zero."""
        findings, agg = _run_presence([], DocvetConfig())
        assert findings == []
        assert agg.documented == 0
        assert agg.total == 0

    def test_all_syntax_errors_returns_zero_stats(self, mocker):
        """10.28: All files with SyntaxError returns PresenceStats(0, 0)."""
        mocker.patch("pathlib.Path.read_bytes", return_value=b"def (")
        mocker.patch("docvet.cli.ast.parse", side_effect=SyntaxError("bad"))

        findings, agg = _run_presence(
            [Path("bad1.py"), Path("bad2.py")], DocvetConfig()
        )
        assert findings == []
        assert agg.documented == 0
        assert agg.total == 0


class TestPresenceSubcommand:
    """Tests for the `presence` subcommand."""

    def test_presence_help_shows_correct_description(self):
        result = runner.invoke(app, ["presence", "--help"])
        assert "missing docstrings" in result.output

    def test_outputs_findings_and_summary(self, mocker, make_finding):
        """10.4: presence subcommand outputs findings and summary line."""
        finding = make_finding(rule="missing-docstring")
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([finding], PresenceStats(documented=3, total=5)),
        )
        result = runner.invoke(app, ["presence", "--all"])
        output = _strip_ansi(result.output)
        assert "missing-docstring" in output

    def test_exit_code_0_when_no_findings(self, mocker):
        """10.5: Exit code 0 when no presence findings."""
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=5, total=5)),
        )
        result = runner.invoke(app, ["presence", "--all"])
        assert result.exit_code == 0

    def test_verbose_shows_timing(self, mocker):
        """10.6: Verbose mode shows timing information."""
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=5, total=5)),
        )
        result = runner.invoke(app, ["--verbose", "presence", "--all"])
        assert "Found" in result.output
        assert "Vetted" in result.output

    def test_quiet_suppresses_summary(self, mocker):
        """10.7: Quiet mode suppresses summary."""
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=5, total=5)),
        )
        result = runner.invoke(app, ["--quiet", "presence", "--all"])
        assert "Vetted" not in result.output

    def test_presence_when_invoked_with_staged_and_all_fails_with_error(self):
        result = runner.invoke(app, ["presence", "--staged", "--all"])
        assert result.exit_code != 0
        assert "only one of" in result.output.lower()


class TestPresenceInCheck:
    """Tests for presence integration in `check` command."""

    def test_presence_runs_when_enabled(self, mocker):
        """10.8: Presence runs when enabled and adds to checks list."""
        mock_run = mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=5, total=5)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0
        mock_run.assert_called_once_with(
            [Path("/fake/file.py")],
            DocvetConfig(),
            show_progress=False,
            cache=mocker.ANY,
        )

    def test_presence_disabled_skips_the_check(self, mocker):
        """10.9: Presence disabled skips the check."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(enabled=False)),
        )
        mock_run = mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=0, total=0)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0
        mock_run.assert_not_called()

    def test_summary_includes_coverage_percentage(self, mocker):
        """10.10: Summary includes coverage percentage."""
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=87, total=100)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert "87.0% coverage" in result.output

    def test_summary_no_coverage_when_presence_disabled(self, mocker):
        """10.18: Summary line has no coverage when presence not in checks."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(enabled=False)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert "% coverage" not in result.output


class TestCoverageThreshold:
    """Tests for min_coverage threshold enforcement."""

    def test_exit_code_1_when_below_min_coverage(self, mocker):
        """10.11: Exit code 1 when below min_coverage."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=87, total=100)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 1

    def test_exit_code_0_when_at_or_above_min_coverage(self, mocker):
        """10.12: Exit code 0 when at or above min_coverage."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=96, total=100)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0

    def test_no_enforcement_when_min_coverage_zero(self, mocker):
        """10.13: No enforcement when min_coverage = 0.0."""
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=10, total=100)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0

    def test_exact_100_percent_passes_with_threshold_100(self, mocker):
        """10.25: Exact 100% with min_coverage=100 passes (>= not >)."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=100.0)),
        )
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=100, total=100)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0

    def test_float_precision_just_below_threshold(self, mocker):
        """10.26: Float precision edge — just below threshold fails."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        # 94/99 = 94.9494... < 95.0
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=94, total=99)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 1

    def test_float_precision_just_above_threshold(self, mocker):
        """10.26: Float precision edge — just above threshold passes."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        # 96/101 = 95.0495... >= 95.0
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=96, total=101)),
        )
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0


class TestPresenceVerbose:
    """Tests for presence verbose coverage output."""

    def test_verbose_shows_coverage_line(self, mocker):
        """10.19: Verbose shows 'Docstring coverage: N/M symbols' line."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=96, total=100)),
        )
        result = runner.invoke(app, ["--verbose", "check", "--all"])
        assert "Docstring coverage: 96/100 symbols (96.0%)" in result.output

    def test_verbose_shows_passes_threshold(self, mocker):
        """10.19: Verbose shows 'passes' when above threshold."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=96, total=100)),
        )
        result = runner.invoke(app, ["--verbose", "check", "--all"])
        assert "passes 95.0% threshold" in result.output

    def test_verbose_shows_below_threshold(self, mocker):
        """10.19: Verbose shows 'below' when under threshold."""
        mocker.patch(
            "docvet.cli.load_config",
            return_value=DocvetConfig(presence=PresenceConfig(min_coverage=95.0)),
        )
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=87, total=100)),
        )
        result = runner.invoke(app, ["--verbose", "check", "--all"])
        assert "below 95.0% threshold" in result.output

    def test_verbose_no_threshold_shows_percentage_only(self, mocker):
        """10.19: Verbose with no threshold shows percentage only."""
        mocker.patch(
            "docvet.cli._run_presence",
            return_value=([], PresenceStats(documented=87, total=100)),
        )
        result = runner.invoke(app, ["--verbose", "check", "--all"])
        assert "Docstring coverage: 87/100 symbols (87.0%)" in result.output
        assert "threshold" not in result.output


class TestPresenceConfigDefault:
    """Tests for config default changes."""

    def test_presence_in_default_warn_on(self):
        """10.23: 'presence' in default warn_on."""
        config = DocvetConfig()
        assert "presence" in config.warn_on

    def test_autouse_fixture_mocks_run_presence(self):
        """10.24: _run_presence mock prevents existing test regression."""
        # If the autouse fixture doesn't mock _run_presence, this test
        # would break because check() now calls _run_presence which
        # returns a tuple, not a list.
        result = runner.invoke(app, ["check", "--all"])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Direct unit tests for _format_coverage_line
# ---------------------------------------------------------------------------


class TestFormatCoverageLine:
    """Direct unit tests for the _format_coverage_line helper.

    Pure function — no mocks, no CLI invocation. Tests the division-by-zero
    guard, threshold comparison semantics (>=), and conditional text output.
    """

    def test_above_threshold_shows_passes(self):
        from docvet.cli import _format_coverage_line

        result = _format_coverage_line(PresenceStats(documented=96, total=100), 95.0)
        assert "96/100 symbols (96.0%)" in result
        assert "passes 95.0% threshold" in result
        assert result.endswith("\n")

    def test_below_threshold_shows_below(self):
        from docvet.cli import _format_coverage_line

        result = _format_coverage_line(PresenceStats(documented=87, total=100), 95.0)
        assert "87/100 symbols (87.0%)" in result
        assert "below 95.0% threshold" in result

    def test_no_threshold_omits_status(self):
        from docvet.cli import _format_coverage_line

        result = _format_coverage_line(PresenceStats(documented=87, total=100), 0.0)
        assert "87/100 symbols (87.0%)" in result
        assert "threshold" not in result

    def test_zero_total_shows_100_percent(self):
        from docvet.cli import _format_coverage_line

        result = _format_coverage_line(PresenceStats(documented=0, total=0), 0.0)
        assert "0/0 symbols (100.0%)" in result

    def test_exact_threshold_boundary_passes(self):
        """Exact match uses >= so it passes, not fails."""
        from docvet.cli import _format_coverage_line

        result = _format_coverage_line(PresenceStats(documented=95, total=100), 95.0)
        assert "passes 95.0% threshold" in result


# ---------------------------------------------------------------------------
# MCP subcommand
# ---------------------------------------------------------------------------


def test_mcp_help_when_invoked_shows_correct_description():
    result = runner.invoke(app, ["mcp", "--help"])
    assert "MCP server" in result.output


class TestMcpSubcommand:
    """Tests for the `mcp` CLI subcommand."""

    def test_missing_dependency_shows_error_and_exits_1(self, mocker):
        """Missing mcp package shows error message and exits with code 1."""
        mocker.patch.dict("sys.modules", {"docvet.mcp": None})
        result = runner.invoke(app, ["mcp"])
        assert result.exit_code == 1
        assert "pip install docvet[mcp]" in result.output

    def test_import_error_shows_friendly_message(self, mocker):
        """ImportError (not just ModuleNotFoundError) is caught gracefully."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "docvet.mcp":
                raise ImportError("MCP server requires the mcp extra")
            return real_import(name, *args, **kwargs)

        mocker.patch("builtins.__import__", side_effect=fake_import)
        result = runner.invoke(app, ["mcp"])
        assert result.exit_code == 1
        assert "pip install docvet[mcp]" in result.output

    def test_successful_invocation_calls_start_server(self, mocker):
        """Successful import calls start_server once."""
        # A stand-in module, not a patch on the real one: importing the mcp
        # SDK for the first time under this file's autouse Path.read_bytes
        # mock fails, which made the test pass or fail with test order.
        fake_mcp = mocker.MagicMock()
        mocker.patch.dict("sys.modules", {"docvet.mcp": fake_mcp})
        result = runner.invoke(app, ["mcp"])
        assert result.exit_code == 0
        fake_mcp.start_server.assert_called_once_with()

    def test_mcp_registered_as_typer_command(self):
        """Structural: 'mcp' is a registered command on the typer app."""
        click_app = typer.main.get_command(app)
        assert "mcp" in click_app.list_commands(ctx=None)  # ty: ignore[missing-attribute]


# ---------------------------------------------------------------------------
# --summary flag tests (Task 7 / AC 1-8)
# ---------------------------------------------------------------------------


class TestSummaryFlag:
    """Tests for the --summary global option."""

    def test_summary_flag_accepted_by_check(self):
        """7.4: --summary flag is accepted by check subcommand."""
        result = runner.invoke(app, ["--summary", "check"])
        assert result.exit_code == 0

    def test_summary_flag_accepted_by_enrichment(self):
        """7.5: --summary flag is accepted by enrichment subcommand."""
        result = runner.invoke(app, ["--summary", "enrichment"])
        assert result.exit_code == 0

    def test_summary_flag_accepted_by_freshness(self):
        """7.5: --summary flag is accepted by freshness subcommand."""
        result = runner.invoke(app, ["--summary", "freshness"])
        assert result.exit_code == 0

    def test_summary_flag_accepted_by_coverage(self):
        """7.5: --summary flag is accepted by coverage subcommand."""
        result = runner.invoke(app, ["--summary", "coverage"])
        assert result.exit_code == 0

    def test_summary_flag_accepted_by_griffe(self):
        """7.5: --summary flag is accepted by griffe subcommand."""
        result = runner.invoke(app, ["--summary", "griffe"])
        assert result.exit_code == 0

    def test_summary_stored_in_context(self, mocker):
        """2.2: --summary is stored in ctx.obj['summary']."""
        mock_exit = mocker.patch("docvet.cli._output_and_exit")
        runner.invoke(app, ["--summary", "check"])
        ctx = mock_exit.call_args[0][0]
        assert ctx.obj["summary"] is True

    def test_summary_default_false(self, mocker):
        """2.2: --summary defaults to False in context."""
        mock_exit = mocker.patch("docvet.cli._output_and_exit")
        runner.invoke(app, ["check"])
        ctx = mock_exit.call_args[0][0]
        assert ctx.obj["summary"] is False

    def test_check_passes_check_counts(self, mocker):
        """1.5: check subcommand passes check_counts to _output_and_exit."""
        mock_exit = mocker.patch("docvet.cli._output_and_exit")
        runner.invoke(app, ["check"])
        _, kwargs = mock_exit.call_args
        assert "check_counts" in kwargs
        counts = kwargs["check_counts"]
        assert "enrichment" in counts
        assert "freshness" in counts
        assert "coverage" in counts
        assert "griffe" in counts

    def test_enrichment_subcommand_passes_check_counts(self, mocker):
        """7.5: enrichment subcommand passes enrichment count."""
        mock_exit = mocker.patch("docvet.cli._output_and_exit")
        runner.invoke(app, ["enrichment"])
        _, kwargs = mock_exit.call_args
        assert "check_counts" in kwargs
        assert "enrichment" in kwargs["check_counts"]

    def test_summary_quiet_no_quality_on_stderr(self, mocker):
        """7.6: --summary with --quiet produces no quality on stderr."""
        from docvet.checks import Finding

        findings = [Finding("a.py", 1, "f", "missing-raises", "msg", "required")]
        mocker.patch("docvet.cli._run_enrichment", return_value=(findings, 10))
        result = runner.invoke(app, ["--summary", "-q", "check"])
        # CliRunner mixes stdout/stderr; check that no quality % lines appear
        for line in result.output.splitlines():
            assert "%" not in line or "coverage" in line.lower()

    def test_json_without_summary_no_quality_key(self):
        """7.7: --format json without --summary has no quality key."""
        result = runner.invoke(app, ["--format", "json", "check"])
        data = _extract_json(result.output)
        assert "quality" not in data

    def test_json_with_summary_has_quality_key(self):
        """7.3: --format json with --summary includes quality key."""
        result = runner.invoke(app, ["--summary", "--format", "json", "check"])
        data = _extract_json(result.output)
        assert "quality" in data

    def test_json_with_summary_quality_structure(self):
        """5.2: quality object has correct structure per check."""
        result = runner.invoke(app, ["--summary", "--format", "json", "check"])
        data = _extract_json(result.output)
        quality = data["quality"]
        for cq in quality.values():
            assert "items_checked" in cq
            assert "items_with_findings" in cq
            assert "percentage" in cq
            assert "unit" in cq

    def test_json_with_summary_existing_summary_unchanged(self):
        """7.3: existing summary object unchanged when --summary is used."""
        result = runner.invoke(app, ["--summary", "--format", "json", "check"])
        data = _extract_json(result.output)
        assert "summary" in data
        assert "total" in data["summary"]
        assert "by_category" in data["summary"]
        assert "files_checked" in data["summary"]

    def test_json_quality_only_contains_ran_checks(self):
        """H1/M1: quality keys match check_counts, not findings_by_check."""
        result = runner.invoke(app, ["--summary", "--format", "json", "check"])
        data = _extract_json(result.output)
        quality = data["quality"]
        # presence should never appear (it's not in check_counts)
        assert "presence" not in quality
        # enrichment, freshness, coverage should always appear
        assert "enrichment" in quality
        assert "freshness" in quality
        assert "coverage" in quality

    def test_json_quality_excludes_griffe_when_not_installed(self, mocker):
        """H2/M1: griffe excluded from quality when not installed."""
        mocker.patch("docvet.cli.importlib.util.find_spec", return_value=None)
        result = runner.invoke(app, ["--summary", "--format", "json", "check"])
        data = _extract_json(result.output)
        quality = data["quality"]
        assert "griffe" not in quality

    def test_help_shows_summary_option(self):
        """2.1: --summary appears in help output."""
        result = runner.invoke(app, ["--help"])
        assert "--summary" in _strip_ansi(result.output)


# ---------------------------------------------------------------------------
# Config command (Story 31.3)
# ---------------------------------------------------------------------------


class TestConfigCommand:
    """Tests for the ``docvet config`` command."""

    def test_config_command_accepted(self):
        result = runner.invoke(app, ["config"])
        assert result.exit_code == 0
        assert "[tool.docvet]" in result.output

    def test_config_produces_toml_by_default(self):
        result = runner.invoke(app, ["config"])
        assert result.exit_code == 0
        assert "src-root" in result.output
        assert "# (default)" in result.output

    def test_config_show_defaults_is_noop_alias(self):
        default_result = runner.invoke(app, ["config"])
        alias_result = runner.invoke(app, ["config", "--show-defaults"])
        assert default_result.exit_code == 0
        assert alias_result.exit_code == 0
        assert default_result.output == alias_result.output

    def test_config_json_output(self):
        result = runner.invoke(app, ["--format", "json", "config"])
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert "config" in parsed
        assert "user_configured" in parsed

    def test_config_no_pyproject_shows_stderr_note(self, mocker):
        mocker.patch("docvet.cli.get_user_keys", return_value=({}, None))
        result = runner.invoke(app, ["config"])
        assert result.exit_code == 0
        assert "no pyproject.toml found" in result.output

    def test_config_forwards_config_path(self, mocker, tmp_path):
        toml_file = tmp_path / "pyproject.toml"
        toml_file.write_text("[tool.docvet]\nfail-on = ['enrichment']\n")
        spy = mocker.patch(
            "docvet.cli.get_user_keys",
            return_value=({"fail-on": ["enrichment"]}, toml_file),
        )
        result = runner.invoke(app, ["--config", str(toml_file), "config"])
        assert result.exit_code == 0
        spy.assert_called_once_with(toml_file)

    def test_config_appears_in_help(self):
        result = runner.invoke(app, ["--help"])
        assert "config" in result.output

    def test_fail_on_unavailable_flag_is_annotated_as_the_source(self, tmp_path):
        """A flag-supplied value names the flag, not the built-in default."""
        toml_file = tmp_path / "pyproject.toml"
        toml_file.write_text("[tool.docvet]\nfail-on = ['griffe']\n")
        result = runner.invoke(
            app,
            ["--config", str(toml_file), "--fail-on-unavailable", "config"],
        )
        assert result.exit_code == 0
        assert "fail-on-unavailable = true  # (--fail-on-unavailable)" in result.output
        assert "fail-on-unavailable = true  # (default)" not in result.output

    def test_no_fail_on_unavailable_flag_is_annotated_with_its_own_spelling(
        self, tmp_path
    ):
        """The annotation names the spelling that produced the value."""
        toml_file = tmp_path / "pyproject.toml"
        toml_file.write_text("[tool.docvet]\nfail-on = ['griffe']\n")
        result = runner.invoke(
            app,
            ["--config", str(toml_file), "--no-fail-on-unavailable", "config"],
        )
        assert result.exit_code == 0
        assert (
            "fail-on-unavailable = false  # (--no-fail-on-unavailable)" in result.output
        )
        assert "fail-on-unavailable = false  # (--fail-on-unavailable)" not in (
            result.output
        )
        assert "fail-on-unavailable = false  # (default)" not in result.output

    def test_fail_on_unavailable_flag_is_named_in_json_output(self, tmp_path):
        """JSON carries the same provenance as the TOML annotation."""
        toml_file = tmp_path / "pyproject.toml"
        toml_file.write_text("[tool.docvet]\nfail-on = ['griffe']\n")
        result = runner.invoke(
            app,
            [
                "--config",
                str(toml_file),
                "--fail-on-unavailable",
                "--format",
                "json",
                "config",
            ],
        )
        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed["cli_overridden"] == ["fail-on-unavailable"]
        assert "fail-on-unavailable" not in parsed["user_configured"]

    def test_config_json_reports_no_cli_overrides_without_the_flag(self, tmp_path):
        toml_file = tmp_path / "pyproject.toml"
        toml_file.write_text("[tool.docvet]\nfail-on = ['griffe']\n")
        result = runner.invoke(
            app, ["--config", str(toml_file), "--format", "json", "config"]
        )
        assert result.exit_code == 0
        assert json.loads(result.output)["cli_overridden"] == []
