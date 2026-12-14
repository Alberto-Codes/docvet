"""Console entry point with a fast path for version probes.

Agents and their harnesses run ``docvet --version`` constantly: to
confirm the tool is installed, to check whether a fix has shipped. The
full command graph imports typer and every check module, so this entry
point answers a bare version flag first and loads the CLI only when
something else was asked for.

Examples:
    Print the bare version without loading the command graph:

    ```bash
    $ docvet --version
    3.1.0
    ```

See Also:
    [`docvet._version`][]: Leaf module holding the version string.
    [`docvet.cli`][]: The typer application every other invocation runs.
"""

from __future__ import annotations

import sys

from docvet._version import __version__

__all__ = ["main"]

_VERSION_FLAGS = frozenset({"--version", "-V", "-v"})


def main() -> None:
    """Run docvet, answering a bare version flag before loading the CLI.

    Only a single version flag with no other arguments takes the fast
    path. Every other invocation, including a version flag combined
    with other arguments, is handed to the typer application so it
    stays the one owner of argument parsing. There ``--version`` and
    ``-V`` still print the version, while ``-v`` is an unknown option:
    ``docvet -v check`` must not skip the check and exit 0.

    Examples:
        Wire it up as the console script in ``pyproject.toml``:

        ```toml
        [project.scripts]
        docvet = "docvet._entry:main"
        ```
    """
    args = sys.argv[1:]
    if len(args) == 1 and args[0] in _VERSION_FLAGS:
        sys.stdout.write(f"{__version__}\n")
        return

    # Deferred so the version probe above never pays for typer or the
    # check modules.
    from docvet.cli import app

    app()
