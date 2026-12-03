#!/bin/bash
# shellcheck source=tests/images/shell-utils.sh
# e2e-local-runner.sh -- End-to-end tests for the local backend
# using agentic-ci.
#
# The local backend runs the agent binary directly without a container.
# This test verifies streaming, non-streaming, and extra args passthrough.
#
# Requires: python3, claude, agentic-ci
# Credentials: ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN, or Vertex AI
#              (GCP_SERVICE_ACCOUNT_KEY, etc.)
#
# Usage:
#   ./tests/e2e/e2e-local-runner.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/../images/shell-utils.sh"

PASS=0
FAIL=0
TMPDIR_E2E="$(mktemp -d)"

cleanup() {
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
check_dependencies python3 claude agentic-ci

print_header "=== Component versions ==="
echo "  agentic-ci: $(agentic-ci --version 2>&1 || echo unknown)"
echo "  claude:     $(claude --version 2>&1 || echo unknown)"

_has_creds() {
    [[ -n "${GCP_SERVICE_ACCOUNT_KEY:-}" ]] || \
    [[ -n "${GCLOUD_CREDENTIALS:-}" ]] || \
    [[ -n "${ANTHROPIC_API_KEY:-}" ]] || \
    [[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]] || \
    [[ -f "${GOOGLE_APPLICATION_CREDENTIALS:-}" ]] || \
    [[ -f "${HOME}/.config/gcloud/application_default_credentials.json" ]]
}

if ! _has_creds; then
    echo ""
    print_warning "Skipping e2e tests (no credentials set)"
    print_warning "Set GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS, ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN, or configure gcloud ADC"
    exit 0
fi

# -- Streaming test -----------------------------------------------------------
print_header "=== agentic-ci run --backend local: streaming ==="

WORKDIR="$TMPDIR_E2E/streaming"
mkdir -p "$WORKDIR"

print_step "Running Claude Code via local backend (streaming)..."
RC=0
agentic-ci run --backend local \
    "Reply with only the word pong" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    > "$TMPDIR_E2E/stream-out.txt" 2>"$TMPDIR_E2E/stream-err.txt" || RC=$?

assert_ok "streaming local run exited successfully" test "$RC" -eq 0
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

# -- Reasoning effort export test ---------------------------------------------
print_header "=== agentic-ci run --backend local: AGENT_REASONING_EFFORT ==="

WORKDIR="$TMPDIR_E2E/effort"
mkdir -p "$WORKDIR"

# A stale host value (as when agentic-ci runs inside another agent) must be
# replaced by the effort actually passed to the agent.
print_step "Running Claude Code with --effort low and a stale AGENT_REASONING_EFFORT..."
RC=0
AGENT_REASONING_EFFORT=max agentic-ci run --backend local \
    "Run this shell command and then reply with only the word done: printenv AGENT_REASONING_EFFORT > effort.txt" \
    --harness claude-code \
    --effort low \
    --workdir "$WORKDIR" \
    --no-otel \
    > "$TMPDIR_E2E/effort-out.txt" 2>"$TMPDIR_E2E/effort-err.txt" || RC=$?

assert_ok "effort local run exited successfully" test "$RC" -eq 0
assert_contains "effective effort is logged" \
    "$(cat "$TMPDIR_E2E/effort-out.txt")" "Reasoning effort.*low"
assert_contains "agent environment carries the effective effort" \
    "$(cat "$WORKDIR/effort.txt" 2>/dev/null)" "^low$"

# -- Non-streaming test -------------------------------------------------------
print_header "=== agentic-ci run --backend local: non-streaming ==="

WORKDIR="$TMPDIR_E2E/nostream"
mkdir -p "$WORKDIR"

print_step "Running Claude Code via local backend (non-streaming)..."
RC=0
agentic-ci run --backend local \
    "Reply with only the word pong" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/nostream-out.txt" 2>"$TMPDIR_E2E/nostream-err.txt" || RC=$?

assert_ok "non-streaming local run exited successfully" test "$RC" -eq 0
assert_ok "non-streaming output file is non-empty" test -s "$TMPDIR_E2E/nostream-out.txt"
assert_contains "non-streaming output contains response" \
    "$(cat "$TMPDIR_E2E/nostream-out.txt")" "pong"

if [[ -s "$TMPDIR_E2E/nostream-out.txt" ]]; then
    echo "--- non-streaming output ---"
    head -20 "$TMPDIR_E2E/nostream-out.txt"
    echo "--- end non-streaming output ---"
fi

# -- Codex streaming, resume + OTEL test -------------------------------------
print_header "=== agentic-ci run --backend local: Codex + resume + OTEL ==="

_has_codex_creds() {
    [[ -n "${OPENAI_API_KEY:-}" ]] || \
    [[ -f "${CODEX_HOME:-${HOME}/.codex}/auth.json" ]]
}

if command -v codex >/dev/null 2>&1 && _has_codex_creds; then
    WORKDIR="$TMPDIR_E2E/codex"
    CODEX_HOME="$TMPDIR_E2E/codex-home"
    mkdir -p "$WORKDIR"
    mkdir -p "$CODEX_HOME"

    print_step "Running Codex via local backend with OTEL..."
    RC=0
    GITHUB_WORKSPACE="$WORKDIR" CODEX_HOME="$CODEX_HOME" agentic-ci run --backend local \
        "Remember this unique fact exactly: codex-resume-fact-7f3c. Reply with only codex-first-pong." \
        --harness codex \
        --model gpt-5.6-sol \
        --workdir "$WORKDIR" \
        > "$TMPDIR_E2E/codex-out.txt" 2>"$TMPDIR_E2E/codex-err.txt" || RC=$?

    assert_ok "Codex local run exited successfully" test "$RC" -eq 0
    assert_contains "Codex streaming output contains response" \
        "$(cat "$TMPDIR_E2E/codex-out.txt")" "codex-pong"
    assert_contains "Codex exported OTEL API request events" \
        "$(cat "$TMPDIR_E2E/codex-out.txt")" "API Requests:"
    assert_contains "Codex cost summary is present" \
        "$(cat "$TMPDIR_E2E/codex-out.txt")" "Cost (USD)"
    assert_contains "Codex default reasoning effort is high" \
        "$(cat "$TMPDIR_E2E/codex-out.txt")" "Reasoning effort.*high"
    assert_contains "Codex default sub-agent reasoning effort is high" \
        "$(cat "$TMPDIR_E2E/codex-out.txt")" "Sub-agent reasoning effort.*high"

    assert_ok "Codex OTEL artifact exists" test -s "$WORKDIR/claude-otel.jsonl"
    assert_contains "Codex token totals persisted" \
        "$(cat "$WORKDIR/claude-otel.jsonl" 2>/dev/null || true)" "agentic_ci.codex.token.usage"
    assert_contains "Codex estimated cost persisted" \
        "$(cat "$WORKDIR/claude-otel.jsonl" 2>/dev/null || true)" "agentic_ci.codex.cost.usage"

    print_step "Resuming the Codex session with --last..."
    RC=0
    CODEX_HOME="$CODEX_HOME" agentic-ci run --backend local \
        "Reply with only the unique fact from the previous turn." \
        --harness codex \
        --model gpt-5.6-sol \
        --workdir "$WORKDIR" \
        -- resume --last \
        > "$TMPDIR_E2E/codex-resume-out.txt" 2>"$TMPDIR_E2E/codex-resume-err.txt" || RC=$?

    assert_ok "Codex resume local run exited successfully" test "$RC" -eq 0
    assert_contains "Codex resume remembered the unique fact" \
        "$(cat "$TMPDIR_E2E/codex-resume-out.txt")" "codex-resume-fact-7f3c"
else
    print_warning "Skipping Codex local test (codex CLI or credentials unavailable)"
fi

# -- Extra args passthrough test ----------------------------------------------
print_header "=== agentic-ci run --backend local: extra args ==="

WORKDIR="$TMPDIR_E2E/extra-args"
mkdir -p "$WORKDIR"

print_step "Running Claude Code via local backend (extra args: --max-turns 5)..."
RC=0
agentic-ci run --backend local \
    "Reply with only the word pong" \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    -- --max-turns 5 --verbose \
    > "$TMPDIR_E2E/extra-args-out.txt" 2>"$TMPDIR_E2E/extra-args-err.txt" || RC=$?

assert_ok "extra args local run exited successfully" test "$RC" -eq 0
assert_ok "extra args output file is non-empty" test -s "$TMPDIR_E2E/extra-args-out.txt"
assert_contains "extra args output contains response" \
    "$(cat "$TMPDIR_E2E/extra-args-out.txt")" "pong"

# -- Routed skill test --------------------------------------------------------
# run_routed_skill() is a Python API, so the driver script runs it against
# the local backend: classifier path, forced tier, and fallback.
print_header "=== run_routed_skill --backend local: Claude Code ==="

ROUTED_DRIVER="$SCRIPT_DIR/routed_skill_driver.py"
ROUTED_PY="$(agentic_python)"

for ROUTED_CASE in classifier forced fallback; do
    WORKDIR="$TMPDIR_E2E/routed-$ROUTED_CASE"
    mkdir -p "$WORKDIR"
    ROUTED_ARGS=(--backend local --harness claude-code --workdir "$WORKDIR" --expect-source "$ROUTED_CASE")
    case "$ROUTED_CASE" in
        forced) ROUTED_ARGS+=(--force-tier high) ;;
        fallback) ROUTED_ARGS+=(--classifier-noop) ;;
    esac

    print_step "Running routed skill (local, claude-code, $ROUTED_CASE)..."
    RC=0
    "$ROUTED_PY" "$ROUTED_DRIVER" "${ROUTED_ARGS[@]}" \
        > "$TMPDIR_E2E/routed-$ROUTED_CASE-out.txt" 2>&1 || RC=$?

    OUTPUT="$(cat "$TMPDIR_E2E/routed-$ROUTED_CASE-out.txt")"
    assert_ok "routed ($ROUTED_CASE): driver exited successfully" test "$RC" -eq 0
    assert_contains "routed ($ROUTED_CASE): decision source" "$OUTPUT" "source=$ROUTED_CASE"
    assert_contains "routed ($ROUTED_CASE): verdict loaded" "$OUTPUT" "verdict_file=ok"
    assert_contains "routed ($ROUTED_CASE): skill.routed event recorded" "$OUTPUT" "routed_event=ok"
    grep "ROUTED_" "$TMPDIR_E2E/routed-$ROUTED_CASE-out.txt" || true
    dump_routed_log_on_failure "$RC" "$TMPDIR_E2E/routed-$ROUTED_CASE-out.txt"
