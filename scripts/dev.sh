#!/usr/bin/env bash
# Unix (macOS/Linux) developer helper for Cocoon.
#
# The Windows scripts (setup.ps1 / test.ps1 / run.ps1) remain the reference for
# the production deployment. This script mirrors their behavior so the backend
# and frontend can be developed and tested on Unix machines. Windows-only
# concerns (winget, Tailscale checks, Credential Manager) are out of scope;
# secrets fall back to the platform keyring or COCOON_* environment variables.
#
# Usage:
#   scripts/dev.sh setup [--skip-frontend]
#       Create ./.venv from requirements.lock, install the package in editable
#       mode, then install locked frontend dependencies.
#   scripts/dev.sh test [--skip-frontend]
#       Run the backend test suite, then build the production frontend.
#   scripts/dev.sh run [--port N] [--skip-frontend-build]
#       Build the frontend and serve Cocoon on 127.0.0.1.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PY="$ROOT/.venv/bin/python"
PNPM_VERSION="10.13.1"

say()  { printf '%s\n' "$*"; }
fail() { printf 'dev.sh: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

# pyproject.toml pins >=3.12,<3.13, matching requirements.lock.
find_python_312() {
  local candidate
  for candidate in python3.12 python3; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)' 2>/dev/null; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

require_venv() {
  [ -x "$VENV_PY" ] || fail "the virtual environment is missing; run scripts/dev.sh setup first"
}

pnpm_cmd() {
  if command -v pnpm >/dev/null 2>&1; then
    echo "pnpm"
  elif command -v corepack >/dev/null 2>&1; then
    echo "corepack pnpm"
  elif command -v npx >/dev/null 2>&1; then
    echo "npx -y pnpm@$PNPM_VERSION"
  else
    return 1
  fi
}

require_pnpm() {
  pnpm_cmd || fail "pnpm is unavailable; install Node.js 22.12+ with pnpm (npm install -g pnpm@$PNPM_VERSION), or pass the skip flag"
}

# Process environment wins over .env, matching Settings.from_env.
local_setting() {
  local name="$1" value=""
  value="$(printenv "$name" 2>/dev/null || true)"
  if [ -z "$value" ] && [ -f "$ROOT/.env" ]; then
    value="$(sed -n "s/^[[:space:]]*${name}[[:space:]]*=[[:space:]]*//p" "$ROOT/.env" \
      | tail -1 | sed -e "s/^[\"']//" -e "s/[\"']\$//")"
  fi
  printf '%s' "$value"
}

# The committed .env.example defaults COCOON_BACKUP_DIR to D:\CocoonBackups.
# On Unix that resolves to a directory literally named "D:\CocoonBackups"
# inside the repository, so substitute a sane home-directory default instead.
export_backup_dir() {
  local configured
  configured="$(local_setting COCOON_BACKUP_DIR)"
  case "$configured" in
    "" | [A-Za-z]:\\* | [A-Za-z]:/*)
      export COCOON_BACKUP_DIR="$HOME/CocoonBackups"
      say "note: COCOON_BACKUP_DIR is unset or a Windows path; using $COCOON_BACKUP_DIR"
      say "      (operations doc recommends a separate physical disk for real use)"
      ;;
  esac
}

cmd_setup() {
  local skip_frontend=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --skip-frontend) skip_frontend=1 ;;
      *) fail "unknown setup option: $1" ;;
    esac
    shift
  done

  if [ ! -x "$VENV_PY" ]; then
    local python
    python="$(find_python_312)" \
      || fail "Python 3.12.x was not found (macOS: brew install python@3.12)"
    say "Creating ./.venv with $python"
    "$python" -m venv "$ROOT/.venv"
  elif ! "$VENV_PY" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)' 2>/dev/null; then
    fail "./.venv is not Python 3.12; remove it and rerun setup"
  fi

  say "Installing locked backend dependencies"
  "$VENV_PY" -m pip install --quiet --upgrade pip
  "$VENV_PY" -m pip install --quiet -r "$ROOT/requirements.lock"
  "$VENV_PY" -m pip install --quiet -e "$ROOT" --no-deps --no-build-isolation

  if [ ! -f "$ROOT/.env" ]; then
    say "note: no .env found; defaults apply. Create one with: cp .env.example .env"
  fi

  if [ "$skip_frontend" -eq 0 ]; then
    local pnpm
    pnpm="$(require_pnpm)"
    say "Installing locked frontend dependencies ($pnpm)"
    (cd "$ROOT/frontend" && $pnpm install --frozen-lockfile)
  fi
  say "Setup complete."
}

cmd_test() {
  local skip_frontend=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --skip-frontend) skip_frontend=1 ;;
      *) fail "unknown test option: $1" ;;
    esac
    shift
  done

  require_venv
  (cd "$ROOT" && "$VENV_PY" -m pytest tests -q)

  if [ "$skip_frontend" -eq 0 ]; then
    local pnpm
    pnpm="$(require_pnpm)"
    (cd "$ROOT/frontend" && $pnpm build)
  fi
  say "All available checks passed."
}

cmd_run() {
  local port="" skip_build=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --port)
        [ $# -ge 2 ] || fail "--port requires a value"
        port="$2"
        shift
        ;;
      --skip-frontend-build) skip_build=1 ;;
      *) fail "unknown run option: $1" ;;
    esac
    shift
  done

  require_venv
  if [ -z "$port" ]; then
    port="$(local_setting COCOON_PORT)"
    port="${port:-8000}"
  fi
  case "$port" in *[!0-9]*|"") fail "port must be an integer between 1 and 65535" ;; esac
  [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || fail "port must be between 1 and 65535"

  if [ "$skip_build" -eq 0 ]; then
    local pnpm
    pnpm="$(require_pnpm)"
    (cd "$ROOT/frontend" && $pnpm build)
  fi

  export_backup_dir
  say "Cocoon: http://127.0.0.1:$port"
  say "Optional phone access inside your tailnet: tailscale serve --bg http://127.0.0.1:$port"
  say "Do not enable Tailscale Funnel or router port forwarding."
  cd "$ROOT"
  exec "$VENV_PY" -m uvicorn backend.cocoon.main:app --host 127.0.0.1 --port "$port"
}

[ $# -ge 1 ] || usage 1
command="$1"
shift
case "$command" in
  setup) cmd_setup "$@" ;;
  test) cmd_test "$@" ;;
  run) cmd_run "$@" ;;
  -h|--help|help) usage 0 ;;
  *) fail "unknown command: $command (expected setup, test, or run)" ;;
esac
