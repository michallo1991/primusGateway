#!/usr/bin/env bash
# Install Primus Gateway into .venv (or the current Python) and run diagnostics.
set -euo pipefail

EXTRAS="all"
PYTHON="python3"
NO_VENV=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --extras)
      EXTRAS="${2:?missing value for --extras}"
      shift 2
      ;;
    --python)
      PYTHON="${2:?missing value for --python}"
      shift 2
      ;;
    --no-venv)
      NO_VENV=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [--extras minimal|docs|auth|all] [--python PYTHON] [--no-venv]
Creates .venv next to this script unless --no-venv is supplied, installs the
package in editable mode, and runs the local installation diagnostics.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

case "$EXTRAS" in
  minimal|docs|auth|all) ;;
  *) echo "--extras must be one of: minimal, docs, auth, all" >&2; exit 2 ;;
esac

cd "$(dirname "$0")"
SPEC="."
if [ "$EXTRAS" != "minimal" ]; then
  SPEC=".[$EXTRAS]"
fi

if [ "$NO_VENV" -eq 1 ]; then
  PY_EXE="$PYTHON"
  "$PY_EXE" -m pip install -e "$SPEC"
else
  if [ ! -x ".venv/bin/python" ]; then
    "$PYTHON" -m venv .venv
  fi
  PY_EXE=".venv/bin/python"
  "$PY_EXE" -m pip install -e "$SPEC"
fi

"$PY_EXE" -m primus_gateway --diagnose

if [ "$NO_VENV" -eq 1 ]; then
  LAUNCHER="$PYTHON"
else
  LAUNCHER="./.venv/bin/python"
fi

cat <<EOF

Primus Gateway is installed.
Next:
  $LAUNCHER -m primus_gateway --help
  $LAUNCHER -m primus_gateway --list-tools --repo /path/to/repo --allow README.md
  $LAUNCHER -m primus_gateway.tokens create --output ~/tokens.json --scopes read
  $LAUNCHER -m primus_gateway.desktop   # optional desktop panel (needs Tk)
See INSTALL.md for Google transports, REST/MCP setup and security notes.
EOF
