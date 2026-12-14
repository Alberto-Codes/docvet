#!/usr/bin/env bash
# Install a built docvet wheel the way users do and check that it works.
#
# Usage: smoke-wheel.sh <wheel> [expected-version]
#
# Runs before upload in publish.yml and test-publish.yml. Two installs:
# the bare wheel, and the wheel with every extra, because an extra whose
# dependency range is wrong only fails once that extra is installed.
set -euo pipefail

WHEEL=$(realpath "$1")
EXPECTED_VERSION=${2:-}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# A package, not a loose file: the griffe check only loads directories
# that contain __init__.py. The docstring documents a parameter that does
# not exist so that griffe has something to report.
mkdir -p "$WORK/project/pkg"
printf '"""Sample package for the wheel smoke test."""\n' > "$WORK/project/pkg/__init__.py"
cat > "$WORK/project/pkg/sample.py" <<'PY'
"""Sample module for the wheel smoke test."""


def check(value):
    """Return the value unchanged.

    Args:
        value: Anything.
        missing: Not a parameter of this function.

    Returns:
        The same value.
    """
    return value
PY

echo "::group::Bare install"
uv venv --quiet --python 3.12 "$WORK/bare"
uv pip install --quiet --python "$WORK/bare/bin/python" "$WHEEL"
INSTALLED=$("$WORK/bare/bin/docvet" --version)
echo "Installed version: $INSTALLED"
if [ -n "$EXPECTED_VERSION" ] && [ "$INSTALLED" != "$EXPECTED_VERSION" ]; then
  echo "::error::Installed version '$INSTALLED' is not the expected '$EXPECTED_VERSION'"
  exit 1
fi
"$WORK/bare/bin/docvet" check --help > /dev/null
# A real run, not just --help: this is what catches a runtime dependency
# range that resolves but does not work.
(cd "$WORK/project" && "$WORK/bare/bin/docvet" enrichment pkg/sample.py)
echo "::endgroup::"

echo "::group::Install with every extra"
uv venv --quiet --python 3.12 "$WORK/extras"
uv pip install --quiet --python "$WORK/extras/bin/python" "${WHEEL}[griffe,lsp,mcp]"
"$WORK/extras/bin/python" - <<'PY'
import importlib.metadata as md

import griffe  # noqa: F401
from docvet._version import __version__
from docvet.lsp import server
from docvet.mcp import mcp_server

dist = md.distribution("docvet")
meta = dist.metadata

assert meta["License-Expression"] == "MIT", meta["License-Expression"]
# Anything else here is tooling that leaked into the published metadata.
extras = sorted(meta.get_all("Provides-Extra") or [])
assert extras == ["griffe", "lsp", "mcp"], extras
scripts = {ep.name: ep.value for ep in dist.entry_points if ep.group == "console_scripts"}
assert scripts == {"docvet": "docvet._entry:main"}, scripts
assert dist.version == __version__ == server.version, (dist.version, __version__, server.version)
assert mcp_server.name == "docvet", mcp_server.name
print(f"metadata, entry point and extras OK for {dist.version}")
PY
# Require the finding: a griffe check that silently loaded nothing would
# also exit 0.
GRIFFE_OUT=$(cd "$WORK/project" && "$WORK/extras/bin/docvet" griffe pkg/sample.py)
echo "$GRIFFE_OUT"
if [[ "$GRIFFE_OUT" != *"griffe-unknown-param"* ]]; then
  echo "::error::The griffe check did not report the unknown parameter in the sample"
  exit 1
fi
echo "::endgroup::"

echo "Wheel smoke test passed"
