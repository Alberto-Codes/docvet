"""Tests for next-step hints in check output."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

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


def _steps(
    *,
    command: str = "check",
    mode: DiscoveryMode | None = DiscoveryMode.ALL,
    files: list[str] | None = None,
    scaffoldable: int = 0,
    file_count: int = 1,
    unavailable: list[UnavailableCheck] | None = None,
    global_args: str = "",
    command_args: str = "",
    incomplete: bool = False,
) -> list[str]:
    return build_next_steps(
        command=command,
        mode=mode,
        files=files,
        scaffoldable=scaffoldable,
        file_count=file_count,
        unavailable=unavailable or [],
        global_args=global_args,
        command_args=command_args,
        incomplete=incomplete,
    )


_FIX_ALL = "Run `docvet fix --dry-run --all` to preview scaffolds for 1 missing section"
_WIDEN = (
    "Run `docvet enrichment --all` to vet every file"
    " instead of only files changed since the last commit"
)


def _unavailable(
    check: str = "griffe", *, blocking: bool = True, configured_gate: bool = True
) -> UnavailableCheck:
    return UnavailableCheck(
        check=check,
        reason="why",
        remedy="do this",
        blocking=blocking,
        configured_gate=configured_gate,
    )


class TestBuildNextSteps:
    def test_clean_run_produces_no_hints(self):
        assert _steps() == []

    def test_one_scaffoldable_section_suggests_fix_dry_run(self):
        assert _steps(scaffoldable=1) == [_FIX_ALL]

    def test_several_scaffoldable_sections_are_counted_in_the_plural(self):
        expected = (
            "Run `docvet fix --dry-run --all` to preview scaffolds"
            " for 2 missing sections"
        )
        assert _steps(scaffoldable=2) == [expected]

    @pytest.mark.parametrize(
        ("mode", "files", "expected_scope"),
        [
            (DiscoveryMode.ALL, None, " --all"),
            (DiscoveryMode.STAGED, None, " --staged"),
            (DiscoveryMode.DIFF, None, ""),
            (DiscoveryMode.FILES, ["a.py", "my dir/b.py"], " a.py 'my dir/b.py'"),
            (DiscoveryMode.FILES, ["1.py", "2.py", "3.py"], " 1.py 2.py 3.py"),
            (DiscoveryMode.FILES, ["1.py", "2.py", "3.py", "4.py"], " <files>"),
            (DiscoveryMode.FILES, ["a.py", "-x.py"], " -- a.py -x.py"),
            (DiscoveryMode.FILES, [], ""),
            (None, None, ""),
        ],
        ids=[
            "all",
            "staged",
            "diff",
            "files-quoted",
            "three",
            "four",
            "leading-dash",
            "no-readable-files",
            "unknown",
        ],
    )
    def test_fix_hint_carries_the_file_selection_forward(
        self, mode, files, expected_scope
    ):
        hints = _steps(mode=mode, files=files, scaffoldable=1)

        expected = (
            f"Run `docvet fix --dry-run{expected_scope}` to preview scaffolds"
            " for 1 missing section"
        )
        assert hints == [expected]

    def test_fix_command_does_not_suggest_itself(self):
        assert _steps(command="fix", scaffoldable=1) == []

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

    @pytest.mark.parametrize("mode", [DiscoveryMode.DIFF, DiscoveryMode.STAGED])
    def test_fix_is_never_told_to_widen_to_all(self, mode):
        assert _steps(command="fix", mode=mode, file_count=0) == []

    @pytest.mark.parametrize("mode", [DiscoveryMode.ALL, DiscoveryMode.FILES, None])
    def test_empty_wide_selection_produces_no_hints(self, mode):
        assert _steps(mode=mode, file_count=0) == []

    def test_empty_selection_with_input_failure_produces_no_hints(self):
        hints = _steps(mode=DiscoveryMode.DIFF, file_count=0, incomplete=True)

        assert hints == []

    def test_non_empty_narrow_selection_does_not_suggest_all(self):
        assert _steps(mode=DiscoveryMode.DIFF, file_count=2) == []

    def test_global_args_precede_the_subcommand_in_every_suggestion(self):
        hints = _steps(
            mode=DiscoveryMode.STAGED,
            scaffoldable=1,
            global_args=" --config 'my cfg/pyproject.toml' --format json",
        )

        expected = (
            "Run `docvet --config 'my cfg/pyproject.toml' --format json fix"
            " --dry-run --staged` to preview scaffolds for 1 missing section"
        )
        assert hints == [expected]

    def test_command_args_are_repeated_when_the_same_command_is_suggested(self):
        hints = _steps(
            command="freshness",
            mode=DiscoveryMode.DIFF,
            file_count=0,
            command_args=" --mode drift",
        )

        expected = (
            "Run `docvet freshness --mode drift --all` to vet every file"
            " instead of only files changed since the last commit"
        )
        assert hints == [expected]

    def test_command_args_are_not_added_to_the_fix_suggestion(self):
        hints = _steps(
            command="freshness", scaffoldable=1, command_args=" --mode drift"
        )

        assert hints == [_FIX_ALL]

    @pytest.mark.parametrize(
        ("blocking", "configured_gate"),
        [(True, True), (False, True), (True, False)],
        ids=["blocking-gate", "opted-out-gate", "blocking-only"],
    )
    def test_gated_unavailable_check_reports_reason_and_remedy(
        self, blocking, configured_gate
    ):
        check = _unavailable(blocking=blocking, configured_gate=configured_gate)

        assert _steps(unavailable=[check]) == [
            "The griffe check did not run (why): do this"
        ]

    def test_ungated_unavailable_check_produces_no_hints(self):
        check = _unavailable(blocking=False, configured_gate=False)

        assert _steps(unavailable=[check]) == []

    def test_hints_are_ordered_and_capped(self):
        unavailable = [
            _unavailable(name) for name in ("presence", "griffe", "freshness")
        ]

        hints = _steps(scaffoldable=1, unavailable=unavailable)

        assert len(hints) == MAX_HINTS == 3
        assert hints[0] == _FIX_ALL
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


@pytest.mark.usefixtures("project")
class TestHintsInCommandOutput:
    def test_terminal_findings_end_with_help_block(self):
        result = runner.invoke(app, ["enrichment", "--all"])

        assert "missing-yields" in result.stdout
        assert result.stdout.endswith(f"recommended)\n\nhelp[1]:\n  {_FIX_ALL}\n")

    def test_hint_counts_only_sections_fix_would_insert(self):
        result = runner.invoke(app, ["--format", "json", "enrichment", "--all"])
        payload = json.loads(result.stdout)
        mapped = [f for f in payload["findings"] if f["rule"] in RULE_TO_SECTION]
        preview = runner.invoke(app, ["fix", "--dry-run", "--all"])

        # Module-level findings map to a section but are never scaffolded.
        assert len(mapped) > 1
        assert len(payload["help"]) == 1
        assert payload["help"][0].endswith("scaffolds for 1 missing section")
        assert "(1 sections scaffolded)" in preview.stderr

    def test_no_fix_hint_once_fix_has_nothing_left_to_scaffold(self):
        applied = runner.invoke(app, ["fix", "--all"])
        assert applied.exit_code == 0

        result = runner.invoke(app, ["--format", "json", "enrichment", "--all"])
        payload = json.loads(result.stdout)
        preview = runner.invoke(app, ["fix", "--dry-run", "--all"])

        assert any(f["rule"] in RULE_TO_SECTION for f in payload["findings"])
        assert payload["help"] == []
        assert "No fixes needed" in preview.stderr

    def test_explicit_file_is_carried_into_the_hint(self):
        result = runner.invoke(app, ["enrichment", "pkg/mod.py"])

        assert result.stdout.endswith(
            "help[1]:\n  Run `docvet fix --dry-run pkg/mod.py` to preview"
            " scaffolds for 1 missing section\n"
        )

    def test_unreadable_explicit_file_is_not_carried_into_the_hint(self):
        result = runner.invoke(
            app, ["--format", "json", "enrichment", "pkg/mod.py", "nope.py"]
        )

        payload = json.loads(result.stdout)
        assert payload["run"]["status"] == "incomplete"
        assert payload["help"] == [
            (
                "Run `docvet --format json fix --dry-run pkg/mod.py` to preview"
                " scaffolds for 1 missing section"
            )
        ]

    def test_quiet_drops_help_block_from_terminal_output(self):
        result = runner.invoke(app, ["enrichment", "--all", "-q"])

        assert "missing-yields" in result.stdout
        assert "help[" not in result.stdout

    def test_json_hint_repeats_the_format_option(self):
        result = runner.invoke(app, ["--format", "json", "enrichment", "--all"])

        assert json.loads(result.stdout)["help"] == [
            (
                "Run `docvet --format json fix --dry-run --all` to preview"
                " scaffolds for 1 missing section"
            )
        ]

    def test_json_keeps_help_array_under_quiet(self):
        result = runner.invoke(app, ["--format", "json", "enrichment", "--all", "-q"])

        assert len(json.loads(result.stdout)["help"]) == 1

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

    def test_empty_selection_json_carries_the_same_hint_with_format(self):
        result = runner.invoke(app, ["--format", "json", "enrichment"])

        payload = json.loads(result.stdout)
        assert payload["findings"] == []
        assert payload["help"] == [
            (
                "Run `docvet --format json enrichment --all` to vet every file"
                " instead of only files changed since the last commit"
            )
        ]

    def test_empty_selection_hint_keeps_the_freshness_mode(self):
        result = runner.invoke(app, ["freshness", "--mode", "drift"])

        assert result.stdout == (
            "help[1]:\n  Run `docvet freshness --mode drift --all` to vet every"
            " file instead of only files changed since the last commit\n"
        )

    def test_empty_selection_hint_omits_the_default_freshness_mode(self):
        result = runner.invoke(app, ["freshness"])

        assert "Run `docvet freshness --all`" in result.stdout

    @pytest.mark.parametrize(
        "args", [["fix", "--dry-run"], ["fix"]], ids=["dry-run", "write"]
    )
    def test_fix_with_nothing_changed_prints_no_hint(self, args):
        result = runner.invoke(app, args)

        assert result.exit_code == 0
        assert result.stdout == ""

    def test_fix_with_nothing_changed_has_empty_json_help(self):
        result = runner.invoke(app, ["--format", "json", "fix", "--dry-run"])

        assert json.loads(result.stdout)["help"] == []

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


_SPHINX = '[project]\nname = "p"\n\n[tool.docvet]\nsrc-root = "."\ndocstring-style = "sphinx"\n'


class TestUnavailableCheckHints:
    def test_ungated_skipped_check_prints_no_hint(self, project: Path):
        (project / "pyproject.toml").write_text(_SPHINX)

        result = runner.invoke(app, ["--format", "json", "griffe", "--all"])

        payload = json.loads(result.stdout)
        assert [u["check"] for u in payload["run"]["unavailable_checks"]] == ["griffe"]
        assert payload["help"] == []

    def test_gated_unavailable_check_prints_its_remedy(self, project: Path):
        (project / "pyproject.toml").write_text(_SPHINX + 'fail-on = ["griffe"]\n')

        result = runner.invoke(app, ["--format", "json", "griffe", "--all"])

        payload = json.loads(result.stdout)
        assert result.exit_code == 1
        assert len(payload["help"]) == 1
        assert payload["help"][0].startswith("The griffe check did not run (")
        assert payload["help"][0].endswith("or drop griffe from fail-on")
