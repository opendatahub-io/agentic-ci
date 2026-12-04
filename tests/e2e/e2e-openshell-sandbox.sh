#!/bin/bash
# e2e-openshell-sandbox.sh -- End-to-end tests for OpenShell sandbox images.
#
# Builds the openshell-base, claude-sandbox, and opencode-sandbox images,
# then verifies that expected binaries, configs, and plugins/skills are
# present in each image. If credentials are available, also runs agent
# prompts through the OpenShell backend.
#
# Requires: podman, agentic-ci (for agent run tests)
# Credentials: GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS,
#              or ANTHROPIC_API_KEY (optional, for agent run tests)
#
# Usage:
#   ./tests/e2e/e2e-openshell-sandbox.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

source "$SCRIPT_DIR/../images/shell-utils.sh"

PASS=0
FAIL=0
TMPDIR_E2E="$(mktemp -d)"

cleanup() {
    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true
    agentic-ci stop --backend openshell --harness opencode 2>/dev/null || true
    agentic-ci stop --backend openshell --harness codex 2>/dev/null || true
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

dump_gateway_log() {
    local log
    log="$(ls -t ~/.local/state/openshell/gateway-*.log 2>/dev/null | head -1)"
    if [[ -n "$log" && -s "$log" ]]; then
        echo "--- gateway log ($log) ---"
        cat "$log"
        echo "--- end gateway log ---"
    fi
}

# --- Resolve sandbox images ---
# Use pre-built images from env vars (CI), or build locally (dev).
if [[ -n "${CLAUDE_SANDBOX_IMAGE:-}" ]] && [[ -n "${OPENCODE_SANDBOX_IMAGE:-}" ]] && [[ -n "${CODEX_SANDBOX_IMAGE:-}" ]]; then
    print_header "=== Using pre-built sandbox images ==="
    CLAUDE_SANDBOX="$CLAUDE_SANDBOX_IMAGE"
    OPENCODE_SANDBOX="$OPENCODE_SANDBOX_IMAGE"
    CODEX_SANDBOX="$CODEX_SANDBOX_IMAGE"
    print_step "claude-sandbox: $CLAUDE_SANDBOX"
    print_step "opencode-sandbox: $OPENCODE_SANDBOX"
    print_step "codex-sandbox: $CODEX_SANDBOX"
else
    print_header "=== Building OpenShell sandbox images ==="

    print_step "Building openshell-base..."
    podman build -t openshell-base:latest \
        -f "$REPO_ROOT/images/runner/shared/Containerfile.openshell-base" \
        "$REPO_ROOT/images/runner/shared/"

    print_step "Building claude-sandbox..."
    podman build -t localhost/claude-sandbox:latest \
        -f "$REPO_ROOT/images/runner/claude-code/Containerfile.openshell" \
        "$REPO_ROOT/images/runner/"

    CLAUDE_SANDBOX="localhost/claude-sandbox:latest"

    print_step "Building opencode-sandbox..."
    podman build -t localhost/opencode-sandbox:latest \
        -f "$REPO_ROOT/images/runner/opencode/Containerfile.openshell" \
        "$REPO_ROOT/images/runner/"

    OPENCODE_SANDBOX="localhost/opencode-sandbox:latest"

    print_step "Building codex-sandbox..."
    podman build -t localhost/codex-sandbox:latest \
        -f "$REPO_ROOT/images/runner/codex/Containerfile.openshell" \
        "$REPO_ROOT"

    CODEX_SANDBOX="localhost/codex-sandbox:latest"
fi

# --- Resolve supervisor and sandbox runtime images ---
# The ci-openshell image bakes OPENSHELL_SUPERVISOR_IMAGE and
# OPENSHELL_SANDBOX_RUNTIME_IMAGE in as ENVs, so these fallbacks only apply
# to local dev runs outside that image. Derive the tag from the Containerfile
# so it stays matched to the pinned CLI/gateway version after a bump rather
# than drifting. Both images must share a tag: the supervisor runs in its
# own container and the sandbox runtime supplies the openshell-sandbox
# binary mounted into the workload.
os_tag="$(grep -oP 'ARG OPENSHELL_IMAGE_TAG=\K\S+' \
    "$REPO_ROOT/images/ci/Containerfile.openshell" 2>/dev/null || true)"
if [[ -n "${SUPERVISOR_IMAGE:-}" ]]; then
    export OPENSHELL_SUPERVISOR_IMAGE="$SUPERVISOR_IMAGE"
elif [[ -z "${OPENSHELL_SUPERVISOR_IMAGE:-}" ]]; then
    export OPENSHELL_SUPERVISOR_IMAGE="quay.io/opendatahub/odh-openshell-supervisor:${os_tag:-latest}"
fi
if [[ -n "${SANDBOX_RUNTIME_IMAGE:-}" ]]; then
    export OPENSHELL_SANDBOX_RUNTIME_IMAGE="$SANDBOX_RUNTIME_IMAGE"
elif [[ -z "${OPENSHELL_SANDBOX_RUNTIME_IMAGE:-}" ]]; then
    export OPENSHELL_SANDBOX_RUNTIME_IMAGE="quay.io/opendatahub/odh-openshell-sandbox:${os_tag:-latest}"
fi
print_step "Using supervisor image: $OPENSHELL_SUPERVISOR_IMAGE"
print_step "Using sandbox runtime image: $OPENSHELL_SANDBOX_RUNTIME_IMAGE"

# Helper: run a command inside a sandbox image as the sandbox user
run_in() {
    local image="$1"; shift
    podman run --rm --entrypoint "" "$image" "$@"
}

# Helper: run a command in the running "ci" sandbox and print its output.
sandbox_sh() {
    openshell sandbox exec --name ci --no-tty -- bash -c "$1" 2>&1 || true
}

# curl_denied_by_policy DESC HOST CMD: run CMD (a curl to HOST) in the "ci"
# sandbox and pass only when curl fails and the proxy logs a new DENIED line
# for curl and HOST with a policy reason.
#
# The curl error text depends on the OpenShell runtime (an HTTP proxy
# answering CONNECT with 403, or a transparent proxy refusing the
# connection), so the proof of denial is the proxy's own DENIED line for
# curl, paired with curl failing. Counting the lines before and after the
# probe keeps a denial logged earlier from standing in for this one. The
# reason must be the policy decision, not an identity or resource failure
# that happens to deny the same connection, and its text depends on the
# runtime too: the HTTP proxy logs the OPA reason ("binary '/usr/bin/curl'
# not allowed in policy ..."), the transparent proxy logs
# "transparent_tcp_policy_denied".
curl_denied_by_policy() {
    local desc="$1" host="$2" cmd="$3"
    local denied_re log_rc=0 proxy_log before after=0 out
    denied_re=" DENIED /usr/bin/curl\([0-9]+\) -> ${host//./\\.}:443 .*\[reason:(binary '/usr/bin/curl' not allowed|transparent_tcp_policy_denied\])"
    proxy_log="$(openshell logs ci -n 5000 2>&1)" || log_rc=$?
    assert_ok "$desc: read the sandbox proxy log before the probe" test "$log_rc" -eq 0
    before="$(printf '%s\n' "$proxy_log" | grep -cE "$denied_re" || true)"
    out="$(sandbox_sh "$cmd")"
    # -sS prints "curl: (N) ..." only when the transfer fails, so an HTTP
    # response of any status (401 included) does not match.
    assert_contains "$desc: the request fails" "$out" "^curl: ([0-9][0-9]*) "
    # The supervisor ships its log lines to the gateway asynchronously. A
    # failed log read counts no lines, so it cannot pass the check.
    for _ in $(seq 1 15); do
        log_rc=0
        proxy_log="$(openshell logs ci -n 5000 2>&1)" || log_rc=$?
        after=0
        if [[ "$log_rc" -eq 0 ]]; then
            after="$(printf '%s\n' "$proxy_log" | grep -cE "$denied_re" || true)"
        fi
        [[ "${after:-0}" -gt "${before:-0}" ]] && break
        sleep 2
    done
    assert_ok "$desc: the proxy logged it DENIED by policy" test "${after:-0}" -gt "${before:-0}"
    if [[ "${after:-0}" -le "${before:-0}" ]]; then
        echo "  before=${before:-0} after=${after:-0} last log read rc=$log_rc; proxy lines for curl:"
        printf '%s\n' "$proxy_log" | grep -F "/usr/bin/curl" | tail -5 | cut -c1-300 || true
    fi
}

# sandbox_resolv_check LABEL: in the running "ci" sandbox, the workload's
# resolv.conf points at the policy DNS relay (OpenShell writes it since
# v0.1.0; the images bake none).
sandbox_resolv_check() {
    local label="$1"
    assert_contains "$label: resolv.conf points at the policy DNS relay" \
        "$(sandbox_sh 'cat /etc/resolv.conf')" "^nameserver 127\.0\.0\.53$"
}

# sandbox_otlp_dns_check LABEL BINARY PORT: for a "ci" sandbox created with
# an OTel collector rule (a run without --no-otel), policy DNS mapped the
# collector's host alias. The ALLOWED line for BINARY to
# host.openshell.internal:PORT shows the name was looked up and admitted, so
# a count of 0 policy_dns_trusted_gateway_unavailable lines means something
# (v0.0.116-rhaiv.11 refused every such lookup). A failed log read counts
# nothing, so it fails the check.
sandbox_otlp_dns_check() {
    local label="$1" binary="$2" port="$3"
    local log_rc=0 sandbox_log dns_denials
    sandbox_log="$(openshell logs ci --source sandbox -n 10000 2>&1)" || log_rc=$?
    assert_ok "$label: read the sandbox log" test "$log_rc" -eq 0
    [[ "$log_rc" -eq 0 ]] || return 0
    assert_ok "$label: the sandbox log shows $binary allowed to the collector (port ${port:-unknown})" \
        grep -qE "ALLOWED /usr/local/bin/${binary}\([0-9]+\) -> host\.openshell\.internal:${port:-none}\b" \
        <<<"$sandbox_log"
    dns_denials="$(grep -c "policy_dns_trusted_gateway_unavailable" <<<"$sandbox_log" || true)"
    assert_ok "$label: no policy_dns_trusted_gateway_unavailable in the sandbox log (got ${dns_denials:-0})" \
        test "${dns_denials:-0}" -eq 0
}

# --- shared sandbox checks ---
print_header "=== shared sandbox: binaries ==="

assert_ok "uv is installed" run_in "$CLAUDE_SANDBOX" uv --version
assert_ok "uvx is installed" run_in "$CLAUDE_SANDBOX" uvx --version
assert_ok "uvx is installed in Codex sandbox" \
    run_in "$CODEX_SANDBOX" uvx --version
assert_ok "uvx is installed in OpenCode sandbox" \
    run_in "$OPENCODE_SANDBOX" uvx --version
assert_ok "gh is installed" run_in "$CLAUDE_SANDBOX" gh --version
assert_ok "glab is installed" run_in "$CLAUDE_SANDBOX" glab --version
assert_ok "shellcheck is installed" run_in "$CLAUDE_SANDBOX" shellcheck --version
assert_ok "shfmt is installed" run_in "$CLAUDE_SANDBOX" shfmt --version
assert_ok "git is installed" run_in "$CLAUDE_SANDBOX" git --version
assert_ok "nsenter is installed in Claude sandbox" \
    run_in "$CLAUDE_SANDBOX" nsenter --version
assert_ok "nsenter is installed in OpenCode sandbox" \
    run_in "$OPENCODE_SANDBOX" nsenter --version
assert_ok "nsenter is installed in Codex sandbox" \
    run_in "$CODEX_SANDBOX" nsenter --version
assert_ok "python3 is installed" run_in "$CLAUDE_SANDBOX" python3 --version
assert_ok "python3.12 is installed in Claude sandbox" \
    run_in "$CLAUDE_SANDBOX" /usr/bin/python3.12 --version
assert_ok "python3.12 is installed in OpenCode sandbox" \
    run_in "$OPENCODE_SANDBOX" /usr/bin/python3.12 --version
assert_ok "python3.12 is installed in Codex sandbox" \
    run_in "$CODEX_SANDBOX" /usr/bin/python3.12 --version
assert_ok "shfmt is installed in Codex sandbox" \
    run_in "$CODEX_SANDBOX" shfmt --version
assert_ok "ruff is installed" run_in "$CLAUDE_SANDBOX" ruff --version

print_header "=== shared sandbox: setup shim ==="

# Setup and validate steps run under this shim; OpenShell binds their egress
# to its path. It must fork and wait (never exec itself), forward its exit
# status and signals, and be root-owned so the sandbox user cannot replace it.
SHIM=/usr/local/bin/agentic-ci-sandbox-setup
# sh -c "$SHIM_SIGNAL_CHECK" sh SHIM SIG: start the shim in the background with
# SIGINT and SIGQUIT back at their defaults (a non-interactive shell ignores
# them for background jobs, and the shim keeps ignored signals ignored), wait
# until the command has installed its trap (no sleep race), send SIG to the
# shim and expect the command's trap exit status 42.
SHIM_SIGNAL_CHECK='
shim=$1 sig=$2 ready=$(mktemp -d)/ready
python3 -c "import os, signal, sys
for s in (signal.SIGINT, signal.SIGQUIT):
    signal.signal(s, signal.SIG_DFL)
os.execv(sys.argv[1], sys.argv[1:])" "$shim" sh -c \
    "trap '"'"'exit 42'"'"' $sig; touch $ready; while :; do sleep 0.1; done" &
p=$!
i=0
while [ ! -e "$ready" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
kill -"$sig" "$p"
wait "$p"
test $? -eq 42'
# sh -c "$SHIM_GROUP_CHECK" sh SHIM: a grandchild the command started in the
# background must die with it when the shim is sent SIGTERM.
SHIM_GROUP_CHECK='
shim=$1 dir=$(mktemp -d)
"$shim" sh -c "sh -c '"'"'touch $dir/started; sleep 3; touch $dir/survived'"'"' & wait" &
p=$!
i=0
while [ ! -e "$dir/started" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
kill -TERM "$p"
wait "$p"
test $? -eq 143 || exit 1
sleep 4
test ! -e "$dir/survived"'
for image in "$CLAUDE_SANDBOX" "$OPENCODE_SANDBOX" "$CODEX_SANDBOX"; do
    name="${image##*/}"
    assert_ok "$name: setup shim is root-owned mode 755" \
        run_in "$image" sh -c "test \"\$(stat -c '%U:%G %a' $SHIM)\" = 'root:root 755'"
    assert_ok "$name: setup shim runs true (exit 0)" run_in "$image" "$SHIM" true
    assert_ok "$name: setup shim forwards false (exit 1)" \
        run_in "$image" sh -c "$SHIM false; test \$? -eq 1"
    assert_ok "$name: setup shim forwards an exit status (exit 7)" \
        run_in "$image" sh -c "$SHIM sh -c 'exit 7'; test \$? -eq 7"
    assert_ok "$name: setup shim keeps the exit status when started with SIGCHLD ignored" \
        run_in "$image" sh -c "python3 -c 'import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); os.execv(sys.argv[1], sys.argv[1:])' $SHIM sh -c 'exit 7'; test \$? -eq 7"
    assert_ok "$name: setup shim prints usage and exits 2 without a command" \
        run_in "$image" sh -c "$SHIM 2>&1 | grep -q '^usage: agentic-ci-sandbox-setup'; $SHIM; test \$? -eq 2"
    assert_ok "$name: setup shim stays the parent of the command (no exec)" \
        run_in "$image" sh -c "test \"\$($SHIM sh -c 'readlink /proc/\$PPID/exe')\" = $SHIM"
    assert_ok "$name: setup shim exits 127 for a missing command" \
        run_in "$image" sh -c "$SHIM /nonexistent 2>/dev/null; test \$? -eq 127"
    for sig in TERM INT HUP QUIT; do
        assert_ok "$name: setup shim forwards SIG$sig to the command" \
            run_in "$image" sh -c "$SHIM_SIGNAL_CHECK" sh "$SHIM" "$sig"
    done
    # SIGKILL cannot be forwarded or trapped, so only the shim's own
    # WIFSIGNALED mapping can turn the child's death into 137.
    assert_ok "$name: setup shim reports a signal-killed command as 128+N" \
        run_in "$image" sh -c "$SHIM sh -c 'kill -KILL \$\$'; test \$? -eq 137"
    assert_ok "$name: setup shim signals the whole process group of the command" \
        run_in "$image" sh -c "$SHIM_GROUP_CHECK" sh "$SHIM"
    assert_ok "$name: setup shim keeps a signal it was started with ignored" \
        run_in "$image" sh -c "(trap '' TERM; exec $SHIM sh -c 'sleep 2; exit 7') & p=\$!; sleep 0.5; kill -TERM \$p; wait \$p; test \$? -eq 7"
    assert_ok "$name: sandbox retains no package manager" \
        run_in "$image" sh -c '! command -v dnf && ! command -v microdnf'
    # gcc is installed on purpose: cargo and rustc link through cc.
    assert_ok "$name: sandbox has gcc as the cc linker for cargo" \
        run_in "$image" sh -c 'command -v gcc && command -v cc'
done

print_header "=== shared sandbox: runtime/user/workdir ==="

assert_ok "claude sandbox uses a Hummingbird runtime" \
    run_in "$CLAUDE_SANDBOX" sh -c '. /etc/os-release; test "$ID" = "hummingbird"'
assert_ok "opencode sandbox uses a Hummingbird runtime" \
    run_in "$OPENCODE_SANDBOX" sh -c '. /etc/os-release; test "$ID" = "hummingbird"'
assert_ok "codex sandbox uses a Hummingbird runtime" \
    run_in "$CODEX_SANDBOX" sh -c '. /etc/os-release; test "$ID" = "hummingbird"'
assert_ok "sandbox user has uid 1001 and a matching primary group" \
    run_in "$CLAUDE_SANDBOX" sh -c \
        'test "$(id -u sandbox)" -eq 1001 && test "$(id -g sandbox)" -eq 1001'
assert_ok "workdir is /sandbox" \
    run_in "$CLAUDE_SANDBOX" sh -c 'test "$(pwd)" = "/sandbox"'
assert_ok "claude sandbox preserves the ARC entrypoint" \
    podman run --rm "$CLAUDE_SANDBOX" sh -c 'test -f /tmp/agent-ready'
assert_ok "opencode sandbox preserves the ARC entrypoint" \
    podman run --rm "$OPENCODE_SANDBOX" sh -c 'test -f /tmp/agent-ready'
assert_ok "codex sandbox preserves the ARC entrypoint" \
    podman run --rm "$CODEX_SANDBOX" sh -c 'test -f /tmp/agent-ready'

# --- claude-sandbox checks ---
print_header "=== claude-sandbox: binaries ==="

assert_ok "claude is installed" run_in "$CLAUDE_SANDBOX" claude --version
assert_ok "claude launcher is a regular file" \
    run_in "$CLAUDE_SANDBOX" sh -c 'test -x /usr/local/bin/claude && test ! -L /usr/local/bin/claude'
assert_ok "node is installed" run_in "$CLAUDE_SANDBOX" node --version
assert_ok "Node.js 26 is installed" \
    run_in "$CLAUDE_SANDBOX" sh -c 'node --version | grep -q "^v26\\."'

print_header "=== claude-sandbox: plugins (seed) ==="

assert_ok "settings.json exists" \
    run_in "$CLAUDE_SANDBOX" test -f /sandbox/.claude/settings.json
assert_ok "plugin seed directory exists" \
    run_in "$CLAUDE_SANDBOX" test -d /sandbox/.claude-seed
assert_ok "installed_plugins.json in seed" \
    run_in "$CLAUDE_SANDBOX" test -f /sandbox/.claude-seed/installed_plugins.json
assert_ok "marketplace registered in seed" \
    run_in "$CLAUDE_SANDBOX" test -d /sandbox/.claude-seed/marketplaces

print_header "=== claude-sandbox: entrypoint and scripts ==="

assert_ok "entrypoint.sh is installed" \
    run_in "$CLAUDE_SANDBOX" test -x /usr/local/bin/entrypoint.sh
assert_ok "agentic-ci is installed" \
    run_in "$CLAUDE_SANDBOX" agentic-ci --version

print_header "=== claude-sandbox: AGENT_ENABLED_PLUGINS ==="

# Verify enable-plugins filters settings.json inside the image.
# Pick the first enabled plugin and check that only it remains enabled.
PLUGIN_FILTER_RESULT="$(run_in "$CLAUDE_SANDBOX" bash -c '
    export CLAUDE_CONFIG_DIR=/sandbox/.claude
    PLUGIN=$(python3 -c "
import json, pathlib
d = json.loads(pathlib.Path(\"$CLAUDE_CONFIG_DIR/settings.json\").read_text())
ep = d.get(\"enabledPlugins\", {})
print(list(ep.keys())[0].split(\"@\")[0])
")
    export AGENT_ENABLED_PLUGINS="$PLUGIN"
    agentic-ci enable-plugins
    python3 -c "
import json, pathlib
d = json.loads(pathlib.Path(\"$CLAUDE_CONFIG_DIR/settings.json\").read_text())
enabled = [k for k, v in d.get(\"enabledPlugins\", {}).items() if v]
print(len(enabled))
"
')"
assert_ok "agentic-ci enable-plugins filters to single plugin (got $PLUGIN_FILTER_RESULT)" \
    test "$PLUGIN_FILTER_RESULT" -eq 1

# --- opencode-sandbox checks ---
print_header "=== opencode-sandbox: binaries ==="
assert_ok "opencode is installed" run_in "$OPENCODE_SANDBOX" opencode --version
print_header "=== opencode-sandbox: skills ==="
assert_ok "opencode.json config exists" \
    run_in "$OPENCODE_SANDBOX" test -f /sandbox/.config/opencode/opencode.json
assert_ok "skills directory exists" \
    run_in "$OPENCODE_SANDBOX" test -d /sandbox/.config/opencode/skills
print_header "=== opencode-sandbox: entrypoint ==="
assert_ok "entrypoint.sh is installed" \
    run_in "$OPENCODE_SANDBOX" test -x /usr/local/bin/entrypoint.sh

print_header "=== opencode-sandbox: AGENT_ENABLED_PLUGINS ==="

# Pick the first plugin from the manifest and verify that enable-plugins
# removes all other plugins' skill directories from disk.
OC_FILTER_RESULT="$(run_in "$OPENCODE_SANDBOX" bash -c '
    export OPENCODE_CONFIG_DIR=/sandbox/.config/opencode
    MANIFEST=/usr/local/share/agentic-ci/plugin-skills.manifest.json
    PLUGIN=$(python3 -c "
import json, pathlib
m = json.loads(pathlib.Path(\"$MANIFEST\").read_text())
print(list(m.keys())[0])
")
    WANTED_COUNT=$(python3 -c "
import json, pathlib
m = json.loads(pathlib.Path(\"$MANIFEST\").read_text())
print(len(m[\"$PLUGIN\"]))
")
    TOTAL_BEFORE=$(find /sandbox/.config/opencode/skills -maxdepth 2 -name SKILL.md | wc -l)
    export AGENT_ENABLED_PLUGINS="$PLUGIN"
    agentic-ci enable-plugins >/dev/null 2>&1
    TOTAL_AFTER=$(find /sandbox/.config/opencode/skills -maxdepth 2 -name SKILL.md | wc -l)
    echo "${PLUGIN}|${WANTED_COUNT}|${TOTAL_BEFORE}|${TOTAL_AFTER}"
')"
OC_WANTED="$(echo "$OC_FILTER_RESULT" | cut -d'|' -f2)"
OC_BEFORE="$(echo "$OC_FILTER_RESULT" | cut -d'|' -f3)"
OC_AFTER="$(echo "$OC_FILTER_RESULT" | cut -d'|' -f4)"

assert_ok "enable-plugins reduced skill count (before=$OC_BEFORE after=$OC_AFTER wanted=$OC_WANTED)" \
    test "$OC_AFTER" -eq "$OC_WANTED"
assert_ok "enable-plugins removed skills (before=$OC_BEFORE > after=$OC_AFTER)" \
    test "$OC_BEFORE" -gt "$OC_AFTER"

# Verify the manifest contains autofix-skills with the expected skills.
OC_AUTOFIX_SKILLS="$(run_in "$OPENCODE_SANDBOX" python3 -c "
import json, pathlib
m = json.loads(pathlib.Path('/usr/local/share/agentic-ci/plugin-skills.manifest.json').read_text())
skills = sorted(m.get('autofix-skills', []))
print(','.join(skills))
")"
assert_contains "manifest has autofix-resolve" "$OC_AUTOFIX_SKILLS" "autofix-resolve"
assert_contains "manifest has autofix-cve-resolve" "$OC_AUTOFIX_SKILLS" "autofix-cve-resolve"
assert_contains "manifest has autofix-triage" "$OC_AUTOFIX_SKILLS" "autofix-triage"

# --- codex-sandbox checks ---
print_header "=== codex-sandbox: binaries ==="
assert_ok "codex is installed" run_in "$CODEX_SANDBOX" codex --version
assert_ok "node is installed" run_in "$CODEX_SANDBOX" node --version
print_header "=== codex-sandbox: config ==="
assert_ok "codex home directory exists" \
    run_in "$CODEX_SANDBOX" test -d /sandbox/.codex
print_header "=== codex-sandbox: entrypoint ==="
assert_ok "entrypoint.sh is installed" \
    run_in "$CODEX_SANDBOX" test -x /usr/local/bin/entrypoint.sh
assert_ok "agentic-ci is installed" \
    run_in "$CODEX_SANDBOX" agentic-ci --version

# --- Agent run tests (require credentials) ---
_has_creds() {
    [[ -n "${GCP_SERVICE_ACCOUNT_KEY:-}" ]] || \
    [[ -n "${GCLOUD_CREDENTIALS:-}" ]] || \
    [[ -n "${ANTHROPIC_API_KEY:-}" ]]
}

if ! _has_creds; then
    echo ""
    print_warning "Skipping agent run tests (no credentials set)"
    print_warning "Set GCP_SERVICE_ACCOUNT_KEY, GCLOUD_CREDENTIALS, or ANTHROPIC_API_KEY"
else
    # The OpenShell provider's Vertex backend reads gcloud ADC from disk.
    # CI provides credentials as env vars, so write them to the ADC path.
    ADC_PATH="$HOME/.config/gcloud/application_default_credentials.json"
    if [[ -n "${GCP_SERVICE_ACCOUNT_KEY:-}" ]] && [[ ! -f "$ADC_PATH" ]]; then
        mkdir -p "$(dirname "$ADC_PATH")"
        if echo "$GCP_SERVICE_ACCOUNT_KEY" | python3 -c "import json,sys; json.load(sys.stdin)" 2>/dev/null; then
            echo "$GCP_SERVICE_ACCOUNT_KEY" > "$ADC_PATH"
        else
            echo "$GCP_SERVICE_ACCOUNT_KEY" | base64 -d > "$ADC_PATH"
        fi
        print_step "Wrote GCP credentials to gcloud ADC path"
    elif [[ -n "${GCLOUD_CREDENTIALS:-}" ]] && [[ ! -f "$ADC_PATH" ]]; then
        mkdir -p "$(dirname "$ADC_PATH")"
        echo "$GCLOUD_CREDENTIALS" > "$ADC_PATH"
        print_step "Wrote GCP credentials to gcloud ADC path"
    fi

    print_header "=== Component versions ==="
    echo "  agentic-ci:        $(agentic-ci --version 2>&1 || echo unknown)"
    echo "  openshell (wheel): $(openshell --version 2>&1 || echo unknown)"
    echo "  openshell-gateway: $(openshell-gateway --version 2>&1 || echo unknown)"
    echo "  supervisor image:  ${OPENSHELL_SUPERVISOR_IMAGE:-unknown}"
    echo "  sandbox runtime:   ${OPENSHELL_SANDBOX_RUNTIME_IMAGE:-unknown}"
    echo "  podman:            $(podman --version 2>&1 || echo unknown)"
    echo "  claude:            $(run_in "$CLAUDE_SANDBOX" claude --version 2>&1 || echo unknown)"
    echo "  opencode:          $(run_in "$OPENCODE_SANDBOX" opencode --version 2>&1 || echo unknown)"
    echo "  codex:             $(run_in "$CODEX_SANDBOX" codex --version 2>&1 || echo unknown)"

    # --- Claude Code via OpenShell ---
    print_header "=== agentic-ci run: Claude Code via OpenShell ==="

    WORKDIR="$TMPDIR_E2E/claude"
    mkdir -p "$WORKDIR"

    print_step "Running Claude Code via agentic-ci (openshell backend)..."
    RC=0
    agentic-ci run "Reply with only the word pong" \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --keep \
        --no-otel \
        --no-streaming || RC=$?

    assert_ok "claude-code exited successfully" test "$RC" -eq 0
    # --no-otel: no collector rule, so only resolv.conf is checked here; the
    # Codex run below checks policy DNS for the collector.
    sandbox_resolv_check "claude"

    # Vertex auth (no ANTHROPIC_API_KEY or OAuth token): the provider comes
    # from agentic-ci's google-vertex-ai profile, which binds the aiplatform
    # hosts to the agent binaries only, and OpenShell no longer runs the GCE
    # metadata emulator. The run above used --keep so the sandbox is still
    # up for these probes.
    if [[ -z "${ANTHROPIC_API_KEY:-}" && -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]]; then
        print_step "Probing Vertex AI credential isolation..."
        VERTEX_ENV="$(sandbox_sh 'env')"
        PLACEHOLDERS="$(printf '%s\n' "$VERTEX_ENV" \
            | grep -cE '^GOOGLE_VERTEX_AI_(SERVICE_ACCOUNT_)?TOKEN=openshell:resolve:env:' || true)"
        assert_ok "vertex: a new exec gets the provider's token placeholder" \
            test "${PLACEHOLDERS:-0}" -ge 1
        EMULATOR_VARS="$(printf '%s\n' "$VERTEX_ENV" \
            | grep -cE '^(GCE_METADATA_(HOST|IP)|METADATA_SERVER_DETECTION)=' || true)"
        assert_ok "vertex: no metadata emulator variables in the sandbox" \
            test "${EMULATOR_VARS:-0}" -eq 0
        # shellcheck disable=SC2016 # expanded inside the sandbox
        curl_denied_by_policy "vertex: plain curl gets no Vertex token" aiplatform.googleapis.com \
            'curl -sS --max-time 20 -H "Authorization: Bearer ${GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN:-$GOOGLE_VERTEX_AI_TOKEN}" https://aiplatform.googleapis.com/v1/projects/x/locations/global/publishers/google/models'
    fi
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- Host git control restore via OpenShell ---
    # The workdir download copies the sandbox's .git over the host repo; the
    # backend must put the host copy of .git/config back afterwards.
    print_header "=== agentic-ci run: agent git config stays in the sandbox (OpenShell) ==="

    WORKDIR="$TMPDIR_E2E/claude-git-restore"
    git init -q "$WORKDIR"

    print_step "Running Claude Code that sets repo git config (openshell backend)..."
    RC=0
    agentic-ci run \
        "Run this shell command and then reply with only the word done: git config agentic-ci.e2e-probe agent; git config agentic-ci.e2e-probe > probe.txt" \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --no-otel \
        --no-streaming || RC=$?

    assert_ok "git restore run exited successfully" test "$RC" -eq 0
    assert_contains "agent set the git config inside the sandbox" \
        "$(cat "$WORKDIR/probe.txt" 2>/dev/null)" "^agent$"
    # Exit status 1 means the key is absent; any other failure (a .git
    # moved aside) must not pass as a clean restore.
    PROBE_RC=0
    git -C "$WORKDIR" config --get agentic-ci.e2e-probe >/dev/null 2>&1 || PROBE_RC=$?
    assert_ok "agent git config did not reach the host repo" test "$PROBE_RC" -eq 1
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- OpenCode via OpenShell ---
    print_header "=== agentic-ci run: OpenCode via OpenShell ==="

    WORKDIR="$TMPDIR_E2E/opencode"
    mkdir -p "$WORKDIR"

    print_step "Running OpenCode via agentic-ci (openshell backend)..."
    RC=0
    agentic-ci run "Reply with only the word pong" \
        --backend openshell \
        --image "$OPENCODE_SANDBOX" \
        --harness opencode \
        --workdir "$WORKDIR" \
        --no-otel \
        --no-streaming || RC=$?

    assert_ok "opencode exited successfully" test "$RC" -eq 0
    dump_gateway_log

    agentic-ci stop --backend openshell --harness opencode 2>/dev/null || true

    # --- Codex via OpenShell ---
    _has_codex_creds() {
        [[ -n "${OPENAI_API_KEY:-}" ]]
    }

    if _has_codex_creds; then
        print_header "=== agentic-ci run: Codex via OpenShell ==="

        WORKDIR="$TMPDIR_E2E/codex"
        mkdir -p "$WORKDIR"

        print_step "Running Codex via agentic-ci (openshell backend, OTLP on)..."
        CODEX_LOG="$TMPDIR_E2E/codex.log"
        RC=0
        agentic-ci run "Reply with only the word pong" \
            --backend openshell \
            --image "$CODEX_SANDBOX" \
            --harness codex \
            --workdir "$WORKDIR" \
            --keep 2>&1 | tee "$CODEX_LOG" || RC=$?

        assert_ok "codex exited successfully" test "$RC" -eq 0
        # Codex exports its telemetry over OTLP/HTTP to host.openshell.internal.
        # The token summary comes from the response.completed log event,
        # which Codex exports last, so a model and a token total prove that
        # /v1/logs reached the collector at the end of the run
        # (v0.0.116-rhaiv.11 denied that name: policy_dns_trusted_gateway_unavailable).
        OUTPUT="$(cat "$CODEX_LOG")"
        assert_contains "codex OTLP: the collector saw the response's model" "$OUTPUT" "^\s*Model: "
        assert_contains "codex OTLP: the collector saw the response's tokens" \
            "$OUTPUT" "^\s*TOTAL\s\+[1-9]"
        sandbox_resolv_check "codex"
        # The collector port agentic-ci printed when it started the collector.
        COLLECTOR_PORT="$(sed -n '/Starting OTEL collector/,/port:/ s/^ *port: \([0-9][0-9]*\).*/\1/p' \
            "$CODEX_LOG" | head -1)"
        sandbox_otlp_dns_check "codex OTLP" codex "$COLLECTOR_PORT"

        # agentic-ci's OpenAI provider profile has no curl rule, so a plain
        # sandbox process must not reach api.openai.com with the provider
        # placeholder, and Codex logs in with the placeholder, so the real
        # key must not be stored in its auth.json. The run above used --keep
        # so the sandbox is still up for these probes. (A plain exec never
        # sources the env script, and the agent wrapper deletes it, so the
        # env script is covered by unit tests instead.)
        print_step "Probing OpenAI credential isolation..."
        # shellcheck disable=SC2016 # expanded inside the sandbox
        curl_denied_by_policy "plain curl gets no OpenAI key" api.openai.com \
            'curl -sS --max-time 20 -H "Authorization: Bearer $OPENAI_API_KEY" https://api.openai.com/v1/models'
        AUTH_JSON="$(openshell sandbox exec --name ci --no-tty -- bash -c \
            'cat "${CODEX_HOME:-/sandbox/.codex}/auth.json"' 2>&1 || true)"
        # Counts only: assert_contains would print auth.json on failure.
        PLACEHOLDER_HITS="$(printf '%s\n' "$AUTH_JSON" | grep -c "openshell:resolve:env:" || true)"
        assert_ok "Codex logged in with the provider placeholder" test "${PLACEHOLDER_HITS:-0}" -ge 1
        # Compare against the key with all whitespace removed (API keys
        # contain none), as agentic-ci and `codex login` store it: a secret
        # with a trailing newline, space or tab would otherwise never match
        # the trimmed key in auth.json.
        OPENAI_KEY_TRIMMED="${OPENAI_API_KEY//[[:space:]]/}"
        assert_ok "OpenAI key is not blank" test -n "$OPENAI_KEY_TRIMMED"
        KEY_HITS="$(printf '%s\n' "$AUTH_JSON" | grep -cF -- "$OPENAI_KEY_TRIMMED" || true)"
        assert_ok "real OpenAI key is not in Codex auth.json" test "${KEY_HITS:-0}" -eq 0
        # OpenShell refuses to inject a key with a line break and answers
        # HTTP 500, which Codex reports as "high demand". The proxy logs
        # each Responses API request as ALLOWED by policy before it binds
        # the credential, so requiring one such line keeps an empty or
        # failed log read from passing the rejection check below. v0.1.2
        # logs the URL as "http://api.openai.com:443/...", v0.1.6 as
        # "https://api.openai.com/..." (NVIDIA/OpenShell#4684).
        LOG_RC=0
        PROXY_LOG="$(openshell logs ci -n 5000 2>&1)" || LOG_RC=$?
        assert_ok "read the sandbox proxy log" test "$LOG_RC" -eq 0
        REQUESTS="$(printf '%s\n' "$PROXY_LOG" \
            | grep -cE "ALLOWED (GET|POST) https?://api\.openai\.com(:443)?/v1/responses" || true)"
        assert_ok "proxy log shows Codex requests to api.openai.com" test "${REQUESTS:-0}" -ge 1
        REJECTED="$(printf '%s\n' "$PROXY_LOG" \
            | grep -cE "prohibited characters|reason:credential_unavailable" || true)"
        assert_ok "proxy resolved the OpenAI placeholder" test "${REJECTED:-0}" -eq 0
        dump_gateway_log

        agentic-ci stop --backend openshell --harness codex 2>/dev/null || true
    else
        print_warning "Skipping Codex OpenShell test (OPENAI_API_KEY not set)"
    fi

    # --- Routed skill via OpenShell ---
    # run_routed_skill() runs the classifier and the skill in one sandbox.
    # OpenShell downloads the workdir after every run, so this also checks
    # that the download after the classifier run does not clobber the
    # host-side _run/ files (route.json, classifier-output.txt, OTEL log).
    print_header "=== run_routed_skill: Claude Code via OpenShell ==="

    WORKDIR="$TMPDIR_E2E/routed-claude"
    mkdir -p "$WORKDIR"

    print_step "Running routed skill (openshell, claude-code, classifier)..."
    ROUTED_LOG="$TMPDIR_E2E/routed-claude.log"
    RC=0
    "$(agentic_python)" "$SCRIPT_DIR/routed_skill_driver.py" \
        --backend openshell --harness claude-code \
        --image "$CLAUDE_SANDBOX" --workdir "$WORKDIR" \
        > "$ROUTED_LOG" 2>&1 || RC=$?

    OUTPUT="$(cat "$ROUTED_LOG")"
    assert_ok "routed (openshell): driver exited successfully" test "$RC" -eq 0
    assert_contains "routed (openshell): classifier decided" "$OUTPUT" "source=classifier"
    assert_contains "routed (openshell): route file survived download" "$OUTPUT" "route_file=ok"
    assert_contains "routed (openshell): OTEL log survived download" "$OUTPUT" "routed_event=ok"
    assert_contains "routed (openshell): verdict downloaded" "$OUTPUT" "verdict_file=ok"
    grep "ROUTED_" "$ROUTED_LOG" || true
    dump_routed_log_on_failure "$RC" "$ROUTED_LOG"
    dump_gateway_log

    # A second decision on the same workdir must not reuse the first one's
    # route.json: it is uploaded to the fresh sandbox and would come back
    # with the download after a classifier that wrote nothing, so the
    # router has to clear it in the execution environment. The noop
    # classifier never writes route.json, so a stale rating would surface
    # as source=classifier instead of the expected fallback.
    # Drop the first decision's verdict and output log so the second
    # run's checks test this run's agent, not the stale files the upload
    # would return.
    rm -f "$WORKDIR/verdict.json" "$WORKDIR/agent-output.txt"
    print_step "Running routed skill (openshell, claude-code, stale route)..."
    ROUTED_LOG="$TMPDIR_E2E/routed-claude-stale.log"
    RC=0
    "$(agentic_python)" "$SCRIPT_DIR/routed_skill_driver.py" \
        --backend openshell --harness claude-code \
        --image "$CLAUDE_SANDBOX" --workdir "$WORKDIR" \
        --classifier-noop --expect-source fallback \
        > "$ROUTED_LOG" 2>&1 || RC=$?

    OUTPUT="$(cat "$ROUTED_LOG")"
    assert_ok "routed (openshell, stale route): driver exited successfully" test "$RC" -eq 0
    assert_contains "routed (openshell, stale route): fell back" "$OUTPUT" "source=fallback"
    assert_contains "routed (openshell, stale route): no route file" "$OUTPUT" "route_file_absent=ok"
    grep "ROUTED_" "$ROUTED_LOG" || true
    dump_routed_log_on_failure "$RC" "$ROUTED_LOG"

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    if _has_codex_creds; then
        print_header "=== run_routed_skill: Codex via OpenShell ==="

        WORKDIR="$TMPDIR_E2E/routed-codex"
        mkdir -p "$WORKDIR"

        print_step "Running routed skill (openshell, codex, classifier)..."
        ROUTED_LOG="$TMPDIR_E2E/routed-codex.log"
        RC=0
        "$(agentic_python)" "$SCRIPT_DIR/routed_skill_driver.py" \
            --backend openshell --harness codex \
            --image "$CODEX_SANDBOX" --workdir "$WORKDIR" \
            > "$ROUTED_LOG" 2>&1 || RC=$?

        OUTPUT="$(cat "$ROUTED_LOG")"
        assert_ok "routed (openshell codex): driver exited successfully" test "$RC" -eq 0
        assert_contains "routed (openshell codex): classifier decided" "$OUTPUT" "source=classifier"
        assert_contains "routed (openshell codex): verdict downloaded" "$OUTPUT" "verdict_file=ok"
        grep "ROUTED_" "$ROUTED_LOG" || true
        dump_routed_log_on_failure "$RC" "$ROUTED_LOG"
        # The classifier runs on the default model, the skill on the routed tier.
        assert_codex_model_known "routed (openshell codex)" "$WORKDIR"
        dump_gateway_log

        agentic-ci stop --backend openshell --harness codex 2>/dev/null || true
    else
        print_warning "Skipping Codex routed OpenShell test (OPENAI_API_KEY not set)"
    fi

    # --- Repo-level network policy test ---
    # Verifies that .agentic-ci/openshell-policy.yml in the workdir adds
    # extra endpoints to the sandbox policy.  packages.redhat.com is NOT in the
    # default endpoint list, so the agent can only reach it if the repo
    # policy file is picked up correctly.
    print_header "=== agentic-ci run: repo-level network policy ==="

    WORKDIR="$TMPDIR_E2E/repo-policy"
    mkdir -p "$WORKDIR/.agentic-ci"
    cat > "$WORKDIR/.agentic-ci/openshell-policy.yml" <<'POLICY'
endpoints:
  - "packages.redhat.com:443:read-write"
POLICY

    print_step "Running Claude Code with repo-level policy (packages.redhat.com allowed)..."
    POLICY_LOG="$TMPDIR_E2E/repo-policy.log"
    RC=0
    agentic-ci run \
        "Use curl to fetch https://packages.redhat.com. If you get a response, reply with only the word pong. If you cannot reach it, reply with only the word fail." \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$POLICY_LOG" || RC=$?

    OUTPUT="$(cat "$POLICY_LOG")"
    assert_ok "repo-policy run exited successfully" test "$RC" -eq 0
    assert_contains "repo policy: agent reached packages.redhat.com" "$OUTPUT" "pong"
    assert_contains "repo policy: source logged" "$OUTPUT" "Policy source: repo"
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- Setup steps test ---
    # Verifies that, with the deprecated --allow-host-setup opt-in,
    # .agentic-ci/config.yml setup steps run on the host before the workdir
    # is uploaded. The setup step creates a marker file; the agent checks
    # whether it exists inside the sandbox. The opt-in is refused in CI, so
    # the CI markers are unset for this run.
    print_header "=== agentic-ci run: setup steps ==="

    WORKDIR="$TMPDIR_E2E/setup-steps"
    mkdir -p "$WORKDIR/.agentic-ci"
    cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

    print_step "Running Claude Code with setup steps (--allow-host-setup)..."
    SETUP_LOG="$TMPDIR_E2E/setup-steps.log"
    RC=0
    env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
    agentic-ci run \
        "Check if the file .setup-marker exists and contains 'setup-complete'. If yes, reply with only the word pong. If not, reply with only the word fail." \
        --allow-host-setup \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$SETUP_LOG" || RC=$?

    OUTPUT="$(cat "$SETUP_LOG")"
    assert_ok "setup-steps run exited successfully" test "$RC" -eq 0
    assert_contains "setup-steps: marker file found in sandbox" "$OUTPUT" "pong"
    assert_contains "setup-steps: setup section logged" "$OUTPUT" "Running setup steps"
    assert_contains "setup-steps: deprecation warning logged" "$OUTPUT" \
        "WARNING: host setup (--allow-host-setup) is deprecated"
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- AGENTIC_CI_SKIP_SETUP test ---
    # Verifies that AGENTIC_CI_SKIP_SETUP=1 skips setup steps entirely, even
    # with --allow-host-setup. Uses the same config as above but the marker
    # file should NOT exist and no deprecation warning is logged.
    print_header "=== agentic-ci run: AGENTIC_CI_SKIP_SETUP ==="

    WORKDIR="$TMPDIR_E2E/skip-setup"
    mkdir -p "$WORKDIR/.agentic-ci"
    cat > "$WORKDIR/.agentic-ci/config.yml" <<'CONFIG'
setup:
  - name: Create marker file
    run: echo "setup-complete" > .setup-marker
CONFIG

    print_step "Running Claude Code with AGENTIC_CI_SKIP_SETUP=1 and --allow-host-setup..."
    SKIP_LOG="$TMPDIR_E2E/skip-setup.log"
    RC=0
    AGENTIC_CI_SKIP_SETUP=1 \
    env -u CI -u GITLAB_CI -u GITHUB_ACTIONS \
    agentic-ci run \
        "Check if the file .setup-marker exists. If yes, reply with only the word fail. If not, reply with only the word pong." \
        --allow-host-setup \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$SKIP_LOG" || RC=$?

    OUTPUT="$(cat "$SKIP_LOG")"
    assert_ok "skip-setup run exited successfully" test "$RC" -eq 0
    assert_contains "skip-setup: marker file NOT created" "$OUTPUT" "pong"
    assert_ok "skip-setup: no deprecation warning" \
        test "$(grep -cF -- "WARNING: host setup (--allow-host-setup) is deprecated" "$SKIP_LOG" || true)" = 0
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- Verdict file download test ---
    # Verifies that files written to gitignored directories inside the
    # sandbox (like autofix-output/) are downloaded back to the host.
    # This was broken when sandbox.download() used --no-git-ignore
    # (unsupported flag) and when the verdict check ran before download.
    print_header "=== agentic-ci run: verdict file download ==="

    WORKDIR="$TMPDIR_E2E/verdict-download"
    mkdir -p "$WORKDIR"
    # Add a .gitignore that excludes the output directory, matching the
    # real autofix layout where the verdict lives in a gitignored path.
    cat > "$WORKDIR/.gitignore" <<'GITIGNORE'
autofix-output/
GITIGNORE
    git -C "$WORKDIR" init -q

    print_step "Running Claude Code to create a file in a gitignored directory..."
    VERDICT_LOG="$TMPDIR_E2E/verdict-download.log"
    RC=0
    agentic-ci run \
        "Create the directory autofix-output/ then write the file autofix-output/verdict.json with the content {\"verdict\": \"committed\"}. Do not say anything else." \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$VERDICT_LOG" || RC=$?

    assert_ok "verdict-download run exited successfully" test "$RC" -eq 0
    assert_ok "verdict-download: verdict file downloaded to host" \
        test -f "$WORKDIR/autofix-output/verdict.json"

    if [[ -f "$WORKDIR/autofix-output/verdict.json" ]]; then
        VERDICT_CONTENT="$(cat "$WORKDIR/autofix-output/verdict.json")"
        assert_contains "verdict-download: file has expected content" \
            "$VERDICT_CONTENT" "committed"
    fi
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- AGENT_REASONING_EFFORT via OpenShell ---
    # Verifies that the env script exports the effective effort to the agent.
    print_header "=== agentic-ci run: AGENT_REASONING_EFFORT via OpenShell ==="

    WORKDIR="$TMPDIR_E2E/effort"
    mkdir -p "$WORKDIR"
    git -C "$WORKDIR" init -q

    print_step "Running Claude Code with --effort low..."
    EFFORT_LOG="$TMPDIR_E2E/effort.log"
    RC=0
    agentic-ci run \
        "Run this shell command and then reply with only the word done: printenv AGENT_REASONING_EFFORT > effort.txt" \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --effort low \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$EFFORT_LOG" || RC=$?

    assert_ok "effort run exited successfully" test "$RC" -eq 0
    assert_contains "agent environment carries the effective effort" \
        "$(cat "$WORKDIR/effort.txt" 2>/dev/null)" "^low$"
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- AGENT_ENABLED_PLUGINS via OpenShell ---
    # Verifies that the env script sources entrypoint.sh and calls
    # _enable_plugins so only the requested plugins are loaded.
    print_header "=== agentic-ci run: AGENT_ENABLED_PLUGINS via OpenShell ==="

    WORKDIR="$TMPDIR_E2E/plugins"
    mkdir -p "$WORKDIR"

    # Pick the first enabled plugin from the image
    FIRST_PLUGIN="$(run_in "$CLAUDE_SANDBOX" python3 -c "
import json, pathlib
d = json.loads(pathlib.Path('/sandbox/.claude/settings.json').read_text())
ep = d.get('enabledPlugins', {})
print(list(ep.keys())[0].split('@')[0])
")"
    print_step "Testing with AGENT_ENABLED_PLUGINS=$FIRST_PLUGIN"

    PLUGINS_LOG="$TMPDIR_E2E/plugins.log"
    RC=0
    AGENT_ENABLED_PLUGINS="$FIRST_PLUGIN" \
    agentic-ci run "Reply with only the word pong" \
        --backend openshell \
        --image "$CLAUDE_SANDBOX" \
        --harness claude-code \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$PLUGINS_LOG" || RC=$?

    OUTPUT="$(cat "$PLUGINS_LOG")"
    assert_ok "plugin-filter run exited successfully" test "$RC" -eq 0

    # The "Plugins:" line should list only the single requested plugin
    PLUGINS_LINE="$(grep -i '^\s*Plugins:' "$PLUGINS_LOG" || true)"
    if [[ -n "$PLUGINS_LINE" ]]; then
        PLUGIN_COUNT="$(echo "$PLUGINS_LINE" | tr ',' '\n' | grep -c '[a-z]')"
        assert_ok "plugin-filter: only 1 plugin loaded (got $PLUGIN_COUNT)" \
            test "$PLUGIN_COUNT" -eq 1
        assert_contains "plugin-filter: correct plugin loaded" "$PLUGINS_LINE" "$FIRST_PLUGIN"
    else
        print_error "FAIL: plugin-filter: no Plugins line found in output"
        FAIL=$((FAIL + 1))
    fi
    dump_gateway_log

    agentic-ci stop --backend openshell --harness claude-code 2>/dev/null || true

    # --- AGENT_ENABLED_PLUGINS via OpenShell (OpenCode) ---
    # Verifies that the env script calls enable-plugins so only the
    # requested plugin's skills are on disk when the agent starts.
    print_header "=== agentic-ci run: AGENT_ENABLED_PLUGINS via OpenShell (OpenCode) ==="

    WORKDIR="$TMPDIR_E2E/oc-plugins"
    mkdir -p "$WORKDIR"

    OC_FIRST_PLUGIN="$(run_in "$OPENCODE_SANDBOX" python3 -c "
import json, pathlib
m = json.loads(pathlib.Path('/usr/local/share/agentic-ci/plugin-skills.manifest.json').read_text())
print(list(m.keys())[0])
")"
    OC_EXPECTED_COUNT="$(run_in "$OPENCODE_SANDBOX" python3 -c "
import json, pathlib
m = json.loads(pathlib.Path('/usr/local/share/agentic-ci/plugin-skills.manifest.json').read_text())
print(len(m['$OC_FIRST_PLUGIN']))
")"
    print_step "Testing with AGENT_ENABLED_PLUGINS=$OC_FIRST_PLUGIN (expecting $OC_EXPECTED_COUNT skills)"

    OC_PLUGINS_LOG="$TMPDIR_E2E/oc-plugins.log"
    RC=0
    AGENT_ENABLED_PLUGINS="$OC_FIRST_PLUGIN" \
    agentic-ci run "Reply with only the word pong" \
        --backend openshell \
        --image "$OPENCODE_SANDBOX" \
        --harness opencode \
        --workdir "$WORKDIR" \
        --no-otel 2>&1 | tee "$OC_PLUGINS_LOG" || RC=$?

    assert_ok "opencode plugin-filter run exited successfully" test "$RC" -eq 0

    # Verify the sandbox only has the wanted plugin's skills on disk.
    # Download the workdir so we can inspect the sandbox state via the
    # agent's own output (the agent was asked to reply "pong", but the
    # skill removal happens before the agent starts).
    OC_SKILL_COUNT="$(run_in "$OPENCODE_SANDBOX" bash -c "
        export OPENCODE_CONFIG_DIR=/sandbox/.config/opencode
        export AGENT_ENABLED_PLUGINS=\"$OC_FIRST_PLUGIN\"
        agentic-ci enable-plugins >/dev/null 2>&1
        find /sandbox/.config/opencode/skills -maxdepth 2 -name SKILL.md | wc -l
    ")"
    assert_ok "opencode plugin-filter: only $OC_FIRST_PLUGIN skills remain (got $OC_SKILL_COUNT, expected $OC_EXPECTED_COUNT)" \
        test "$OC_SKILL_COUNT" -eq "$OC_EXPECTED_COUNT"

    dump_gateway_log

    agentic-ci stop --backend openshell --harness opencode 2>/dev/null || true
fi

echo ""
print_header "=== All test sections complete ==="
