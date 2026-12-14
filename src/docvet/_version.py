"""The docvet version, in a module that imports nothing else from docvet.

``docvet --version`` is answered from this module before the command
graph loads, so it must stay a leaf: importing it may not pull in typer,
the check modules, or package metadata. Release tooling rewrites the
version string on each release.

Attributes:
    __version__: The released docvet version, e.g. ``"3.1.0"``.

Examples:
    Read the version without loading the CLI:

    ```python
    from docvet._version import __version__

    print(__version__)
    ```

See Also:
    [`docvet._entry`][]: Console entry point that prints this version.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "3.3.0"  # x-release-please-version
