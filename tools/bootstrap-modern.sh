#!/usr/bin/env bash
# Recreate the "modern harness": the integrated Python 3.12 environment
# the application is certified in, from pyproject.toml + uv.lock.
#
# Every pin (PyPI releases AND the git commits of the ecreall trio and
# satellites) comes from uv.lock: a given KuneAgi commit always rebuilds
# the same environment. Sibling checkouts (../dace, ../pontus,
# ../daceui), when present, are then overlaid *editable* — the
# cross-repo development workflow; set SIBLINGS=0 to ignore them (what
# a deployment wants). Idempotent; safe to re-run.
#
# Usage:
#   tools/bootstrap-modern.sh            # creates .venv312
#   VENV=/path/to/venv tools/bootstrap-modern.sh
#   SIBLINGS=0 tools/bootstrap-modern.sh # strictly the locked commits
#   .venv312/bin/python -m zope.testrunner --test-path=. -s novaideo
#
# Moving the pins is a separate, deliberate act:
#   uv lock --upgrade                        # everything allowed
#   uv lock --upgrade-package ecreall-dace   # one package / one git head
set -euo pipefail
cd "$(dirname "$0")/.."

VENV="${VENV:-.venv312}"
PYTHON="${PYTHON:-python3.12}"
SIBLINGS="${SIBLINGS:-1}"
command -v "$PYTHON" >/dev/null || PYTHON=python3

# --- uv: from PATH, else a private copy (never inside $VENV: the sync
# below removes whatever the lock does not list)
if command -v uv >/dev/null; then
    UV=uv
else
    echo "== uv not on PATH: installing a private copy in .uv/"
    [ -x .uv/bin/uv ] || { "$PYTHON" -m venv .uv && .uv/bin/pip -q install uv; }
    UV="$PWD/.uv/bin/uv"
fi

# --- the locked environment (fails if uv.lock lags pyproject.toml)
UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --locked --python "$PYTHON"
PY="$VENV/bin/python"

# --- the ecreall trio: editable siblings over the locked commits
if [ "$SIBLINGS" = 1 ]; then
    for name in dace pontus daceui; do
        if [ -d "../$name" ]; then
            echo "== $name: editable sibling (../$name)"
            "$UV" pip install -q --python "$PY" --no-deps -e "../$name"
        fi
    done
fi

# --- port the graphene-1 era stack in place (idempotent)
# locate WITHOUT importing: the era stack crashes on import until
# this very tool has patched it (bootstrap paradox)
SP=$("$PY" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")
"$PY" tools/patch_graphql1_py312.py \
    "$SP/graphql" "$SP/graphene" "$SP/graphql_relay" "$SP/promise"

echo
echo "Modern harness ready: $VENV"
echo "  $VENV/bin/python -m zope.testrunner --test-path=. -s novaideo"