done

if command -v codex >/dev/null 2>&1 && _has_codex_creds; then
    print_header "=== run_routed_skill --backend local: Codex ==="
    WORKDIR="$TMPDIR_E2E/routed-codex"
    CODEX_HOME="$TMPDIR_E2E/routed-codex-home"
    mkdir -p "$WORKDIR" "$CODEX_HOME"

    print_step "Running routed skill (local, codex, classifier)..."
    RC=0
    CODEX_HOME="$CODEX_HOME" "$ROUTED_PY" "$ROUTED_DRIVER" \
        --backend local --harness codex --workdir "$WORKDIR" \
        > "$TMPDIR_E2E/routed-codex-out.txt" 2>&1 || RC=$?

    OUTPUT="$(cat "$TMPDIR_E2E/routed-codex-out.txt")"
    assert_ok "routed (codex): driver exited successfully" test "$RC" -eq 0
    assert_contains "routed (codex): classifier decided" "$OUTPUT" "source=classifier"
    assert_contains "routed (codex): reasoning effort flag accepted" "$OUTPUT" "rc_zero=ok"
    grep "ROUTED_" "$TMPDIR_E2E/routed-codex-out.txt" || true
    dump_routed_log_on_failure "$RC" "$TMPDIR_E2E/routed-codex-out.txt"
