#!/bin/bash
# shellcheck source=tests/images/shell-utils.sh
# e2e-opencode-runner.sh -- End-to-end tests for the opencode-runner image
# using agentic-ci.
#
# Builds are handled by the CI job; this script runs a test prompt via
# agentic-ci and verifies the output.
#
# Requires: python3, podman, agentic-ci
# Credentials: GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS,
#              or ANTHROPIC_API_KEY
#
# Usage:
#   ./tests/e2e/e2e-opencode-runner.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/../images/shell-utils.sh"

PASS=0
FAIL=0
TMPDIR_E2E="$(mktemp -d)"

cleanup() {
    agentic-ci stop --harness opencode 2>/dev/null || true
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

# -- Preflight ---------------------------------------------------------------
print_header "=== Preflight checks ==="
check_dependencies python3 podman agentic-ci

print_header "=== Component versions ==="
echo "  agentic-ci: $(agentic-ci --version 2>&1 || echo unknown)"
echo "  podman:     $(podman --version 2>&1 || echo unknown)"

IMAGE="${OPENCODE_CONTAINER_IMAGE:-localhost/opencode-runner:latest}"

_has_creds() {
    [[ -n "${GCP_SERVICE_ACCOUNT_KEY:-}" ]] || \
    [[ -n "${GCLOUD_CREDENTIALS:-}" ]] || \
    [[ -n "${ANTHROPIC_API_KEY:-}" ]]
}

if ! _has_creds; then
    echo ""
    print_warning "Skipping e2e tests (no credentials set)"
    print_warning "Set GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS, or ANTHROPIC_API_KEY"
    exit 0
fi

# -- Run OpenCode test --------------------------------------------------------
print_header "=== agentic-ci run: OpenCode ==="

WORKDIR="$TMPDIR_E2E/run"
mkdir -p "$WORKDIR"

print_step "Running OpenCode via agentic-ci..."
RC=0
agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness opencode \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/out.txt" 2>"$TMPDIR_E2E/err.txt" || RC=$?

assert_ok "container exited successfully" test "$RC" -eq 0

COMBINED_OUTPUT="$(cat "$TMPDIR_E2E/out.txt" 2>/dev/null)$(cat "$TMPDIR_E2E/err.txt" 2>/dev/null)"
assert_ok "output captured" test -n "$COMBINED_OUTPUT"
assert_contains "default reasoning effort is logged" "$COMBINED_OUTPUT" "Reasoning effort.*high"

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

# -- Reasoning effort variant test --------------------------------------------
# opencode 2.x takes the variant as part of the model (model#variant); a
# non-default effort exercises that path end to end.
print_header "=== agentic-ci run: --effort max ==="

WORKDIR="$TMPDIR_E2E/effort"
mkdir -p "$WORKDIR"

print_step "Running OpenCode with --effort max..."
RC=0
agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness opencode \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    --effort max \
    > "$TMPDIR_E2E/effort-out.txt" 2>"$TMPDIR_E2E/effort-err.txt" || RC=$?

assert_ok "effort max: container exited successfully" test "$RC" -eq 0
EFFORT_OUTPUT="$(cat "$TMPDIR_E2E/effort-out.txt" 2>/dev/null)$(cat "$TMPDIR_E2E/effort-err.txt" 2>/dev/null)"
assert_contains "effort max: reasoning effort is logged" "$EFFORT_OUTPUT" "Reasoning effort.*max"

# Stop the container before the next test
agentic-ci stop --harness opencode 2>/dev/null || true

# -- Routed skill test --------------------------------------------------------
# run_routed_skill() is a Python API, so the driver script runs it against
# the podman backend: classifier run on the default model, then the skill on
# the routed tier (exercises the harness effort flag).
print_header "=== run_routed_skill: OpenCode (podman) ==="

WORKDIR="$TMPDIR_E2E/routed"
mkdir -p "$WORKDIR"

print_step "Running routed skill (opencode, classifier)..."
ROUTED_LOG="$TMPDIR_E2E/routed-out.txt"
RC=0
# The registry's low and medium OpenCode tiers use the deprecated
# google-vertex/claude-sonnet-4-5@20250929, and the routed run on it has
# failed on Vertex since 2026-10-08 while the default model still works.
# This test checks routing, not a model, so route both tiers to the default
# model. Remove the overrides once the registry tiers move to a supported
# model (RHAI-7286).
"$(agentic_python)" "$SCRIPT_DIR/routed_skill_driver.py" \
    --backend podman --harness opencode --image "$IMAGE" --workdir "$WORKDIR" \
    --model-tier low=google-vertex/claude-opus-4-6@default \
    --model-tier medium=google-vertex/claude-opus-4-6@default:high \
    > "$ROUTED_LOG" 2>&1 || RC=$?

OUTPUT="$(cat "$ROUTED_LOG")"
assert_ok "routed: driver exited successfully" test "$RC" -eq 0
assert_contains "routed: classifier decided" "$OUTPUT" "source=classifier"
assert_contains "routed: verdict loaded" "$OUTPUT" "verdict_file=ok"
assert_contains "routed: root span carries routed model" "$OUTPUT" "root_span_model=ok"
grep "ROUTED_" "$ROUTED_LOG" || true
dump_routed_log_on_failure "$RC" "$ROUTED_LOG"

agentic-ci stop --harness opencode 2>/dev/null || true

# -- AGENT_ENABLED_PLUGINS test -----------------------------------------------
print_header "=== agentic-ci run: AGENT_ENABLED_PLUGINS ==="

WORKDIR="$TMPDIR_E2E/plugins"
mkdir -p "$WORKDIR"

MANIFEST="/usr/local/share/agentic-ci/plugin-skills.manifest.json"
OC_FIRST_PLUGIN="$(podman run --rm --entrypoint "" "$IMAGE" python3 -c "
import json, pathlib
m = json.loads(pathlib.Path('$MANIFEST').read_text())
print(list(m.keys())[0])
")"
OC_EXPECTED_COUNT="$(podman run --rm --entrypoint "" "$IMAGE" python3 -c "
import json, pathlib
m = json.loads(pathlib.Path('$MANIFEST').read_text())
print(len(m['$OC_FIRST_PLUGIN']))
")"
print_step "Testing with AGENT_ENABLED_PLUGINS=$OC_FIRST_PLUGIN (expecting $OC_EXPECTED_COUNT skills)"

RC=0
AGENT_ENABLED_PLUGINS="$OC_FIRST_PLUGIN" \
agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness opencode \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/plugins-out.txt" 2>"$TMPDIR_E2E/plugins-err.txt" || RC=$?

assert_ok "plugin-filter run exited successfully" test "$RC" -eq 0

# Verify the container only has the wanted plugin's skills on disk.
# Run a fresh container with the same filtering to check the result.
OC_SKILL_COUNT="$(podman run --rm --entrypoint "" \
    -e OPENCODE_CONFIG_DIR=/home/agent-ci/.config/opencode \
    -e AGENT_ENABLED_PLUGINS="$OC_FIRST_PLUGIN" \
    -e AGENT_TOOL=opencode \
    "$IMAGE" bash -c "
        agentic-ci enable-plugins >/dev/null 2>&1
        find /home/agent-ci/.config/opencode/skills -maxdepth 2 -name SKILL.md | wc -l
    ")"
assert_ok "plugin-filter: only $OC_FIRST_PLUGIN skills remain (got $OC_SKILL_COUNT, expected $OC_EXPECTED_COUNT)" \
    test "$OC_SKILL_COUNT" -eq "$OC_EXPECTED_COUNT"

echo ""
print_header "=== All test sections complete ==="
