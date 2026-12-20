#!/usr/bin/env bash
# Pull the latest changes, reinstall bluestreamer via uv using the Python version
# from .python-version, and restart the systemd --user service if installed.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$PWD}")" && pwd)"
PY_VERSION_FILE="$SCRIPT_DIR/.python-version"
DRY_RUN=0
SKIP_PULL=0
SKIP_RESTART=0

usage() {
    cat <<'EOF'
Usage: update.sh [OPTIONS]

Update bluestreamer from this local checkout:
  1. Run 'git pull --ff-only' (skip with --skip-pull).
  2. Read Python version from .python-version and run:
       uv tool install --python <version> --editable --force <repo>
  3. Restart bluestreamer.service if installed (skip with --skip-restart).

Options:
  --dry-run       Show commands without executing them.
  --skip-pull     Do not run 'git pull --ff-only'.
  --skip-restart  Do not restart bluestreamer.service.
  -h, --help      Show this help message.
EOF
}

die() { printf 'Error: %s\n' "$1" >&2; exit 1; }
info() { printf '==> %s\n' "$1"; }
note() { printf '    %s\n' "$1"; }

run() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '    [dry-run] %s\n' "$*"
        return 0
    fi
    "$@"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --skip-pull)
            SKIP_PULL=1
            shift
            ;;
        --skip-restart)
            SKIP_RESTART=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (see --help)"
            ;;
    esac
done

command -v uv >/dev/null 2>&1 || die "uv not found on PATH."
[[ -f "$SCRIPT_DIR/pyproject.toml" ]] || die "pyproject.toml not found in $SCRIPT_DIR."

# 1. Pull latest changes (before reading .python-version so version bumps apply in one run)
if [[ "$SKIP_PULL" -eq 1 ]]; then
    info "Skipping git pull (--skip-pull)."
else
    info "Pulling latest changes in $SCRIPT_DIR"
    run git -C "$SCRIPT_DIR" pull --ff-only
fi

# 2. Read target Python version from .python-version
[[ -r "$PY_VERSION_FILE" ]] || die ".python-version not found at $PY_VERSION_FILE."
PYTHON_VERSION="$(grep -vE '^[[:space:]]*(#|$)' "$PY_VERSION_FILE" | head -n1 | tr -d '[:space:]')"
[[ -n "$PYTHON_VERSION" ]] || die ".python-version is empty."

info "Installing bluestreamer (editable) with Python $PYTHON_VERSION"
run uv tool install --python "$PYTHON_VERSION" --editable --force "$SCRIPT_DIR"

# 3. Restart systemd --user service if installed
SERVICE_FILE="$HOME/.config/systemd/user/bluestreamer.service"
if [[ "$SKIP_RESTART" -eq 1 ]]; then
    info "Skipping service restart (--skip-restart)."
elif [[ ! -f "$SERVICE_FILE" ]]; then
    note "bluestreamer.service not installed; skipping restart."
elif ! command -v systemctl >/dev/null 2>&1; then
    note "systemctl not found; skipping restart."
else
    info "Restarting bluestreamer.service"
    run systemctl --user restart bluestreamer.service
    if [[ "$DRY_RUN" -eq 0 ]]; then
        systemctl --user status bluestreamer.service --no-pager --lines=5 || true
    fi
fi

info "Update complete (Python $PYTHON_VERSION)."
