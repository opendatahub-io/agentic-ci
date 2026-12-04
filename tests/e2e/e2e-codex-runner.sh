#!/bin/bash
# shellcheck source=tests/images/shell-utils.sh
# e2e-codex-runner.sh -- End-to-end tests for the codex-runner image
# using agentic-ci.
#
# Builds are handled by the CI job; this script runs a test prompt via
# agentic-ci and verifies the output.
#
# Requires: python3, podman, agentic-ci
# Credentials: OPENAI_API_KEY
#
# Usage:
#   ./tests/e2e/e2e-codex-runner.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/../images/shell-utils.sh"

PASS=0
FAIL=0
TMPDIR_E2E="$(mktemp -d)"

cleanup() {
    agentic-ci stop --harness codex 2>/dev/null || true
    rm -rf "$TMPDIR_E2E"
    echo ""
    print_header "=== Results ==="
    print_success "Passed: $PASS"
    if [[ "$FAIL" -gt 0 ]]; then
        print_error "Failed: $FAIL"
        exit 1
    else
        print_success "All tests passed!"
    fi
}
trap cleanup EXIT

assert_ok() {
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then
        print_success "PASS: $desc"
        PASS=$((PASS + 1))
    else
        print_error "FAIL: $desc"
        FAIL=$((FAIL + 1))
    fi
}

assert_contains() {
    local desc="$1" output="$2" pattern="$3"
    # A here-string, not a pipe: with pipefail, grep -q exiting on an early
    # match kills echo with SIGPIPE on large output and fails the check.
    if grep -qi -- "$pattern" <<<"$output"; then
        print_success "PASS: $desc"
        PASS=$((PASS + 1))
    else
        print_error "FAIL: $desc -- expected '$pattern' in output"
        echo "  Got: ${output:0:200}"
        FAIL=$((FAIL + 1))
    fi
}

# Codex reports a model it has no bundled metadata for (a CLI older than the
# model) as an "error" item in its JSON stream, which the stream processor
# does not print, so check the raw stream tees the skill engine writes. With
# fallback metadata every spawn_agent call fails on the reasoning effort
# (RHAIFIRST-665).
assert_codex_model_known() {
    local desc="$1" workdir="$2" raw="" file
    for file in "$workdir/_run/classifier-output.txt" "$workdir/agent-output.txt"; do
        if [[ -f "$file" ]]; then
            raw+="$(cat "$file")"$'\n'
        fi
    done
    assert_contains "$desc: raw Codex stream captured" "$raw" '"type":"thread.started"'
    # A here-string, not a pipe, as in assert_contains.
    if grep -q -- 'Model metadata for [^ ]* not found' <<<"$raw"; then
        print_error "FAIL: $desc: Codex has no metadata for the model"
        grep -o -- 'Model metadata for [^ ]* not found' <<<"$raw" | sort -u | sed 's/^/  /' || true
        FAIL=$((FAIL + 1))
    else
        print_success "PASS: $desc: Codex knows the model"
        PASS=$((PASS + 1))
    fi
}

# -- Preflight ---------------------------------------------------------------
print_header "=== Preflight checks ==="
check_dependencies python3 podman agentic-ci

print_header "=== Component versions ==="
echo "  agentic-ci: $(agentic-ci --version 2>&1 || echo unknown)"
echo "  podman:     $(podman --version 2>&1 || echo unknown)"

IMAGE="${CODEX_CONTAINER_IMAGE:-localhost/codex-runner:latest}"

_has_creds() {
    [[ -n "${OPENAI_API_KEY:-}" ]]
}

if ! _has_creds; then
    echo ""
    print_warning "Skipping e2e tests (no credentials set)"
    print_warning "Set OPENAI_API_KEY"
    exit 0
fi

# -- Run Codex test -----------------------------------------------------------
print_header "=== agentic-ci run: Codex ==="

WORKDIR="$TMPDIR_E2E/run"
mkdir -p "$WORKDIR"

print_step "Running Codex via agentic-ci..."
RC=0
GITHUB_WORKSPACE="$WORKDIR" agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness codex \
    --workdir "$WORKDIR" \
    > "$TMPDIR_E2E/out.txt" 2>"$TMPDIR_E2E/err.txt" || RC=$?

