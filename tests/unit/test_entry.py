"""Tests for the console entry point and its version fast path."""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys

import pytest

from docvet import _entry
from docvet._version import __version__

pytestmark = pytest.mark.unit

# Modules the fast path exists to avoid. Each is imported by docvet.cli.
_HEAVY_MODULES = ("typer", "docvet.cli", "docvet.checks", "importlib.metadata")

_PROBE = """\
import sys
sys.argv = ["docvet", *{argv!r}]
from docvet._entry import main
main()
loaded = [name for name in {heavy!r} if name in sys.modules]
sys.stderr.write(",".join(loaded))
"""


def _run_entry(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run the entry point in a fresh interpreter and report heavy imports."""
    script = _PROBE.format(argv=argv, heavy=_HEAVY_MODULES)
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )


def test_version_matches_installed_package_metadata():
    assert __version__ == importlib.metadata.version("docvet")


@pytest.mark.parametrize("flag", ["--version", "-V", "-v"])
def test_main_with_lone_version_flag_prints_bare_version(flag):
    result = _run_entry([flag])

    assert result.returncode == 0
    assert result.stdout == f"{__version__}\n"


@pytest.mark.parametrize("flag", ["--version", "-V", "-v"])
def test_main_with_lone_version_flag_loads_no_heavy_modules(flag):
    result = _run_entry([flag])

    assert result.returncode == 0
    assert result.stderr == ""


def test_import_docvet_loads_no_heavy_modules():
    script = (
        "import sys, docvet\n"
        f"print([name for name in {_HEAVY_MODULES!r} if name in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "[]"


def test_docvet_finding_resolves_lazily_to_checks_finding():
    import docvet
    from docvet.checks import Finding

    assert docvet.Finding is Finding


def test_docvet_unknown_attribute_raises_attribute_error():
    import docvet

    with pytest.raises(AttributeError, match="no attribute 'nope'"):
        docvet.nope  # noqa: B018


@pytest.mark.parametrize(
    "argv",
    [["--version", "check"], ["check", "--version"], ["--help"], []],
    ids=["version-then-command", "command-then-version", "help", "no-args"],
)
def test_main_without_lone_version_flag_delegates_to_typer_app(mocker, argv):
    app = mocker.patch("docvet.cli.app")
    mocker.patch.object(sys, "argv", ["docvet", *argv])

    _entry.main()

    app.assert_called_once_with()


def test_main_with_lone_version_flag_does_not_call_typer_app(mocker, capsys):
    app = mocker.patch("docvet.cli.app")
    mocker.patch.object(sys, "argv", ["docvet", "--version"])

    _entry.main()

    app.assert_not_called()
    assert capsys.readouterr().out == f"{__version__}\n"


def test_version_flag_with_other_arguments_still_prints_bare_version():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from docvet._entry import main; main()",
            "--quiet",
            "-V",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == f"{__version__}\n"


@pytest.mark.parametrize(
    "argv",
    [["-v", "check", "--all"], ["--quiet", "-v"], ["--format", "json", "-v"]],
    ids=["before-command", "after-quiet", "after-format"],
)
def test_dash_v_with_other_arguments_is_a_usage_error_not_a_version(argv):
    result = subprocess.run(
        [sys.executable, "-c", "from docvet._entry import main; main()", *argv],
        capture_output=True,
        text=True,
        check=False,
    )

    # The error text is not matched: CI forces colour, which splits it
    # with ANSI codes. A usage error with no version is the contract.
    assert result.returncode == 2
    assert result.stdout == ""
    assert __version__ not in result.stderr


def test_dir_lists_finding_before_first_access():
    script = "import docvet; print('Finding' in dir(docvet))"
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )

    assert result.stdout.strip() == "True"


def test_finding_is_a_plain_module_attribute_after_first_access():
    script = (
        "import docvet\n"
        "before = 'Finding' in vars(docvet)\n"
        "docvet.Finding\n"
        "print(before, 'Finding' in vars(docvet), 'Finding' in dir(docvet))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )

    assert result.stdout.strip() == "False True True"


def test_dir_lists_finding_and_dunder_all_in_process():
    import docvet

    names = dir(docvet)

    assert "Finding" in names
    assert "__all__" in names
    assert names == sorted(names)
