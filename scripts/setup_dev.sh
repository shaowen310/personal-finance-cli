#!/bin/bash
set -e

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

VENV_PYTHON=""
NO_UV=0
for arg in "$@"; do
    case "$arg" in
        --no-uv) NO_UV=1 ;;
        *) VENV_PYTHON="$arg" ;;
    esac
done

if [[ -z "$VENV_PYTHON" ]]; then
    echo "Usage: $0 <venv-python-or-dir> [--no-uv]" >&2
    exit 1
fi

if [[ -d "$VENV_PYTHON" ]]; then
    if [[ -x "$VENV_PYTHON/python" ]]; then
        PYTHON_EXE="$VENV_PYTHON/python"
    elif [[ -x "$VENV_PYTHON/python.exe" ]]; then
        PYTHON_EXE="$VENV_PYTHON/python.exe"
    else
        echo "No python executable found in $VENV_PYTHON" >&2
        exit 1
    fi
else
    PYTHON_EXE="$VENV_PYTHON"
fi

if [[ ! -x "$PYTHON_EXE" ]]; then
    echo "Python executable not found or not executable: $VENV_PYTHON" >&2
    exit 1
fi

if command -v uv >/dev/null 2>&1 && [[ "$NO_UV" -eq 0 ]]; then
    USE_UV=1
else
    USE_UV=0
fi

echo "Installing all packages in development mode (repo: $REPO_ROOT)..."
echo "Installing into $PYTHON_EXE..."
if [[ "$USE_UV" -eq 1 ]]; then
    echo "Using uv pip for installs (--no-uv to use the venv's pip)."
else
    echo "Using the venv's pip for installs."
fi

install_pkg() {
    local label="$1"
    shift
    echo "Installing $label..."
    if [[ "$USE_UV" -eq 1 ]]; then
        uv pip install --python "$PYTHON_EXE" "$@"
    else
        "$PYTHON_EXE" -m pip install "$@"
    fi
}

install_pkg "pytest" pytest
install_pkg "pytest-cov" pytest-cov
install_pkg "pfa-ir-schema (leaf dependency, must go first)" -e "$REPO_ROOT/packages/pfa-ir-schema"
install_pkg "pfa-fx (leaf FX dependency)" -e "$REPO_ROOT/packages/pfa-fx"
install_pkg "pfa-ir-verifier" -e "$REPO_ROOT/packages/pfa-ir-verifier"
install_pkg "pfa-parser" -e "$REPO_ROOT/packages/pfa-parser"
install_pkg "pfa-ir-consolidator" -e "$REPO_ROOT/packages/pfa-ir-consolidator"
install_pkg "pfa-analysis" -e "$REPO_ROOT/packages/pfa-analysis"
install_pkg "pfa-cli" -e "$REPO_ROOT/apps/pfa-cli"

echo ""
echo "All packages installed into $PYTHON_EXE."
echo "Activate the venv and run: pfa --help"
