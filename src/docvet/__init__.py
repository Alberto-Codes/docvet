"""Docstring quality vetting for Python projects.

Provides a six-layer docstring quality model, implementing layers 3-6
(completeness, accuracy, rendering, and visibility). Use the ``docvet``
CLI command or import check functions programmatically.

Attributes:
    Finding: Re-exported from ``docvet.checks`` for convenience, and
        loaded on first access so importing the package stays cheap.
        It is listed by ``dir(docvet)`` from the start and becomes a
        plain module attribute once accessed.

Examples:
    Run all checks on changed files:

    ```bash
    $ docvet check
    ```

    Run all checks on the entire codebase:

    ```bash
    $ docvet check --all
    ```

See Also:
    [`docvet.checks`][]: Check modules and the Finding dataclass.
    [`docvet.cli`][]: CLI entry point and subcommands.
"""

from __future__ import annotations

# A plain name rather than ``typing.TYPE_CHECKING`` so importing the
# package stays free of imports: ``docvet --version`` loads this module.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from docvet.checks import Finding

__all__ = ["Finding"]


def __getattr__(name: str) -> object:
    """Resolve ``Finding`` on first access instead of at import time.

    Importing ``docvet.checks`` loads every check module, which a bare
    ``import docvet`` should not pay for. The resolved class is stored
    in the module namespace, so this runs at most once.

    Args:
        name: The attribute being looked up on the package.

    Returns:
        The ``Finding`` dataclass.

    Raises:
        AttributeError: If ``name`` is not an attribute of this package.
    """
    if name == "Finding":
        from docvet.checks import Finding

        # Cache it so later lookups, vars() and dir() see a plain attribute.
        globals()["Finding"] = Finding
        return Finding
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    """List the package's names, including the lazily loaded ``Finding``.

    Returns:
        The module's attribute names plus everything in ``__all__``, so
        tab completion and ``inspect.getmembers`` still find ``Finding``
        before its first access.
    """
    return sorted({*globals(), *__all__})
