"""Tests for next-step hints in check output."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from docvet.checks import Finding
from docvet.checks.fix import RULE_TO_SECTION
from docvet.cli import app
from docvet.cli._hints import MAX_HINTS, build_next_steps, format_help
from docvet.discovery import DiscoveryMode
from docvet.reporting import UnavailableCheck, format_json

pytestmark = pytest.mark.unit

runner = CliRunner()

_MISSING_YIELDS = '''"""Module docstring with enough detail to stand alone."""


def gen():
    """Produce the numbers this module hands out one at a time."""
    yield 1
'''

_CLEAN = '''"""Module docstring with enough detail to stand alone."""
'''


def _finding(rule: str, line: int = 1) -> Finding:
    return Finding("a.py", line, "f", rule, "msg", "required")


def _steps(
    *,
    command: str = "check",
    mode: DiscoveryMode | None = DiscoveryMode.ALL,
    files: list[str] | None = None,
    findings: list[Finding] | None = None,
    file_count: int = 1,
    unavailable: list[UnavailableCheck] | None = None,
    config_path: str | None = None,
    incomplete: bool = False,
) -> list[str]:
    return build_next_steps(
        command=command,
        mode=mode,
        files=files,
        findings=findings or [],
        file_count=file_count,
        unavailable=unavailable or [],
        config_path=config_path,
        incomplete=incomplete,
    )


_FIX_ALL = "Run `docvet fix --dry-run --all` to preview scaffolds for 1 missing section"
_WIDEN = (
    "Run `docvet enrichment --all` to vet every file"
    " instead of only files changed since the last commit"
)


_GRIFFE_DOWN = UnavailableCheck(
    check="griffe",
    reason="griffe not installed",
    remedy="pip install 'docvet[griffe]', or drop griffe from fail-on",
    blocking=True,
    configured_gate=True,
)


class TestBuildNextSteps:
    def test_clean_run_produces_no_hints(self):
        assert _steps() == []

    def test_findings_fix_cannot_scaffold_produce_no_hints(self):
        findings = [_finding("missing-docstring"), _finding("stale-signature")]

        assert _steps(findings=findings) == []

    @pytest.mark.parametrize("rule", sorted(RULE_TO_SECTION))
    def test_each_scaffoldable_rule_suggests_fix_dry_run(self, rule):
        assert _steps(findings=[_finding(rule)]) == [_FIX_ALL]

    def test_scaffoldable_count_excludes_other_findings(self):
        findings = [
            _finding("missing-raises"),
            _finding("missing-docstring"),
            _finding("missing-yields", 2),
        ]

        expected = (
            "Run `docvet fix --dry-run --all` to preview scaffolds"
            " for 2 missing sections"
        )
        assert _steps(findings=findings) == [expected]

    @pytest.mark.parametrize(
        ("mode", "files", "expected_scope"),
        [
            (DiscoveryMode.ALL, None, " --all"),
            (DiscoveryMode.STAGED, None, " --staged"),
            (DiscoveryMode.DIFF, None, ""),
            (DiscoveryMode.FILES, ["a.py", "my dir/b.py"], " a.py 'my dir/b.py'"),
            (DiscoveryMode.FILES, ["1.py", "2.py", "3.py"], " 1.py 2.py 3.py"),
            (DiscoveryMode.FILES, ["1.py", "2.py", "3.py", "4.py"], " <files>"),
            (None, None, ""),
        ],
        ids=["all", "staged", "diff", "files-quoted", "three", "four", "unknown"],
    )
    def test_fix_hint_carries_the_file_selection_forward(
        self, mode, files, expected_scope
    ):
        hints = _steps(mode=mode, files=files, findings=[_finding("missing-raises")])

        expected = (
            f"Run `docvet fix --dry-run{expected_scope}` to preview scaffolds"
            " for 1 missing section"
        )
        assert hints == [expected]

    def test_fix_command_does_not_suggest_itself(self):
        hints = _steps(command="fix", findings=[_finding("missing-raises")])

        assert hints == []

    @pytest.mark.parametrize(
        ("mode", "described"),
        [
            (DiscoveryMode.DIFF, "files changed since the last commit"),
            (DiscoveryMode.STAGED, "staged files"),
        ],
    )
    def test_empty_narrow_selection_suggests_all(self, mode, described):
        hints = _steps(command="enrichment", mode=mode, file_count=0)

        expected = f"Run `docvet enrichment --all` to vet every file instead of only {described}"
        assert hints == [expected]

    @pytest.mark.parametrize("mode", [DiscoveryMode.ALL, DiscoveryMode.FILES, None])
    def test_empty_wide_selection_produces_no_hints(self, mode):
        assert _steps(mode=mode, file_count=0) == []

    def test_empty_selection_with_input_failure_produces_no_hints(self):
        hints = _steps(mode=DiscoveryMode.DIFF, file_count=0, incomplete=True)

        assert hints == []

    def test_non_empty_narrow_selection_does_not_suggest_all(self):
        assert _steps(mode=DiscoveryMode.DIFF, file_count=2) == []

    def test_config_path_is_carried_forward_and_quoted(self):
        hints = _steps(
            mode=DiscoveryMode.DIFF,
            file_count=0,
            config_path="my cfg/pyproject.toml",
        )

        expected = (
            "Run `docvet --config 'my cfg/pyproject.toml' check --all` to vet"
            " every file instead of only files changed since the last commit"
        )
        assert hints == [expected]

    def test_unavailable_check_reports_reason_and_remedy(self):
        expected = (
            "The griffe check did not run (griffe not installed):"
            " pip install 'docvet[griffe]', or drop griffe from fail-on"
        )
        assert _steps(unavailable=[_GRIFFE_DOWN]) == [expected]

    def test_hints_are_ordered_and_capped(self):
        unavailable = [
            UnavailableCheck(name, "why", "do this", blocking=False)
            for name in ("presence", "griffe", "freshness")
        ]

        hints = _steps(findings=[_finding("missing-raises")], unavailable=unavailable)

        assert len(hints) == MAX_HINTS == 3
        assert hints[0].startswith("Run `docvet fix --dry-run --all`")
        assert hints[1] == "The freshness check did not run (why): do this"
        assert hints[2] == "The griffe check did not run (why): do this"


class TestFormatHelp:
    def test_no_hints_renders_nothing(self):
        assert format_help([]) == ""

    def test_hints_render_as_counted_indented_block(self):
        assert format_help(["first", "second"]) == "help[2]:\n  first\n  second\n"


class TestFormatJsonHelp:
    def test_help_key_is_omitted_by_default(self):
        assert "help" not in json.loads(format_json([], 0))

    def test_empty_next_steps_emit_empty_help_array(self):
        assert json.loads(format_json([], 0, next_steps=[]))["help"] == []

    def test_next_steps_are_emitted_in_order(self):
        payload = json.loads(format_json([], 0, next_steps=["first", "second"]))

        assert payload["help"] == ["first", "second"]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A committed git project with one module missing a Yields section."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "p"\n\n[tool.docvet]\nsrc-root = "."\n'
    )
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(_CLEAN)
    (pkg / "mod.py").write_text(_MISSING_YIELDS)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*git, *args], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _fix_hint(scope: str, *selection: str) -> str:
    """Build the expected fix hint from what the run actually found."""
    result = runner.invoke(app, ["--format", "json", "enrichment", *selection])
    findings = json.loads(result.stdout)["findings"]
    count = sum(1 for finding in findings if finding["rule"] in RULE_TO_SECTION)
    assert count > 1, "fixture must yield several scaffoldable findings"
    assert any(finding["rule"] == "missing-yields" for finding in findings)
    return (
        f"Run `docvet fix --dry-run {scope}` to preview scaffolds"
        f" for {count} missing sections"
    )


@pytest.mark.usefixtures("project")
class TestHintsInCommandOutput:
    def test_terminal_findings_end_with_help_block(self):
        expected = _fix_hint("--all", "--all")

        result = runner.invoke(app, ["enrichment", "--all"])

        assert "missing-yields" in result.stdout
        assert result.stdout.endswith(f"recommended)\n\nhelp[1]:\n  {expected}\n")

    def test_explicit_file_is_carried_into_the_hint(self):
        expected = _fix_hint("pkg/mod.py", "pkg/mod.py")

        result = runner.invoke(app, ["enrichment", "pkg/mod.py"])

        assert result.stdout.endswith(f"help[1]:\n  {expected}\n")

    def test_quiet_drops_help_block_from_terminal_output(self):
        result = runner.invoke(app, ["enrichment", "--all", "-q"])

        assert "missing-yields" in result.stdout
        assert "help[" not in result.stdout

    def test_json_carries_help_array(self):
        expected = _fix_hint("--all", "--all")

        result = runner.invoke(app, ["--format", "json", "enrichment", "--all"])

        assert json.loads(result.stdout)["help"] == [expected]

    def test_json_keeps_help_array_under_quiet(self):
        expected = _fix_hint("--all", "--all")

        result = runner.invoke(app, ["--format", "json", "enrichment", "--all", "-q"])

        assert json.loads(result.stdout)["help"] == [expected]

    def test_markdown_output_has_no_help_block(self):
        result = runner.invoke(app, ["--format", "markdown", "enrichment", "--all"])

        assert "missing-yields" in result.stdout
        assert "help[" not in result.stdout
        assert "docvet fix" not in result.stdout

    def test_output_file_report_has_no_help_block(self, tmp_path: Path):
        report = tmp_path / "report.txt"

        result = runner.invoke(
            app,
            ["--format", "terminal", "--output", str(report), "enrichment", "--all"],
        )

        assert "missing-yields" in report.read_text()
        assert "help[" not in report.read_text()
        assert "help[" not in result.stdout

    def test_empty_changed_files_selection_suggests_all(self):
        result = runner.invoke(app, ["enrichment"])

        assert result.exit_code == 0
        assert result.stdout == f"help[1]:\n  {_WIDEN}\n"

    def test_empty_selection_json_carries_the_same_hint(self):
        result = runner.invoke(app, ["--format", "json", "enrichment"])

        payload = json.loads(result.stdout)
        assert payload["findings"] == []
        assert payload["help"] == [_WIDEN]

    def test_clean_run_prints_nothing_on_stdout(self):
        result = runner.invoke(app, ["coverage", "--all"])

        assert result.exit_code == 0
        assert result.stdout == ""

    def test_clean_run_json_has_empty_help_array(self):
        result = runner.invoke(app, ["--format", "json", "coverage", "--all"])

        payload = json.loads(result.stdout)
        assert payload["findings"] == []
        assert payload["help"] == []

    def test_fix_dry_run_does_not_suggest_itself(self):
        result = runner.invoke(app, ["fix", "--dry-run", "--all"])

        assert "docvet fix --dry-run" not in result.stdout