assert_ok "container exited successfully" test "$RC" -eq 0
assert_ok "OTEL artifact exists" test -s "$WORKDIR/claude-otel.jsonl"
assert_contains "token totals persisted" \
    "$(cat "$WORKDIR/claude-otel.jsonl" 2>/dev/null || true)" "agentic_ci.codex.token.usage"
assert_contains "estimated cost persisted" \
    "$(cat "$WORKDIR/claude-otel.jsonl" 2>/dev/null || true)" "agentic_ci.codex.cost.usage"


COMBINED_OUTPUT="$(cat "$TMPDIR_E2E/out.txt" 2>/dev/null)$(cat "$TMPDIR_E2E/err.txt" 2>/dev/null)"
assert_ok "output captured" test -n "$COMBINED_OUTPUT"
assert_contains "default reasoning effort is logged" "$COMBINED_OUTPUT" "Reasoning effort.*high"
assert_contains "default sub-agent reasoning effort is logged" "$COMBINED_OUTPUT" "Sub-agent reasoning effort.*high"

if [[ -s "$TMPDIR_E2E/out.txt" ]]; then
    echo "--- output ---"
    head -20 "$TMPDIR_E2E/out.txt"
    echo "--- end output ---"
fi
if [[ -s "$TMPDIR_E2E/err.txt" ]]; then
    echo "--- stderr ---"
    head -20 "$TMPDIR_E2E/err.txt"
    echo "--- end stderr ---"
fi

# Stop the container before the next test
agentic-ci stop --harness codex 2>/dev/null || true

# -- Routed skill test --------------------------------------------------------
# run_routed_skill() is a Python API, so the driver script runs it against
# the podman backend: classifier run on the default model, then the skill on
# the routed tier (exercises the harness effort flag).
print_header "=== run_routed_skill: Codex (podman) ==="

WORKDIR="$TMPDIR_E2E/routed"
mkdir -p "$WORKDIR"

print_step "Running routed skill (codex, classifier)..."
ROUTED_LOG="$TMPDIR_E2E/routed-out.txt"
RC=0
"$(agentic_python)" "$SCRIPT_DIR/routed_skill_driver.py" \
    --backend podman --harness codex --image "$IMAGE" --workdir "$WORKDIR" \
    > "$ROUTED_LOG" 2>&1 || RC=$?

OUTPUT="$(cat "$ROUTED_LOG")"
assert_ok "routed: driver exited successfully" test "$RC" -eq 0
assert_contains "routed: classifier decided" "$OUTPUT" "source=classifier"
assert_contains "routed: verdict loaded" "$OUTPUT" "verdict_file=ok"
assert_contains "routed: root span carries routed model" "$OUTPUT" "root_span_model=ok"
grep "ROUTED_" "$ROUTED_LOG" || true
dump_routed_log_on_failure "$RC" "$ROUTED_LOG"
# The classifier runs on the default model, the skill on the routed tier.
assert_codex_model_known "routed" "$WORKDIR"

agentic-ci stop --harness codex 2>/dev/null || true

# -- Setup steps test ---------------------------------------------------------
print_header "=== agentic-ci run: setup steps (podman) ==="

WORKDIR="$TMPDIR_E2E/setup-steps"
mkdir -p "$WORKDIR/.agentic-ci"
cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

print_step "Running Codex with setup steps (podman, --allow-host-setup)..."
SETUP_LOG="$TMPDIR_E2E/setup-steps-out.txt"
# Host setup is opt-in and refused in CI, so the CI markers are unset here.
RC=0
env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
agentic-ci run \
    "Check if the file .setup-marker exists and contains 'setup-complete'. If yes, reply with only the word pong. If not, reply with only the word fail." \
    --allow-host-setup \
    --image "$IMAGE" \
    --harness codex \
    --workdir "$WORKDIR" \
    --no-otel \
    > "$SETUP_LOG" 2>&1 || RC=$?

OUTPUT="$(cat "$SETUP_LOG")"
assert_ok "setup-steps run exited successfully" test "$RC" -eq 0
assert_contains "setup-steps: marker file found by agent" "$OUTPUT" "pong"
assert_contains "setup-steps: deprecation warning logged" "$OUTPUT" \
    "WARNING: host setup (--allow-host-setup) is deprecated"

agentic-ci stop --harness codex 2>/dev/null || true

echo ""
print_header "=== All test sections complete ==="