else
    print_warning "Skipping Codex routed test (codex CLI or credentials unavailable)"
fi

# -- Setup steps test ---------------------------------------------------------
print_header "=== agentic-ci run --backend local: setup steps ==="

WORKDIR="$TMPDIR_E2E/setup-steps"
mkdir -p "$WORKDIR/.agentic-ci"
cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

print_step "Running Claude Code with setup steps (local, --allow-host-setup)..."
# Host setup is opt-in and refused in CI, so the CI markers are unset here.
RC=0
env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
agentic-ci run --backend local \
    "Check if the file .setup-marker exists and contains 'setup-complete'. If yes, reply with only the word pong. If not, reply with only the word fail." \
    --allow-host-setup \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/setup-out.txt" 2>"$TMPDIR_E2E/setup-err.txt" || RC=$?

assert_ok "setup-steps local run exited successfully" test "$RC" -eq 0
assert_contains "setup-steps: marker file found by agent" \
    "$(cat "$TMPDIR_E2E/setup-out.txt")" "pong"
assert_contains "setup-steps: deprecation warning logged" \
    "$(cat "$TMPDIR_E2E/setup-out.txt")" "WARNING: host setup (--allow-host-setup) is deprecated"

# -- AGENTIC_CI_SKIP_SETUP test -----------------------------------------------
print_header "=== agentic-ci run --backend local: AGENTIC_CI_SKIP_SETUP ==="

WORKDIR="$TMPDIR_E2E/skip-setup"
mkdir -p "$WORKDIR/.agentic-ci"
cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

print_step "Running Claude Code with AGENTIC_CI_SKIP_SETUP=1 and --allow-host-setup (local)..."
# The env var wins over the opt-in: no step runs and no warning is logged.
RC=0
AGENTIC_CI_SKIP_SETUP=1 \
env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
agentic-ci run --backend local \
    "Check if the file .setup-marker exists. If yes, reply with only the word fail. If not, reply with only the word pong." \
    --allow-host-setup \
    --harness claude-code \
    --workdir "$WORKDIR" \
    --no-otel \
    --no-streaming \
    > "$TMPDIR_E2E/skip-setup-out.txt" 2>"$TMPDIR_E2E/skip-setup-err.txt" || RC=$?

assert_ok "skip-setup local run exited successfully" test "$RC" -eq 0
assert_contains "skip-setup: marker file NOT created" \
    "$(cat "$TMPDIR_E2E/skip-setup-out.txt")" "pong"
assert_ok "skip-setup: no deprecation warning" \
    test "$(grep -cF -- "WARNING: host setup (--allow-host-setup) is deprecated" "$TMPDIR_E2E/skip-setup-out.txt" || true)" = 0

echo ""
print_header "=== All test sections complete ==="
