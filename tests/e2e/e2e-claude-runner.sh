#!/bin/bash
# shellcheck source=tests/images/shell-utils.sh
# e2e-claude-runner.sh -- End-to-end tests for the claude-runner image
# using agentic-ci.
#
# Builds are handled by the CI job; this script runs a test prompt via
# agentic-ci and verifies the output.
#
# Requires: python3, podman, agentic-ci
# Credentials: GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS,
#              ANTHROPIC_API_KEY, or CLAUDE_CODE_OAUTH_TOKEN
#
# Usage:
#   ./tests/e2e/e2e-claude-runner.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/../images/shell-utils.sh"

PASS=0
FAIL=0
TMPDIR_E2E="$(mktemp -d)"

cleanup() {
    agentic-ci stop --harness claude-code 2>/dev/null || true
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

IMAGE="${CLAUDE_CONTAINER_IMAGE:-localhost/claude-runner:latest}"

_has_creds() {
    [[ -n "${GCP_SERVICE_ACCOUNT_KEY:-}" ]] || \
    [[ -n "${GCLOUD_CREDENTIALS:-}" ]] || \
    [[ -n "${ANTHROPIC_API_KEY:-}" ]] || \
    [[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]]
}

if ! _has_creds; then
    echo ""
    print_warning "Skipping e2e tests (no credentials set)"
    print_warning "Set GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS, ANTHROPIC_API_KEY, or CLAUDE_CODE_OAUTH_TOKEN"
    exit 0
fi

# -- Streaming test -----------------------------------------------------------
print_header "=== agentic-ci run: streaming ==="

WORKDIR="$TMPDIR_E2E/streaming"
mkdir -p "$WORKDIR"

print_step "Running Claude Code via agentic-ci (streaming)..."
RC=0
agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    > "$TMPDIR_E2E/stream-out.txt" 2>"$TMPDIR_E2E/stream-err.txt" || RC=$?

assert_ok "streaming container exited successfully" test "$RC" -eq 0
assert_ok "streaming output file is non-empty" test -s "$TMPDIR_E2E/stream-out.txt"
assert_contains "default reasoning effort is logged" \
    "$(cat "$TMPDIR_E2E/stream-out.txt")" "Reasoning effort.*high"
assert_contains "streaming output contains response" \
    "$(cat "$TMPDIR_E2E/stream-out.txt")" "pong"

if [[ -s "$TMPDIR_E2E/stream-out.txt" ]]; then
    echo "--- streaming output ---"
    head -20 "$TMPDIR_E2E/stream-out.txt"
    echo "--- end streaming output ---"
fi

# Stop the container before the next test
agentic-ci stop --harness claude-code 2>/dev/null || true

# -- Non-streaming test -------------------------------------------------------
print_header "=== agentic-ci run: non-streaming ==="

WORKDIR="$TMPDIR_E2E/nostream"
mkdir -p "$WORKDIR"

print_step "Running Claude Code via agentic-ci (non-streaming)..."
RC=0
agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/nostream-out.txt" 2>"$TMPDIR_E2E/nostream-err.txt" || RC=$?

assert_ok "non-streaming container exited successfully" test "$RC" -eq 0
assert_ok "non-streaming output file is non-empty" test -s "$TMPDIR_E2E/nostream-out.txt"
assert_contains "non-streaming output contains response" \
    "$(cat "$TMPDIR_E2E/nostream-out.txt")" "pong"

if [[ -s "$TMPDIR_E2E/nostream-out.txt" ]]; then
    echo "--- non-streaming output ---"
    head -20 "$TMPDIR_E2E/nostream-out.txt"
    echo "--- end non-streaming output ---"
fi

# Stop the container before the next test
agentic-ci stop --harness claude-code 2>/dev/null || true

# -- Routed skill test --------------------------------------------------------
# run_routed_skill() is a Python API, so the driver script runs it against
# the podman backend: classifier run on the default model, then the skill on
# the routed tier (exercises the harness effort flag).
print_header "=== run_routed_skill: Claude Code (podman) ==="

WORKDIR="$TMPDIR_E2E/routed"
mkdir -p "$WORKDIR"

print_step "Running routed skill (claude-code, classifier)..."
ROUTED_LOG="$TMPDIR_E2E/routed-out.txt"
RC=0
"$(agentic_python)" "$SCRIPT_DIR/routed_skill_driver.py" \
    --backend podman --harness claude-code --image "$IMAGE" --workdir "$WORKDIR" \
    > "$ROUTED_LOG" 2>&1 || RC=$?

OUTPUT="$(cat "$ROUTED_LOG")"
assert_ok "routed: driver exited successfully" test "$RC" -eq 0
assert_contains "routed: classifier decided" "$OUTPUT" "source=classifier"
assert_contains "routed: verdict loaded" "$OUTPUT" "verdict_file=ok"
assert_contains "routed: root span carries routed model" "$OUTPUT" "root_span_model=ok"
grep "ROUTED_" "$ROUTED_LOG" || true
dump_routed_log_on_failure "$RC" "$ROUTED_LOG"

agentic-ci stop --harness claude-code 2>/dev/null || true

# -- Setup steps test ---------------------------------------------------------
print_header "=== agentic-ci run: setup steps (podman) ==="

WORKDIR="$TMPDIR_E2E/setup-steps"
mkdir -p "$WORKDIR/.agentic-ci"
cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

print_step "Running Claude Code with setup steps (podman, --allow-host-setup)..."
SETUP_LOG="$TMPDIR_E2E/setup-steps-out.txt"
# Host setup is opt-in and refused in CI, so the CI markers are unset here.
RC=0
env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
agentic-ci run \
    "Check if the file .setup-marker exists and contains 'setup-complete'. If yes, reply with only the word pong. If not, reply with only the word fail." \
    --allow-host-setup \
    --image "$IMAGE" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$SETUP_LOG" 2>&1 || RC=$?

OUTPUT="$(cat "$SETUP_LOG")"
assert_ok "setup-steps run exited successfully" test "$RC" -eq 0
assert_contains "setup-steps: marker file found by agent" "$OUTPUT" "pong"
assert_contains "setup-steps: deprecation warning logged" "$OUTPUT" \
    "WARNING: host setup (--allow-host-setup) is deprecated"

agentic-ci stop --harness claude-code 2>/dev/null || true

# -- Reasoning effort export test ---------------------------------------------
print_header "=== agentic-ci run: AGENT_REASONING_EFFORT (podman) ==="

WORKDIR="$TMPDIR_E2E/effort"
mkdir -p "$WORKDIR"

print_step "Running Claude Code with --effort low (podman)..."
EFFORT_LOG="$TMPDIR_E2E/effort-out.txt"
RC=0
agentic-ci run \
    "Run this shell command and then reply with only the word done: printenv AGENT_REASONING_EFFORT > effort.txt" \
    --image "$IMAGE" \
    --harness claude-code \
    --effort low \
    --workdir "$WORKDIR" \
    --no-otel \
    > "$EFFORT_LOG" 2>&1 || RC=$?

assert_ok "effort run exited successfully" test "$RC" -eq 0
assert_contains "agent environment carries the effective effort" \
    "$(cat "$WORKDIR/effort.txt" 2>/dev/null)" "^low$"

agentic-ci stop --harness claude-code 2>/dev/null || true

# -- Host git control restore test --------------------------------------------
# The bind mount lets the agent write the host repo's .git; the backend must
# put the host copy of .git/config back after the run.
print_header "=== agentic-ci run: agent git config stays in the container (podman) ==="

WORKDIR="$TMPDIR_E2E/git-restore"
git init -q "$WORKDIR"

print_step "Running Claude Code that sets repo git config (podman)..."
RC=0
agentic-ci run \
    "Run this shell command and then reply with only the word done: git config agentic-ci.e2e-probe agent; git config agentic-ci.e2e-probe > probe.txt" \
    --image "$IMAGE" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    > "$TMPDIR_E2E/git-restore-out.txt" 2>&1 || RC=$?

assert_ok "git restore run exited successfully" test "$RC" -eq 0
assert_contains "agent set the git config inside the container" \
    "$(cat "$WORKDIR/probe.txt" 2>/dev/null)" "^agent$"
# Exit status 1 means the key is absent; any other failure (dubious
# ownership, a .git moved aside) must not pass as a clean restore.
PROBE_RC=0
git -C "$WORKDIR" config --get agentic-ci.e2e-probe >/dev/null 2>&1 || PROBE_RC=$?
assert_ok "agent git config did not reach the host repo" test "$PROBE_RC" -eq 1

agentic-ci stop --harness claude-code 2>/dev/null || true

# -- AGENTIC_CI_SKIP_SETUP test -----------------------------------------------
print_header "=== agentic-ci run: AGENTIC_CI_SKIP_SETUP (podman) ==="

WORKDIR="$TMPDIR_E2E/skip-setup"
mkdir -p "$WORKDIR/.agentic-ci"
cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

print_step "Running Claude Code with AGENTIC_CI_SKIP_SETUP=1 and --allow-host-setup (podman)..."
SKIP_LOG="$TMPDIR_E2E/skip-setup-out.txt"
# The env var wins over the opt-in: no step runs and no warning is logged.
RC=0
AGENTIC_CI_SKIP_SETUP=1 \
env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
agentic-ci run \
    "Check if the file .setup-marker exists. If yes, reply with only the word fail. If not, reply with only the word pong." \
    --allow-host-setup \
    --image "$IMAGE" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$SKIP_LOG" 2>&1 || RC=$?

OUTPUT="$(cat "$SKIP_LOG")"
assert_ok "skip-setup run exited successfully" test "$RC" -eq 0
assert_contains "skip-setup: marker file NOT created" "$OUTPUT" "pong"
assert_ok "skip-setup: no deprecation warning" \
    test "$(grep -cF -- "WARNING: host setup (--allow-host-setup) is deprecated" "$SKIP_LOG" || true)" = 0

agentic-ci stop --harness claude-code 2>/dev/null || true

# -- AGENT_ENABLED_PLUGINS test -----------------------------------------------
print_header "=== agentic-ci run: AGENT_ENABLED_PLUGINS ==="

WORKDIR="$TMPDIR_E2E/plugins"
mkdir -p "$WORKDIR"

# Pick the first enabled plugin from the image
FIRST_PLUGIN="$(podman run --rm --entrypoint "" "$IMAGE" python3 -c "
import json, pathlib
d = json.loads(pathlib.Path('/home/agent-ci/.claude/settings.json').read_text())
ep = d.get('enabledPlugins', {})
print(list(ep.keys())[0].split('@')[0])
")"
print_step "Testing with AGENT_ENABLED_PLUGINS=$FIRST_PLUGIN"

RC=0
AGENT_ENABLED_PLUGINS="$FIRST_PLUGIN" \
agentic-ci run "Reply with only the word pong" \
    --image "$IMAGE" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/plugins-out.txt" 2>&1 || RC=$?

assert_ok "plugin-filter run exited successfully" test "$RC" -eq 0

# Verify settings.json has only the wanted plugin enabled.
# Run a fresh container with the same env to check the entrypoint result.
CC_ENABLED_COUNT="$(podman run --rm --entrypoint "" \
    -e CLAUDE_CONFIG_DIR=/home/agent-ci/.claude \
    -e AGENT_ENABLED_PLUGINS="$FIRST_PLUGIN" \
    -e AGENT_TOOL=claude \
    "$IMAGE" bash -c "
        agentic-ci enable-plugins >/dev/null 2>&1
        python3 -c \"
import json, pathlib
d = json.loads(pathlib.Path('/home/agent-ci/.claude/settings.json').read_text())
enabled = [k for k, v in d.get('enabledPlugins', {}).items() if v]
print(len(enabled))
\"
    ")"
assert_ok "plugin-filter: only 1 plugin enabled (got $CC_ENABLED_COUNT)" \
    test "$CC_ENABLED_COUNT" -eq 1

echo ""
print_header "=== All test sections complete ==="
