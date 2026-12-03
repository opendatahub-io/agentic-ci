#!/bin/bash
# shell-utils.sh -- Shared shell utilities for agentic CI projects.
#
# Source this file to get colored output functions, dependency checking,
# and other common helpers.
#
# Usage:
#   source /path/to/shell-utils.sh

# Color constants
readonly AGENTIC_RED='\033[0;31m'
readonly AGENTIC_GREEN='\033[0;32m'
readonly AGENTIC_YELLOW='\033[1;33m'
readonly AGENTIC_BLUE='\033[0;34m'
readonly AGENTIC_CYAN='\033[0;36m'
readonly AGENTIC_NC='\033[0m'

# Colored output functions
print_step()    { echo -e "${AGENTIC_BLUE}▶ $1${AGENTIC_NC}"; }
print_success() { echo -e "${AGENTIC_GREEN}✓ $1${AGENTIC_NC}"; }
print_warning() { echo -e "${AGENTIC_YELLOW}⚠ $1${AGENTIC_NC}"; }
print_error()   { echo -e "${AGENTIC_RED}✗ $1${AGENTIC_NC}"; }
print_header()  { echo -e "${AGENTIC_CYAN}$1${AGENTIC_NC}"; }

# Check that all required commands are available.
# Usage: check_dependencies podman python3 git curl jq
check_dependencies() {
    local missing=()
    for cmd in "$@"; do
        command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
    done
    if [[ ${#missing[@]} -ne 0 ]]; then
        print_error "Missing dependencies: ${missing[*]}"
        return 1
    fi
}

# Print the Python interpreter that has agentic-ci importable.
# Prefers the interpreter behind the agentic-ci entry point (a uv tool venv
# in CI) and falls back to python3.
# Usage: PY="$(agentic_python)"
agentic_python() {
    local shim py
    shim="$(command -v agentic-ci 2>/dev/null || true)"
    if [[ -n "$shim" ]]; then
        py="$(sed -n '1s/^#!//p' "$shim")"
        if [[ -x "$py" ]] && "$py" -c "import agentic_ci" >/dev/null 2>&1; then
            echo "$py"
            return 0
        fi
    fi
    echo python3
}

# URL-encode a string for use in API paths.
urlencode() {
    python3 -c "import urllib.parse, sys; print(urllib.parse.quote(sys.argv[1], safe=''))" "$1"
}

# Print the tail of a routed-skill driver log when the driver failed.
# The e2e scripts redirect the driver's stdout and stderr to a log inside a
# temp directory that their cleanup trap removes, so the non-ROUTED_ evidence
# (routing fallback warnings, OTEL collector failures, tracebacks) has to
# reach the CI log here or the failure cause is lost.
# Usage: dump_routed_log_on_failure "$RC" "$ROUTED_LOG"
dump_routed_log_on_failure() {
    local rc="$1" log_file="$2"
    if [[ "$rc" -ne 0 ]]; then
        print_warning "Routed skill driver failed; warnings and tail of its log:"
        # The routing fallback and collector-failure warnings land mid-log,
        # before the agent stream, so a plain tail usually misses them.
        grep -iE "warn|error|traceback|fallback" "$log_file" | tail -n 25 || true
        tail -n 10 "$log_file" || true
    fi
}
