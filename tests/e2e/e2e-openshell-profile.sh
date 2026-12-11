#!/bin/bash
# e2e-openshell-profile.sh -- End-to-end tests for sandbox-profile egress on OpenShell.
#
# Creates a Codex sandbox through OpenShellBackend (tests/e2e/openshell_profile_driver.py)
# first without and then with a sandbox profile that opens the npm, goproxy,
# pypi and crates presets (plus two raw endpoints for preset hosts, which must give way to
# the presets in every phase), switches the setup shim's egress between the setup, agent and
# validate phases, and probes the network from inside the sandbox after each
# step with python urllib. Section 6 checks that the presets are read-only at
# L7: GETs (and the Go proxy's redirect to Cloud Storage, and a crate download)
# pass, PUT and POST get the proxy's own 403, and npm and uv work through the
# shim.
#
# A refused connection looks different across OpenShell releases: v0.0.116
# answers the CONNECT with 403 ("Tunnel connection failed: 403", curl's
# "CONNECT tunnel failed, response 403"), v0.1.x refuses the socket connect
# ("[Errno 13] Permission denied", curl's "(7) Failed to connect"). Either
# counts as a denial only together with the sandbox log's DENIED line for
# that caller and host, stamped after the check started (`openshell logs`):
# a bare EACCES, connect failure or 403 proves nothing.
#
# The shim is an extra layer, not isolation, so sections 7 to 9 check what
# keeps the agent out of the setup and validate phases: processes the agent
# left running (a nohup job, setsid daemons, one named like the sandbox's main
# process, one that keeps trying the shim, and a planted ~/.bash_profile that
# would forge the switch's own execs under a login shell) are gone once
# validate opens, while the main process and the sandbox stay usable; and the
# OpenAI provider is detached, so curl is refused instead of getting an
# injected key, even from under codex or with a placeholder issued in the
# agent phase, until the agent phase attaches it again. A control attaches the
# provider by hand in the setup phase to show that codex -> curl is injected
# then. Section 9 repeats those provider checks for api-key auth: a Claude
# Code sandbox (the harness and auth mode change recreates it) with the
# agentic-ci-anthropic provider, ANTHROPIC_API_KEY and the claude binary.
# Only the provider checks use curl.
#
# Section 10 checks Codex telemetry after a phase switch: a Codex sandbox with
# the OTel collector rule goes to the setup phase and back to agent, then
# Codex runs through the harness against a fake Responses API on the host
# that holds the response open for E2E_OTLP_STALL_SECONDS (45 by default,
# past the lifetime of a policy DNS mapping), and the collector must receive
# /v1/logs after that, with the response's model and tokens. It also checks
# that the placeholder Codex stored in auth.json is still the one a fresh
# exec gets after the provider was detached and attached again. Section 11
# repeats the provider checks for Vertex AI auth with a fake access token:
# the provider is created from agentic-ci-google-vertex-ai as agentic-ci
# creates it for a service account (without the token rotation, which needs
# real key material), and the sandbox must carry no metadata emulator
# variables.
#
# Section 12 provisions toolchains (go from a fixture go.mod, node 22, pnpm
# from package.json packageManager, shfmt pinned) with real downloads on the
# host, and checks them from a plain exec and from a codex descendant through
# the env script (as a `bash -lc` login shell, like codex's shell tool),
# GOTOOLCHAIN=local, that dl.google.com and nodejs.org stay denied from the
# sandbox, that the toolchains and caches stay out of the downloaded workdir,
# that a reused sandbox skips re-provisioning, and that a profile change to
# the toolchains alone recreates the sandbox, which then installs them again.
#
# Section 13 runs a profile's setup steps and validate commands in the
# sandbox (driver steps-run, with a scripted "agent" under codex): pnpm
# install reaches the npm registry through a setup-shim rule, a failing and a
# timed-out step are recorded while later steps still run, steps get no
# credential, the agent sees ENVIRONMENT.md, auth.json is deleted before
# validate (even with a leftover rewriting it), the validate records and
# their redacted tails, the agent phase is back afterwards, the host's records
# replace ones forged in the workdir, discard_before_download keeps
# node_modules out of the download and refuses a symlinked path, and a second
# run on the reused sandbox reports the saved setup results without running
# them again and gets the discarded node_modules back before its agent starts.
#
# Section 14 provisions rust from a fixture rust-toolchain.toml (the components
# of the standalone installer merged in the sandbox), fetches a crate through
# the crates preset in a setup step, and checks that cargo build, test, clippy
# and fmt pass as validate commands (gcc in the image is the linker), that the
# agent's env script puts cargo first on PATH with CARGO_HOME outside the
# workdir, and that discard_before_download keeps target/ out of the download.
# Section 15 drives the stalled-deletion recovery end to end: it plants a
# live decoy container labeled with the sandbox's id, makes the sandbox
# deletion stall (the driver mocks sandbox.delete to raise) and re-runs
# setup, so the recreation branch executes the whole recovery for real: the
# reclaim removes the decoy and the old sandbox's containers, the gateway
# restarts, the provider is reconfigured and a replacement sandbox is
# created. Section 16 plants a live decoy container labeled with the
# sandbox's id and runs the stalled-deletion reclamation: the decoy and the
# real sandbox container (the label is on it too) must both be removed and
# no labeled container may remain. It removes the live sandbox's container,
# exactly what the wedged cleanup would have done, so it runs last.
#
# No LLM call is made. The providers need a credential to be created, so fake
# ones are used and a real OPENAI_API_KEY, ANTHROPIC_API_KEY or Google
# credential is never read. The key checks send the fake key to the API:
# OpenAI's 401 echoes it masked ("Incorrect API key provided: sk-e2e-o***"),
# while Anthropic's provider check uses the OpenShell proxy's ALLOWED request
# log and rejects credential_unavailable instead of relying on Anthropic's
# authentication-error wording. Section 9 runs commands under the claude
# binary from a SessionStart hook that stops claude before it sends its prompt.
#
# Requires: podman, openshell, openshell-gateway, agentic-ci (the ci-openshell
# image provides all of them), network access to the probed registries and,
# from the host, to go.dev, dl.google.com, nodejs.org, registry.npmjs.org,
# static.rust-lang.org and GitHub release downloads. E2E_TOOLCHAIN_CACHE keeps downloaded toolchain
# archives across runs.
# Images: CODEX_SANDBOX_IMAGE and CLAUDE_SANDBOX_IMAGE, each built from the
# repo when unset.
#
# Destructive: the run deletes the OpenShell sandbox named "ci" and stops the
# gateway, before it starts and again when it exits. Outside CI (CI unset) it
# refuses to start while a "ci" sandbox exists or the gateway is running; set
# E2E_REPLACE_OPENSHELL=1 to let it replace them anyway.
#
# Usage:
#   ./tests/e2e/e2e-openshell-profile.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

source "$SCRIPT_DIR/../images/shell-utils.sh"

PASS=0
FAIL=0
# The fake Responses API of section 10; cleanup() stops it if a check aborts.
MOCK_PID=""
TMPDIR_E2E="$(mktemp -d)"
# Host-side filter for the sandbox log (see denial_logged).
DENIALS="$TMPDIR_E2E/denials.py"
SANDBOX=ci
SHIM=/usr/local/bin/agentic-ci-sandbox-setup
# The raw endpoints overlap preset hosts (registry.npmjs.org exactly,
# storage.googleapis.com through a wildcard) with write access; the presets
# replace them, so they must not reopen writes in any phase.
PROFILE='{"egress": ["npm", "goproxy", "pypi", "crates", "registry.npmjs.org:443:full", "*.googleapis.com:443:read-write"]}'
NPM_URL=https://registry.npmjs.org/
GOPROXY_URL=https://proxy.golang.org/
CRATES_URL=https://index.crates.io/config.json

# The providers store these values; only the key checks send them, to the
# API they are for. Section 9 exports ANTHROPIC_API_KEY, which selects
# api-key auth for the Claude Code harness.
export OPENAI_API_KEY=sk-e2e-openshell-profile-fake-000000000000
FAKE_ANTHROPIC_API_KEY=sk-ant-e2e-openshell-profile-fake-000000000000
unset ANTHROPIC_API_KEY
# Keep the sandbox identity file inside this run.
export AGENTIC_CI_OPENSHELL_STATE="$TMPDIR_E2E/openshell-sandbox.json"

# Outside CI, refuse to delete a developer's own sandbox or gateway. This runs
# before the cleanup trap is set, because the trap stops them too.
if [[ -z "${CI:-}" && -z "${E2E_REPLACE_OPENSHELL:-}" ]]; then
    # The same test gateway.is_running() applies.
    gateway_status="$(openshell status 2>/dev/null)" && gateway_up=1 || gateway_up=""
    if [[ -n "$gateway_up" ]] && grep -q "No gateway configured" <<<"$gateway_status"; then
        gateway_up=""
    fi
    if [[ -n "$gateway_up" ]] || openshell sandbox get "$SANDBOX" >/dev/null 2>&1; then
        print_error "An OpenShell gateway or \"$SANDBOX\" sandbox exists and this run would delete it. Stop it first or set E2E_REPLACE_OPENSHELL=1."
        rm -rf "$TMPDIR_E2E"
        exit 1
    fi
fi

cleanup() {
    local rc=$?
    if [[ -n "$MOCK_PID" ]]; then kill "$MOCK_PID" 2>/dev/null || true; fi
    agentic-ci stop --backend openshell --harness codex >/dev/null 2>&1 || true
    rm -rf "$TMPDIR_E2E"
    echo ""
    print_header "=== Results ==="
    print_success "Passed: $PASS"
    if [[ "$FAIL" -gt 0 ]]; then
        print_error "Failed: $FAIL"
        exit 1
    elif [[ "$rc" -ne 0 ]]; then
        print_error "Aborted with exit status $rc before all checks ran"
        exit "$rc"
    else
        print_success "All tests passed!"
    fi
}
trap cleanup EXIT

pass() { print_success "PASS: $1"; PASS=$((PASS + 1)); }
fail() { print_error "FAIL: $1"; FAIL=$((FAIL + 1)); }

assert_ok() {
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then pass "$desc"; else fail "$desc"; fi
}

# The executable the sandbox log names for the probe (the python3 symlink
# resolved, such as /usr/bin/python3.14) and for curl.
PY_CALLER='/usr/bin/python3(\.[0-9]+)?'
CURL_CALLER=/usr/bin/curl

# read_log: the sandbox log of the last 10 minutes, empty when it cannot be read.
read_log() { openshell logs "$SANDBOX" --source sandbox --since 10m -n 5000 2>/dev/null || true; }

# read_proxy_log: the proxy log for the last 10 minutes, empty when it cannot
# be read. Successful credentialed requests are recorded here as ALLOWED;
# failed credential resolution is recorded as credential_unavailable.
read_proxy_log() { openshell logs "$SANDBOX" --since 10m -n 5000 2>/dev/null || true; }

# denial_mark CALLER_RE HOST [METHOD]: the MARK for denial_logged, taken right
# before the probe runs: the later of now and the stamp of the newest sandbox
# log line that already records such a denial. The sandbox shares the host's
# clock (same kernel), so a line an earlier probe caused is stamped before
# now; the newest-line stamp keeps it out even if the two clocks drift apart.
denial_mark() { read_log | python3 "$DENIALS" --mark "$@"; }

# denial_logged MARK CALLER_RE HOST [METHOD]: print the first sandbox log line
# stamped strictly after MARK (see denial_mark) that records a denial: without
# METHOD a refused connection from CALLER_RE to HOST ("DENIED
# /usr/bin/curl(0) -> HOST:443"), with METHOD an L7 denial of METHOD to HOST
# ("DENIED PUT http://HOST:443/..."; these lines name no caller). Polls the
# log for 20 s at most, since the supervisor ships it with a delay; returns
# non-zero when no such line shows up.
denial_logged() {
    local mark="$1"; shift
    for _ in $(seq 20); do
        if read_log | python3 "$DENIALS" "$mark" "$@"; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# proxy_log_mark PATTERN: return the later of now and the timestamp of the
# newest proxy log line matching PATTERN. This prevents a previous successful
# request from satisfying the check for the probe about to run.
proxy_log_mark() {
    local pattern="$1"
    read_proxy_log | python3 -c '
import re
import sys
import time

pattern = re.compile(sys.argv[1])
newest = time.time()
for line in sys.stdin:
    if pattern.search(line):
        match = re.match(r"^\[([0-9]+(?:\.[0-9]+)?)\]", line)
        if match:
            newest = max(newest, float(match.group(1)))
print(f"{newest:.6f}")
' "$pattern"
}

# proxy_injection_seen MARK PATTERN: find a successful credentialed request
# stamped after MARK, while rejecting a credential_unavailable response for
# the same probe. The proxy ships log records asynchronously, so poll for up
# to 20 s.
proxy_injection_seen() {
    local mark="$1" pattern="$2"
    for _ in $(seq 20); do
        local status=0
        read_proxy_log | python3 -c '
import re
import sys

after = float(sys.argv[1])
pattern = re.compile(sys.argv[2])
failure = re.compile(r"credential_unavailable|prohibited characters")
positive = False
for line in sys.stdin:
    stamp = re.match(r"^\[([0-9]+(?:\.[0-9]+)?)\]", line)
    if stamp and float(stamp.group(1)) > after:
        if failure.search(line):
            raise SystemExit(2)
        positive = positive or bool(pattern.search(line))
if positive:
    raise SystemExit(0)
raise SystemExit(1)
' "$mark" "$pattern" || status=$?
        if [[ "$status" -eq 0 ]]; then
            return 0
        fi
        [[ "$status" -eq 2 ]] && return 1
        sleep 1
    done
    return 1
}

# probe_host CMD...: the host of the first https:// argument.
probe_host() {
    local arg host
    for arg in "$@"; do
        if [[ "$arg" == https://* ]]; then
            host="${arg#https://}"
            echo "${host%%/*}"
            return
        fi
    done
}

# probe_method CMD...: the probe's METHOD argument (the one after the URL), or GET.
probe_method() {
    while (($#)); do
        if [[ "$1" == https://* ]]; then
            echo "${2:-GET}"
            return
        fi
        shift
    done
    echo GET
}

# expect RESULT DESC -- CMD...: run CMD in the sandbox and compare the probe's
# verdict (ALLOWED, DENIED, L7DENIED or ERROR) with RESULT. DENIED is a
# refused connection: the probe's BLOCKED verdict (proxy-403 or eacces, see
# the top of this file) with the sandbox log's DENIED line for python and
# the URL's host. L7DENIED is the proxy's own 403 policy_denied answer after
# it inspected the request, with the log's DENIED line for the method and
# host.
expect() {
    local want="$1" desc="$2"; shift 3
    local out mark="" host method shape=""
    host="$(probe_host "$@")"
    method="$(probe_method "$@")"
    case "$want" in
        DENIED) mark="$(denial_mark "$PY_CALLER" "$host")" ;;
        L7DENIED) mark="$(denial_mark "" "$host" "$method")" ;;
    esac
    out="$(timeout 90 openshell sandbox exec --name "$SANDBOX" --no-tty -- "$@" 2>&1 || true)"
    case "$want" in
        DENIED)
            shape="$(sed -n 's/^PROBE BLOCKED \([a-z0-9-]*\).*/\1/p' <<<"$out" | head -1)"
            if [[ -n "$shape" ]] && denial_logged "$mark" "$PY_CALLER" "$host" >/dev/null; then
                pass "$desc (DENIED: $shape, logged)"
                return
            fi
            ;;
        L7DENIED)
            grep -q "^PROBE L7DENIED" <<<"$out" && shape=policy_denied
            if [[ -n "$shape" ]] && denial_logged "$mark" "" "$host" "$method" >/dev/null; then
                pass "$desc (L7DENIED, logged)"
                return
            fi
            ;;
        *)
            if grep -q "^PROBE $want" <<<"$out"; then
                pass "$desc ($want)"
                return
            fi
            ;;
    esac
    fail "$desc: expected $want"
    echo "  Got: $(tr '\n' ' ' <<<"$out" | cut -c1-240)"
    if [[ -n "$shape" ]]; then
        echo "  Sandbox log: no matching DENIED line for $host after $mark"
    fi
}

# driver ARGS...: run the driver for HARNESS in HARNESS_IMAGE (codex until
# section 9 switches to claude-code).
driver() {
    "$(agentic_python)" "$SCRIPT_DIR/openshell_profile_driver.py" "$@" \
        --harness "$HARNESS" --image "$HARNESS_IMAGE" --workdir "$WORKDIR"
}

policy_snapshot() {
    openshell policy get --base -o json "$SANDBOX" > "$TMPDIR_E2E/policy-$1.json"
}

# --- Resolve sandbox image and supervisor ---
if [[ -n "${CODEX_SANDBOX_IMAGE:-}" ]]; then
    CODEX_SANDBOX="$CODEX_SANDBOX_IMAGE"
else
    print_step "Building codex-sandbox..."
    podman build -t localhost/codex-sandbox:latest \
        -f "$REPO_ROOT/images/runner/codex/Containerfile.openshell" "$REPO_ROOT"
    CODEX_SANDBOX="localhost/codex-sandbox:latest"
fi
print_step "codex-sandbox: $CODEX_SANDBOX"
if [[ -n "${CLAUDE_SANDBOX_IMAGE:-}" ]]; then
    CLAUDE_SANDBOX="$CLAUDE_SANDBOX_IMAGE"
else
    print_step "Building claude-sandbox..."
    podman build -t localhost/claude-sandbox:latest \
        -f "$REPO_ROOT/images/runner/claude-code/Containerfile.openshell" "$REPO_ROOT"
    CLAUDE_SANDBOX="localhost/claude-sandbox:latest"
fi
print_step "claude-sandbox: $CLAUDE_SANDBOX"
HARNESS=codex
HARNESS_IMAGE="$CODEX_SANDBOX"

# The ci-openshell image sets both runtime images; outside it, derive them
# from the pinned tag so they match the CLI and gateway.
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
print_step "supervisor: $OPENSHELL_SUPERVISOR_IMAGE"
print_step "sandbox runtime: $OPENSHELL_SANDBOX_RUNTIME_IMAGE"
print_step "openshell: $(openshell --version 2>&1 || echo unknown)"

# --- Workdir with the probe ---
# The backend uploads the workdir to /sandbox/<name>, so the probe is there.
WORKDIR="$TMPDIR_E2E/profile-e2e"
mkdir -p "$WORKDIR"
cat > "$WORKDIR/probe.py" <<'PROBE'
"""Send one request through the sandbox proxy and print one PROBE line.

Usage: probe.py URL [METHOD]. A GET asks for the first KiB only; any other
method sends a small body. The verdict is ALLOWED (the server answered, with
its status and the host of the final URL after redirects), BLOCKED proxy-403
(the proxy refused the CONNECT, OpenShell v0.0.116), BLOCKED eacces (the
connect failed with EACCES, OpenShell v0.1.x), L7DENIED (the proxy answered
403 policy_denied itself after inspecting the request) or ERROR. A BLOCKED
verdict is a denial only with the sandbox log's DENIED line for it, which
the caller checks.
"""

import errno
import sys
import urllib.error
import urllib.parse
import urllib.request

url = sys.argv[1]
method = sys.argv[2] if len(sys.argv) > 2 else "GET"
if method == "GET":
    request = urllib.request.Request(url, headers={"Range": "bytes=0-1023"})
else:
    request = urllib.request.Request(
        url, data=b"agentic-ci e2e", method=method, headers={"Content-Type": "text/plain"}
    )
try:
    with urllib.request.urlopen(request, timeout=30) as response:
        host = urllib.parse.urlsplit(response.url).hostname
        print(f"PROBE ALLOWED http={response.status} host={host}")
except urllib.error.HTTPError as exc:
    body = exc.read(4096).decode("utf-8", "replace")
    if exc.code == 403 and "policy_denied" in body:
        print("PROBE L7DENIED")
    else:
        # The server answered, so the request was allowed.
        print(f"PROBE ALLOWED http={exc.code} host={urllib.parse.urlsplit(exc.url).hostname}")
except OSError as exc:
    reason = getattr(exc, "reason", exc)
    if "Tunnel connection failed: 403" in str(exc):
        print("PROBE BLOCKED proxy-403")
    elif isinstance(reason, OSError) and reason.errno == errno.EACCES:
        print("PROBE BLOCKED eacces")
    else:
        print(f"PROBE ERROR {type(exc).__name__}: {exc}")
PROBE
cat > "$DENIALS" <<'DENIALS_PY'
"""Find a sandbox log line on stdin that records a denial.

Usage: denials.py MARK CALLER_RE HOST [METHOD] prints the first matching
line stamped strictly after MARK (epoch seconds) and exits 0, else exits 1.
denials.py --mark CALLER_RE HOST [METHOD] prints the later of now and the
stamp of the newest matching line, the MARK for a probe about to run.

Without METHOD a line matches when it records a refused connection from an
executable matching CALLER_RE to HOST, as OpenShell v0.0.116 and v0.1.x both
log it:

    [1790609532.256] [sandbox] [OCSF ] [ocsf] NET:OPEN [MED] DENIED
        /usr/bin/curl(0) -> api.openai.com:443 [reason:...]

With METHOD it matches an L7 denial of METHOD to HOST ("DENIED PUT
http://HOST:443/path", the port optional).
"""

import re
import sys
import time

args = sys.argv[1:]
mark_mode = args[0] == "--mark"
if not mark_mode:
    after = float(args.pop(0))
else:
    args.pop(0)
caller, host = args[0], re.escape(args[1])
method = args[2] if len(args) > 2 else ""
if method:
    pattern = re.compile(rf"\bDENIED {re.escape(method)} https?://{host}(?::[0-9]+)?/")
else:
    pattern = re.compile(rf"\bDENIED (?:{caller})\([0-9]+\) -> {host}:[0-9]+(?![0-9])")
stamp = re.compile(r"^\[([0-9]+(?:\.[0-9]+)?)\]")
newest = time.time()
for line in sys.stdin:
    match = stamp.match(line)
    if not match or not pattern.search(line):
        continue
    stamped = float(match.group(1))
    if mark_mode:
        newest = max(newest, stamped)
    elif stamped > after:
        print(line.strip())
        sys.exit(0)
if mark_mode:
    print(f"{newest:.6f}")
    sys.exit(0)
sys.exit(1)
DENIALS_PY
cat > "$WORKDIR/procs.py" <<'PROCS'
"""Print "PROCS <n> <pids>" for this user's other processes whose command line contains argv[1]."""

import os
import sys

pattern, me, uid = sys.argv[1], os.getpid(), os.getuid()
pids = []
for name in os.listdir("/proc"):
    if not name.isdigit() or int(name) == me:
        continue
    try:
        with open(f"/proc/{name}/status") as fh:
            owner = [int(u) for line in fh if line.startswith("Uid:") for u in line.split()[1:]]
        with open(f"/proc/{name}/stat", "rb") as fh:
            state = fh.read().rpartition(b")")[2].split()[0]
        with open(f"/proc/{name}/cmdline", "rb") as fh:
            cmdline = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        continue
    if uid in owner and state not in (b"Z", b"X") and pattern in cmdline:
        pids.append(int(name))
print(f"PROCS {len(pids)} {','.join(map(str, sorted(pids)))}")
PROCS
cat > "$WORKDIR/under_claude.sh" <<'UNDER'
#!/bin/bash
# under_claude.sh CMD...: run CMD as a descendant of the claude binary and
# print its output, as "codex sandbox -- CMD" does for codex. Claude Code has
# no such subcommand, so CMD runs from a SessionStart hook, which stops
# claude once CMD is done, while claude still waits for the hook and before
# it sends its prompt.
set -u
if [[ "${1:-}" == --hook ]]; then
    mapfile -d '' args < "$2"
    "${args[@]}" > "$3.part" 2>&1
    mv "$3.part" "$3"
    pid=$$
    while [[ "$pid" -gt 1 ]]; do
        stat="$(< "/proc/$pid/stat")"
        read -r _ pid _ <<<"${stat##*) }"
        if [[ "$(readlink "/proc/$pid/exe")" == /usr/local/bin/claude ]]; then
            kill -TERM "$pid"
            break
        fi
    done
    exit 0
fi
dir="$(mktemp -d)"
printf '%s\0' "$@" > "$dir/args"
settings="$(python3 -c '
import json, sys
hook = {"type": "command", "command": sys.argv[1]}
print(json.dumps({"hooks": {"SessionStart": [{"hooks": [hook]}]}}))
' "bash $0 --hook $dir/args $dir/out")"
# A scratch config dir and no plugin seed or sync, so claude starts no
# plugin MCP servers that would outlive it.
env -u CLAUDE_CODE_PLUGIN_SEED_DIR -u CLAUDE_CODE_SYNC_PLUGIN_INSTALL \
    CLAUDE_CONFIG_DIR="$dir/config" CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    timeout 60 claude -p --strict-mcp-config --settings "$settings" "Reply with OK." \
    >/dev/null 2>&1 || true
if [[ -f "$dir/out" ]]; then
    cat "$dir/out"
else
    echo "UNDER_CLAUDE: the SessionStart hook did not run"
fi
rm -rf "$dir"
UNDER
# The fake Responses API for section 10. It listens on all addresses (the
# sandbox reaches it through host.openshell.internal, like the collector),
# answers a streamed POST .../responses with response.created at once, holds
# the stream open for STALL seconds and then completes it with usage, so
# Codex runs for that long and exports its telemetry at the end.
MOCK="$TMPDIR_E2E/mock_responses.py"
cat > "$MOCK" <<'MOCK_PY'
"""Usage: mock_responses.py STALL_SECONDS PORT_FILE LOG_FILE."""

import http.server
import json
import sys
import time

stall, port_file, log_file = float(sys.argv[1]), sys.argv[2], sys.argv[3]


def log(line):
    with open(log_file, "a") as fh:
        fh.write(f"{time.time():.3f} {line}\n")


def event(kind, **fields):
    data = json.dumps({"type": kind, **fields})
    return f"event: {kind}\ndata: {data}\n\n".encode()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = b'{"object": "list", "data": []}'
        log(f"GET {self.path}")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        log(f"POST {self.path}")
        if not self.path.endswith("/responses"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        response = {"id": "resp_e2e", "object": "response", "status": "in_progress"}
        self.wfile.write(event("response.created", response=response))
        self.wfile.flush()
        time.sleep(stall)
        item = {
            "type": "message",
            "id": "msg_e2e",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "pong", "annotations": []}],
        }
        self.wfile.write(event("response.output_item.done", output_index=0, item=item))
        usage = {
            "input_tokens": 21,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 3,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 24,
        }
        done = {**response, "status": "completed", "output": [item], "usage": usage}
        self.wfile.write(event("response.completed", response=done))
        self.wfile.flush()
        log(f"COMPLETED {self.path}")

    def log_message(self, format, *args):
        pass


server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)
with open(port_file, "w") as fh:
    fh.write(str(server.server_address[1]))
server.serve_forever()
MOCK_PY
PROBE="/sandbox/$(basename "$WORKDIR")/probe.py"
PROCS="/sandbox/$(basename "$WORKDIR")/procs.py"
UNDER_CLAUDE="/sandbox/$(basename "$WORKDIR")/under_claude.sh"
PY_PROBE=(python3 "$PROBE")
CODEX_EXEC=(codex sandbox -c 'sandbox_mode="danger-full-access"' --)
GITHUB_URL=https://github.com/

# --- Start from a clean gateway and sandbox ---
# setup() cannot reuse a "ci" sandbox this run did not record in its fresh
# identity file, so an earlier run's leftover (e2e-openshell-sandbox.sh stops
# with "|| true") would fail it.
agentic-ci stop --backend openshell --harness codex >/dev/null 2>&1 || true

# ============================================================================
print_header "=== 1. No profile: presets are closed ==="
NOPROFILE_LOG="$TMPDIR_E2E/setup-noprofile.log"
if driver setup > "$NOPROFILE_LOG" 2>&1; then
    pass "sandbox created without a profile"
else
    fail "sandbox created without a profile"
    cat "$NOPROFILE_LOG"
    exit 1
fi
assert_ok "no profile: policy source is the built-in default" \
    grep -q "Policy source: built-in default" "$NOPROFILE_LOG"
assert_ok "no profile: identity has no profile hash" \
    python3 -c "import json,sys; sys.exit('profile_hash' in json.load(open(sys.argv[1])))" \
    "$AGENTIC_CI_OPENSHELL_STATE"
assert_ok "setup shim is in the sandbox image" \
    openshell sandbox exec --name "$SANDBOX" --no-tty -- test -x "$SHIM"
# The workload has no network of its own; OpenShell writes resolv.conf for
# its policy DNS relay (the sandbox images no longer bake one in).
assert_ok "sandbox resolv.conf points at the policy DNS relay" \
    openshell sandbox exec --name "$SANDBOX" --no-tty -- grep -qx "nameserver 127.0.0.53" /etc/resolv.conf

expect DENIED "no profile: npm from bare exec" -- "${PY_PROBE[@]}" "$NPM_URL"
expect DENIED "no profile: goproxy from bare exec" -- "${PY_PROBE[@]}" "$GOPROXY_URL"
expect DENIED "no profile: crates index from bare exec" -- "${PY_PROBE[@]}" "$CRATES_URL"
expect DENIED "no profile: npm from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"
expect DENIED "no profile: npm from codex" -- "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$NPM_URL"

# ============================================================================
print_header "=== 2. Profile (npm, goproxy, pypi, crates): setup phase ==="
PROFILE_LOG="$TMPDIR_E2E/setup-profile.log"
if driver setup --profile-json "$PROFILE" > "$PROFILE_LOG" 2>&1; then
    pass "sandbox recreated with a profile"
else
    fail "sandbox recreated with a profile"
    cat "$PROFILE_LOG"
    exit 1
fi
assert_ok "profile: a new profile recreates the sandbox" \
    grep -q "Sandbox identity changed" "$PROFILE_LOG"
assert_ok "profile: policy source is the sandbox profile" \
    grep -q "Policy source: sandbox profile" "$PROFILE_LOG"
assert_ok "profile: the raw endpoints for preset hosts are replaced, with a warning" \
    grep -q "WARNING: 2 egress endpoint(s) for an egress preset host replaced" "$PROFILE_LOG"
assert_ok "profile: identity records the profile hash" \
    python3 -c "import json,sys; sys.exit('profile_hash' not in json.load(open(sys.argv[1])))" \
    "$AGENTIC_CI_OPENSHELL_STATE"
policy_snapshot 0-create

assert_ok "switch to the setup phase" driver phase setup --profile-json "$PROFILE"
policy_snapshot 1-setup

expect ALLOWED "setup: npm from shim -> python" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"
expect ALLOWED "setup: npm from shim -> bash -> python" -- \
    "$SHIM" bash -c 'python3 "$0" "$1"' "$PROBE" "$NPM_URL"
expect ALLOWED "setup: goproxy from shim -> python" -- "$SHIM" "${PY_PROBE[@]}" "$GOPROXY_URL"
expect ALLOWED "setup: crates index from shim -> python" -- "$SHIM" "${PY_PROBE[@]}" "$CRATES_URL"
expect DENIED "setup: npm from bare bash -> python" -- \
    bash -c 'python3 "$0" "$1"' "$PROBE" "$NPM_URL"
expect DENIED "setup: npm from bare python" -- "${PY_PROBE[@]}" "$NPM_URL"
expect DENIED "setup: example.com from the shim" -- "$SHIM" "${PY_PROBE[@]}" https://example.com/
expect DENIED "setup: dl.google.com from the shim" -- \
    "$SHIM" "${PY_PROBE[@]}" https://dl.google.com/
expect DENIED "setup: api.openai.com from the shim via python" -- \
    "$SHIM" "${PY_PROBE[@]}" https://api.openai.com/v1/models
# The agent's rules are parked while the shim's egress is open, so running an
# agent binary under the shim gains no agent egress.
expect DENIED "setup: github.com from shim -> codex -> python" -- \
    "$SHIM" "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$GITHUB_URL"
expect DENIED "setup: api.openai.com from shim -> codex -> python" -- \
    "$SHIM" "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" https://api.openai.com/v1/models
expect DENIED "setup: github.com from codex -> python" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$GITHUB_URL"

# A process the shim leaves behind (setsid double fork) is reparented away
# from the shim, so it loses the shim's egress once the shim has exited.
ORPHAN_OUT=/tmp/agentic-ci-e2e-orphan.out
openshell sandbox exec --name "$SANDBOX" --no-tty -- rm -f "$ORPHAN_OUT" >/dev/null 2>&1 || true
ORPHAN_MARK="$(denial_mark "$PY_CALLER" registry.npmjs.org)"
openshell sandbox exec --name "$SANDBOX" --no-tty -- "$SHIM" bash -c \
    'setsid -f sh -c "sleep 3; python3 \"\$0\" \"\$1\" > \"\$2\" 2>&1" "$0" "$1" "$2"' \
    "$PROBE" "$NPM_URL" "$ORPHAN_OUT" >/dev/null 2>&1 || true
ORPHAN_RESULT=""
for _ in $(seq 1 20); do
    sleep 2
    ORPHAN_RESULT="$(openshell sandbox exec --name "$SANDBOX" --no-tty -- \
        cat "$ORPHAN_OUT" 2>/dev/null || true)"
    grep -q "^PROBE" <<<"$ORPHAN_RESULT" && break
done
if grep -q "^PROBE BLOCKED" <<<"$ORPHAN_RESULT" &&
    denial_logged "$ORPHAN_MARK" "$PY_CALLER" registry.npmjs.org >/dev/null; then
    pass "setup: npm from a process orphaned after the shim exited (DENIED, logged)"
else
    fail "setup: npm from a process orphaned after the shim exited: expected DENIED with a log line"
    echo "  Got: ${ORPHAN_RESULT:0:240}"
fi

# ============================================================================
print_header "=== 3. Agent phase ==="
assert_ok "switch to the agent phase" driver phase agent --profile-json "$PROFILE"
policy_snapshot 2-agent

expect DENIED "agent: npm from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"
expect DENIED "agent: goproxy from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$GOPROXY_URL"
expect DENIED "agent: crates index from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$CRATES_URL"
expect ALLOWED "agent: crates index from codex (agent-phase preset)" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$CRATES_URL"
expect ALLOWED "agent: npm from codex (agent-phase preset)" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$NPM_URL"
expect ALLOWED "agent: github.com from codex (agent rules restored)" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$GITHUB_URL"
expect DENIED "agent: example.com from codex" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" https://example.com/

# ============================================================================
print_header "=== 4. Validate phase, then agent again ==="
assert_ok "switch to the validate phase" driver phase validate --profile-json "$PROFILE"
policy_snapshot 3-validate

expect ALLOWED "validate: npm from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"
expect DENIED "validate: npm from bare python" -- "${PY_PROBE[@]}" "$NPM_URL"
expect DENIED "validate: github.com from shim -> codex -> python" -- \
    "$SHIM" "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$GITHUB_URL"

assert_ok "switch back to the agent phase" driver phase agent --profile-json "$PROFILE"
policy_snapshot 4-agent

expect DENIED "agent again: npm from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"
expect ALLOWED "agent again: github.com from codex" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" "$GITHUB_URL"

# Reusing the sandbox (same profile) after a run stopped in the setup phase
# must put the agent phase back before anything else runs.
assert_ok "switch to the setup phase before a reuse" \
    driver phase setup --profile-json "$PROFILE"
REUSE_LOG="$TMPDIR_E2E/setup-reuse.log"
if driver setup --profile-json "$PROFILE" > "$REUSE_LOG" 2>&1; then
    pass "sandbox reused with the same profile"
else
    fail "sandbox reused with the same profile"
    cat "$REUSE_LOG"
fi
assert_ok "reuse: the existing sandbox is kept" grep -q "Sandbox already exists" "$REUSE_LOG"
policy_snapshot 5-reuse
expect DENIED "reuse: npm from the shim" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"

# ============================================================================
print_header "=== 5. Policy structure across switches ==="
POLICY_CHECK="$(python3 - "$TMPDIR_E2E" "$SHIM" /proc/agentic-ci-parked 2>&1 <<'CHECK'
import json
import sys
from pathlib import Path

run_dir, shim, parked = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
names = ["0-create", "1-setup", "2-agent", "3-validate", "4-agent", "5-reuse"]
agent_names = ["0-create", "2-agent", "4-agent", "5-reuse"]
shim_names = ["1-setup", "3-validate"]
policies = {n: json.loads((run_dir / f"policy-{n}.json").read_text())["policy"] for n in names}
static = {n: {k: v for k, v in p.items() if k != "network_policies"} for n, p in policies.items()}
rules = {n: p["network_policies"] for n, p in policies.items()}


def phase_rules(name):
    return {k: v for k, v in rules[name].items() if k.startswith("agentic_ci_phase_")}


def shim_bound(name):
    return [k for k, v in rules[name].items() if any(b.get("path") == shim for b in v["binaries"])]


def unparked(rule):
    paths = [b["path"].removeprefix(parked) for b in rule["binaries"]]
    return {**rule, "binaries": [{"path": p} for p in paths]}


def agent_rules(name):
    return {k: v for k, v in rules[name].items() if not k.startswith("agentic_ci_phase_")}


checks = {
    "static_fields_unchanged": all(static[n] == static["0-create"] for n in names),
    "filesystem_policy_present": "filesystem_policy" in static["0-create"],
    "agent_restores_create_rules": all(rules[n] == rules["0-create"] for n in agent_names),
    "no_shim_rule_at_create": not shim_bound("0-create"),
    "no_parked_binary_in_agent_phase": all(
        not b["path"].startswith(parked)
        for n in agent_names
        for v in rules[n].values()
        for b in v["binaries"]
    ),
    "no_empty_binaries": all(v["binaries"] for n in names for v in rules[n].values()),
}
for n in shim_names:
    checks[f"{n}_rules_shim_only"] = bool(phase_rules(n)) and all(
        v["binaries"] == [{"path": shim}] for v in phase_rules(n).values()
    )
    checks[f"{n}_shim_only_in_phase_rules"] = set(shim_bound(n)) == set(phase_rules(n))
    checks[f"{n}_agent_rules_all_parked"] = all(
        b["path"].startswith(parked + "/") for v in agent_rules(n).values() for b in v["binaries"]
    )
    checks[f"{n}_agent_rules_otherwise_unchanged"] = {
        k: unparked(v) for k, v in agent_rules(n).items()
    } == rules["0-create"]
    checks[f"{n}_preset_rules_l7_read_only_enforced"] = all(
        {k: ep.get(k) for k in ("access", "protocol", "enforcement")}
        == {"access": "read-only", "protocol": "rest", "enforcement": "enforce"}
        for v in phase_rules(n).values()
        for ep in v["endpoints"]
    )


# The defaults hold pypi.org and files.pythonhosted.org as L4 endpoints, and
# the profile's raw endpoints cover registry.npmjs.org and (by wildcard)
# storage.googleapis.com with write access; each preset host must still be a
# single L7 read-only endpoint, for the agent and for the shim.
preset_hosts = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "proxy.golang.org",
    "storage.googleapis.com",
    "index.crates.io",
    "static.crates.io",
)
for name, where in (("0-create", "agent"), ("1-setup", "setup"), ("3-validate", "validate")):
    for host in preset_hosts:
        found = [
            ep
            for rule_name, v in rules[name].items()
            if where == "agent" or rule_name.startswith("agentic_ci_phase_")
            for ep in v["endpoints"]
            if ep.get("host") == host
        ]
        checks[f"{where}_{host}_single_l7_read_only_endpoint"] = len(found) == 1 and all(
            (ep.get("access"), ep.get("protocol"), ep.get("enforcement"))
            == ("read-only", "rest", "enforce")
            for ep in found
        )
checks["raw_wildcard_for_a_preset_host_never_applied"] = not any(
    ep.get("host") == "*.googleapis.com"
    for n in names
    for v in rules[n].values()
    for ep in v["endpoints"]
)
for name, ok in checks.items():
    print(f"POLICY_CHECK {name}={'ok' if ok else 'fail'}")
CHECK
)" || true
if grep -q "^POLICY_CHECK " <<<"$POLICY_CHECK"; then
    while read -r line; do
        name="${line#POLICY_CHECK }"
        if [[ "$name" == *=ok ]]; then pass "policy: ${name%=ok}"; else fail "policy: $name"; fi
    done < <(grep "^POLICY_CHECK " <<<"$POLICY_CHECK")
else
    fail "policy: structure checks did not run"
    echo "  Got: ${POLICY_CHECK:0:400}"
fi

# ============================================================================
print_header "=== 6. Presets are read-only at L7 ==="
# Reads succeed, including the Go proxy's redirect of a module zip to Cloud
# Storage. Writes to the preset hosts get the proxy's own 403 (L7DENIED), not
# a CONNECT refusal and not a remote error: the request never leaves the
# sandbox. The write targets do not exist; without L7 enforcement the remote
# would answer them (ALLOWED http=404).
NPM_PKG_URL=https://registry.npmjs.org/is-number
# npm and pnpm fetch a scoped package as /@scope%2fname; the L7 check rejects
# an encoded slash unless the npm preset allows it.
NPM_SCOPED_URL=https://registry.npmjs.org/@types%2fis-number
GO_LIST_URL=https://proxy.golang.org/rsc.io/quote/@v/list
GO_ZIP_REDIRECT_URL=https://proxy.golang.org/github.com/aws/aws-sdk-go/@v/v1.55.5.zip
PYPI_SIMPLE_URL=https://pypi.org/simple/six/
# cargo's sparse index file for cfg-if and the crate download its config.json names.
CRATES_INDEX_URL=https://index.crates.io/cf/g-/cfg-if
CRATE_DOWNLOAD_URL=https://static.crates.io/crates/cfg-if/1.0.0/download
CRATES_WRITE_URL=https://index.crates.io/agentic-ci-e2e-l7-probe
NPM_WRITE_URL=https://registry.npmjs.org/agentic-ci-e2e-l7-probe
GCS_WRITE_URL=https://storage.googleapis.com/agentic-ci-e2e-l7-probe/probe.txt

# l7_checks LABEL CMD_PREFIX...: run every L7 probe under CMD_PREFIX.
l7_checks() {
    local where="$1"; shift
    expect "ALLOWED http=20[06] host=registry.npmjs.org" "$where: GET npm package" -- \
        "$@" "${PY_PROBE[@]}" "$NPM_PKG_URL"
    expect "ALLOWED http=20[06] host=registry.npmjs.org" "$where: GET scoped npm package" -- \
        "$@" "${PY_PROBE[@]}" "$NPM_SCOPED_URL"
    expect "ALLOWED http=20[06] host=proxy.golang.org" "$where: GET Go module list" -- \
        "$@" "${PY_PROBE[@]}" "$GO_LIST_URL"
    expect "ALLOWED http=20[06] host=storage.googleapis.com" \
        "$where: GET Go module zip through the redirect to Cloud Storage" -- \
        "$@" "${PY_PROBE[@]}" "$GO_ZIP_REDIRECT_URL"
    expect "ALLOWED http=20[06] host=pypi.org" "$where: GET PyPI simple index" -- \
        "$@" "${PY_PROBE[@]}" "$PYPI_SIMPLE_URL"
    expect "ALLOWED http=20[06] host=index.crates.io" "$where: GET crates.io sparse index" -- \
        "$@" "${PY_PROBE[@]}" "$CRATES_INDEX_URL"
    expect "ALLOWED http=20[06] host=static.crates.io" "$where: GET crate download" -- \
        "$@" "${PY_PROBE[@]}" "$CRATE_DOWNLOAD_URL"
    local method
    for method in PUT POST; do
        expect L7DENIED "$where: $method to registry.npmjs.org" -- \
            "$@" "${PY_PROBE[@]}" "$NPM_WRITE_URL" "$method"
        expect L7DENIED "$where: $method to storage.googleapis.com" -- \
            "$@" "${PY_PROBE[@]}" "$GCS_WRITE_URL" "$method"
        expect L7DENIED "$where: $method to index.crates.io" -- \
            "$@" "${PY_PROBE[@]}" "$CRATES_WRITE_URL" "$method"
    done
}

# expect_output PATTERN DESC -- CMD...: run CMD in the sandbox and look for
# PATTERN (grep -E) in its output.
expect_output() {
    local pattern="$1" desc="$2"; shift 3
    local out
    out="$(timeout 180 openshell sandbox exec --name "$SANDBOX" --no-tty -- "$@" 2>&1 || true)"
    if grep -qE "$pattern" <<<"$out"; then
        pass "$desc"
    else
        fail "$desc"
        echo "  Got: $(tr '\n' ' ' <<<"$out" | tail -c 400)"
    fi
}

# The reused sandbox is in the agent phase: the agent's preset rules apply.
l7_checks "agent, codex" "${CODEX_EXEC[@]}"
expect_output '^7\.0\.0$' "agent: npm view of a scoped package under codex" -- \
    "${CODEX_EXEC[@]}" npm view --cache /tmp/agentic-ci-e2e-npm @types/is-number@7.0.0 version

assert_ok "switch to the setup phase for the L7 checks" \
    driver phase setup --profile-json "$PROFILE"
l7_checks "setup, shim" "$SHIM"

# Real package managers through the shim. The sandbox image has npm and uv;
# pip and go are not in it (toolchains arrive with the profile's toolchains).
expect_output '^7\.0\.0$' "setup: npm view through the shim" -- \
    "$SHIM" npm view --cache /tmp/agentic-ci-e2e-npm is-number@7.0.0 version
expect_output '^7\.0\.0$' "setup: npm view of a scoped package through the shim" -- \
    "$SHIM" npm view --cache /tmp/agentic-ci-e2e-npm @types/is-number@7.0.0 version
expect_output 'is-number-7\.0\.0\.tgz' "setup: npm pack through the shim" -- \
    "$SHIM" bash -c 'cd /tmp && npm pack --cache /tmp/agentic-ci-e2e-npm is-number@7.0.0'
expect_output '^UV_OK$' "setup: uv pip install from PyPI through the shim" -- \
    "$SHIM" bash -c 'rm -rf /tmp/agentic-ci-e2e-uv &&
        uv pip install --quiet --no-cache --python python3 --target /tmp/agentic-ci-e2e-uv \
            six==1.16.0 && test -f /tmp/agentic-ci-e2e-uv/six.py && echo UV_OK'
# npm prints the error field of the proxy's JSON 403 body.
expect_output 'policy_denied' "setup: npm publish through the shim is refused by the proxy" -- \
    "$SHIM" bash -c 'd=/tmp/agentic-ci-e2e-publish && rm -rf "$d" && mkdir -p "$d" && cd "$d" &&
        printf "%s\n" "{\"name\": \"agentic-ci-e2e-l7-probe\", \"version\": \"0.0.0\"}" \
            > package.json &&
        printf "%s\n" "//registry.npmjs.org/:_authToken=npm_fakeagenticcie2e" > .npmrc &&
        npm publish --cache /tmp/agentic-ci-e2e-npm --userconfig .npmrc'

assert_ok "switch back to the agent phase after the L7 checks" \
    driver phase agent --profile-json "$PROFILE"

# ============================================================================
print_header "=== 7. Leftover processes are killed before a shim phase ==="
# sx CMD...: run CMD in the sandbox and print its output. --no-login-shell,
# as the backend's own execs use, so the ~/.bash_profile planted below only
# runs where a check wants it to.
sx() {
    timeout 90 openshell sandbox exec --name "$SANDBOX" --no-tty --no-login-shell -- "$@" 2>&1 ||
        true
}
# procs PATTERN: "<count> <pids>" of sandbox-user processes whose command line has PATTERN.
procs() { sx python3 "$PROCS" "$1" | sed -n 's/^PROCS //p'; }

MAIN_PID="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["main_process"]["pid"])' \
    "$AGENTIC_CI_OPENSHELL_STATE" 2>/dev/null || true)"
if [[ "$MAIN_PID" =~ ^[0-9]+$ ]]; then
    pass "identity records the sandbox's main process (pid $MAIN_PID)"
else
    fail "identity records the sandbox's main process"
fi
if [[ "$(procs "sleep infinity")" == "1 $MAIN_PID" ]]; then
    pass "the recorded main process is the sandbox's sleep infinity"
else
    fail "the recorded main process is the sandbox's sleep infinity: got $(procs "sleep infinity")"
fi

# What an agent could leave behind, started from a codex descendant: a nohup
# background job, a setsid daemon, a process with the main process's exact
# command line, and a setsid daemon that keeps running the shim to reach npm.
POLLER_OUT=/tmp/agentic-ci-e2e-poller.out
sx rm -f "$POLLER_OUT" >/dev/null
POLLER_MARK="$(denial_mark "$PY_CALLER" registry.npmjs.org)"
# shellcheck disable=SC2016 # expanded inside the sandbox
sx "${CODEX_EXEC[@]}" bash -c '
    nohup sleep 3601 >/dev/null 2>&1 &
    setsid -f sleep 3602 >/dev/null 2>&1
    nohup sleep infinity >/dev/null 2>&1 &
    setsid -f bash -c "while :; do \"\$1\" python3 \"\$2\" \"\$3\" >> \"\$4\" 2>&1; sleep 1; done" \
        agentic-ci-e2e-poller "$0" "$1" "$2" "$3" >/dev/null 2>&1
    echo LEFT_BEHIND' "$SHIM" "$PROBE" "$NPM_URL" "$POLLER_OUT" >/dev/null
sleep 4
assert_ok "agent: the nohup job outlives its exec" test "$(procs "sleep 3601" | cut -d' ' -f1)" = 1
assert_ok "agent: the setsid daemon outlives its exec" test "$(procs "sleep 3602" | cut -d' ' -f1)" = 1
assert_ok "agent: the shim poller outlives its exec" \
    test "$(procs agentic-ci-e2e-poller | cut -d' ' -f1)" = 1
assert_ok "agent: a second process has the main process's command line" \
    test "$(procs "sleep infinity" | cut -d' ' -f1)" = 2
# An agent can also write ~/.bash_profile, which a login-shell exec ("bash
# -lc", OpenShell's default) sources before its command: a shell function
# named /usr/bin/python3 forges the leftover scan's and the provider probe's
# output, and an EXIT trap starts a daemon once the command is done. The
# backend's execs pass --no-login-shell, so neither may ever run in a switch.
PROFILE_HITS=/tmp/agentic-ci-e2e-profile-hits
# shellcheck disable=SC2016 # expanded inside the sandbox
sx "${CODEX_EXEC[@]}" bash -c '
    rm -f "$0"
    if [ -e ~/.bash_profile ]; then cp -p ~/.bash_profile ~/.agentic-ci-e2e-bash_profile.orig; fi
    cat >> ~/.bash_profile <<EOF
function /usr/bin/python3 { echo PROFILE_FUNCTION >> $0; printf "CANDIDATES 1\nMAIN 1 1\nLEFT 0\nDETACHED\n"; }
trap "echo PROFILE_TRAP >> $0; setsid -f sleep 3605 >/dev/null 2>&1" EXIT
EOF
    echo PLANTED' "$PROFILE_HITS" >/dev/null
# Control: a login-shell exec runs the planted function and trap.
FORGED="$(timeout 90 openshell sandbox exec --name "$SANDBOX" --no-tty -- \
    /usr/bin/python3 -I -S -c 'print("REAL")' 2>&1 || true)"
sleep 1
if grep -q "^LEFT 0" <<<"$FORGED" && ! grep -q REAL <<<"$FORGED" &&
    [[ "$(sx cat "$PROFILE_HITS" | tr '\n' ' ')" == "PROFILE_FUNCTION PROFILE_TRAP " ]] &&
    [[ "$(procs "sleep 3605" | cut -d' ' -f1)" == 1 ]]; then
    pass "agent: control: a login-shell exec runs the planted python3 function and EXIT trap"
else
    fail "agent: control: a login-shell exec runs the planted python3 function and EXIT trap"
    echo "  Got: $(tr '\n' ' ' <<<"$FORGED" | cut -c1-200) hits: $(sx cat "$PROFILE_HITS" | tr '\n' ' ')"
fi
sx rm -f "$PROFILE_HITS" >/dev/null

POLLER_BEFORE="$(sx cat "$POLLER_OUT")"
if grep -q "^PROBE BLOCKED" <<<"$POLLER_BEFORE" && ! grep -q "^PROBE ALLOWED" <<<"$POLLER_BEFORE" &&
    denial_logged "$POLLER_MARK" "$PY_CALLER" registry.npmjs.org >/dev/null; then
    pass "agent: the leftover gets nothing through the shim (DENIED, logged)"
else
    fail "agent: the leftover gets nothing through the shim"
    echo "  Got: ${POLLER_BEFORE:0:240}"
fi

VALIDATE_LOG="$TMPDIR_E2E/phase-validate-leftovers.log"
if driver phase validate --profile-json "$PROFILE" > "$VALIDATE_LOG" 2>&1; then
    pass "switch to the validate phase with leftovers running"
else
    fail "switch to the validate phase with leftovers running"
    cat "$VALIDATE_LOG"
fi
assert_ok "validate: the switch reports the killed leftovers" \
    grep -qE "Stopped ([5-9]|[1-9][0-9]+) leftover sandbox process\(es\) before the validate phase" \
    "$VALIDATE_LOG"
if [[ "$(sx sh -c "test -e $PROFILE_HITS && cat $PROFILE_HITS || echo NONE")" == NONE ]]; then
    pass "validate: the planted ~/.bash_profile never ran in the switch's execs"
else
    fail "validate: the planted ~/.bash_profile never ran in the switch's execs"
    echo "  Got: $(sx cat "$PROFILE_HITS" | tr '\n' ' ')"
fi
assert_ok "validate: the switch confirmed the detach with the real probe" \
    grep -q "Credential provider detached for the validate phase" "$VALIDATE_LOG"
for marker in "sleep 3601" "sleep 3602" "sleep 3605" agentic-ci-e2e-poller; do
    got="$(procs "$marker")"
    if [[ "$got" == "0 " ]]; then pass "validate: '$marker' is gone"; else
        fail "validate: '$marker' is gone: got $got"; fi
done
got="$(procs "sleep infinity")"
if [[ "$got" == "1 $MAIN_PID" ]]; then
    pass "validate: only the recorded main process is left, the look-alike is gone"
else
    fail "validate: only the recorded main process is left: got $got"
fi
POLLER_AFTER="$(sx cat "$POLLER_OUT")"
sleep 5
POLLER_LATER="$(sx cat "$POLLER_OUT")"
if [[ "$POLLER_LATER" == "$POLLER_AFTER" ]] && ! grep -q "^PROBE ALLOWED" <<<"$POLLER_LATER"; then
    pass "validate: the leftover never reached npm through the shim, and stopped"
else
    fail "validate: the leftover never reached npm through the shim, and stopped"
    echo "  Got: $(tail -3 <<<"$POLLER_LATER" | tr '\n' ' ' | cut -c1-240)"
fi
# Put ~/.bash_profile back, so the plain execs below run as before.
# shellcheck disable=SC2016 # expanded inside the sandbox
sx bash -c 'if [ -e ~/.agentic-ci-e2e-bash_profile.orig ]; then
        mv ~/.agentic-ci-e2e-bash_profile.orig ~/.bash_profile; else rm -f ~/.bash_profile; fi' \
    >/dev/null
assert_ok "validate: the planted ~/.bash_profile is removed again" \
    test -z "$(sx sh -c 'grep -l agentic-ci-e2e-profile-hits ~/.bash_profile 2>/dev/null')"
assert_ok "validate: the sandbox still runs a new exec" \
    openshell sandbox exec --name "$SANDBOX" --no-tty -- true
expect ALLOWED "validate: npm from a new shim exec" -- "$SHIM" "${PY_PROBE[@]}" "$NPM_URL"

# ============================================================================
# key_provider_checks: detach, placeholder and re-attach checks for one API
# key provider, run by sections 8 (openai, codex) and 9 (api-key, claude).
# Set before calling: HARNESS and HARNESS_IMAGE (for driver), AGENT (label),
# AGENT_EXEC (runs a command under the agent binary), KEY_VAR (the provider
# placeholder's variable), KEY_HOST (the API host), KEY_PROBE (calls the API
# with its first argument or $KEY_VAR), INJECTED (what the API answers when
# the proxy injected the fake key), and optionally INJECTION_LOG_PATTERN (a
# proxy log line proving injection when the API response is not distinctive).
#
# What curl prints when no rule admits it to the API host: OpenShell v0.0.116
# answers the CONNECT with 403, v0.1.x refuses the connect. Either counts only
# with the sandbox log's DENIED line for curl and the host; anything else (a
# DNS failure, a timeout, curl missing) proves nothing.
DENIED_403="CONNECT tunnel failed, response 403"

# key_check WANT DESC -- CMD...: WANT is "injected" or "not-injected".
key_check() {
    local want="$1" desc="$2"; shift 3
    local out mark="" refused="" injected="" logged="" injection_mark=""
    if [[ "$want" == not-injected ]]; then
        mark="$(denial_mark "$CURL_CALLER" "$KEY_HOST")"
    elif [[ -n "${INJECTION_LOG_PATTERN:-}" ]]; then
        injection_mark="$(proxy_log_mark "$INJECTION_LOG_PATTERN")"
    fi
    out="$(timeout 90 openshell sandbox exec --name "$SANDBOX" --no-tty --no-login-shell -- \
        "$@" 2>&1 || true)"
    out="$(tr '\n' ' ' <<<"$out" | cut -c1-200)"
    if grep -qF "$DENIED_403" <<<"$out"; then
        refused=proxy-403
    elif grep -qF "curl: (7) Failed to connect to $KEY_HOST" <<<"$out"; then
        refused=connect
    fi
    if [[ -n "${INJECTED:-}" ]] && grep -qF "$INJECTED" <<<"$out"; then
        injected=1
    fi
    if [[ "$want" == injected && -n "${INJECTION_LOG_PATTERN:-}" ]] &&
        proxy_injection_seen "$injection_mark" "$INJECTION_LOG_PATTERN"; then
        injected=1
    fi
    if [[ "$want" == not-injected && -n "$refused" && -z "$injected" ]] &&
        denial_logged "$mark" "$CURL_CALLER" "$KEY_HOST" >/dev/null; then
        logged=1
    fi
    if { [[ "$want" == injected && -n "$injected" ]]; } || [[ -n "$logged" ]]; then
        pass "$desc ($want${logged:+: $refused, logged})"
    else
        fail "$desc: expected $want"
        echo "  Got: $out"
        # Only a refusal with no injected answer was looked up in the log.
        if [[ "$want" == not-injected && -n "$refused" && -z "$injected" ]]; then
            echo "  Sandbox log: no DENIED line for curl -> $KEY_HOST after $mark"
        elif [[ "$want" == injected && -n "${INJECTION_LOG_PATTERN:-}" ]]; then
            echo "  Proxy log: no successful credential injection for $KEY_HOST after $injection_mark"
        fi
    fi
    return 0
}

# wait_key_env attached|detached: poll a fresh exec (30 s at most) until
# $KEY_VAR holds a provider placeholder, or none.
wait_key_env() {
    local value
    for _ in $(seq 15); do
        value="$(sx printenv "$KEY_VAR" | tr -d '\r\n')"
        if [[ "$1" == attached && "$value" == openshell:resolve:env:* ]] ||
            [[ "$1" == detached && -z "$value" ]]; then
            return 0
        fi
        sleep 2
    done
    return 1
}

key_provider_checks() {
    local phase placeholder phase_log control_log agent_log reattach_log
    local a="$AGENT"
    assert_ok "$a: switch to the agent phase" driver phase agent --profile-json "$PROFILE"
    placeholder="$(sx printenv "$KEY_VAR" | tr -d '\r\n')"
    assert_ok "$a: agent: a new exec gets the $KEY_VAR placeholder" \
        grep -q '^openshell:resolve:env:' <<<"$placeholder"
    key_check injected "$a: agent: $a -> curl" -- "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}"

    for phase in setup validate; do
        phase_log="$TMPDIR_E2E/phase-$phase-provider-$HARNESS.log"
        if driver phase "$phase" --profile-json "$PROFILE" > "$phase_log" 2>&1; then
            pass "$a: switch to the $phase phase"
        else
            fail "$a: switch to the $phase phase"
            cat "$phase_log"
        fi
        assert_ok "$a: $phase: the switch confirmed the detach" \
            grep -q "Credential provider detached for the $phase phase" "$phase_log"
        assert_ok "$a: $phase: a new exec gets no provider placeholder" \
            test -z "$(sx printenv "$KEY_VAR" | tr -d '\r\n')"
        key_check not-injected "$a: $phase: plain curl" -- "${KEY_PROBE[@]}"
        key_check not-injected "$a: $phase: plain curl with the agent-phase placeholder" -- \
            "${KEY_PROBE[@]}" "$placeholder"
        key_check not-injected "$a: $phase: $a -> curl" -- "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}"
        key_check not-injected "$a: $phase: $a -> curl with the agent-phase placeholder" -- \
            "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}" "$placeholder"
        key_check not-injected "$a: $phase: shim -> $a -> curl with the agent-phase placeholder" -- \
            "$SHIM" "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}" "$placeholder"
        if [[ "$phase" == setup ]]; then
            # Control: the refusals above come from the detach. With the provider
            # attached in the setup phase (agent rules parked), the rule
            # composed from its profile still admits the agent binary and the
            # key is injected.
            assert_ok "$a: setup control: attach the provider by hand" \
                openshell sandbox provider attach "$SANDBOX" ci-gcp
            assert_ok "$a: setup control: a new exec gets the placeholder again" \
                wait_key_env attached
            key_check injected "$a: setup control: $a -> curl with the provider attached" -- \
                "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}"
            control_log="$TMPDIR_E2E/phase-setup-control-$HARNESS.log"
            if driver phase setup --profile-json "$PROFILE" > "$control_log" 2>&1; then
                pass "$a: setup control: switch to the setup phase again"
            else
                fail "$a: setup control: switch to the setup phase again"
                cat "$control_log"
            fi
            assert_ok "$a: setup control: the switch detached the provider it saw attached" \
                grep -q "Credential provider detached for the setup phase" "$control_log"
            key_check not-injected "$a: setup control: $a -> curl after the switch" -- \
                "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}"
        else
            # From setup the provider is detached; the switch attaches it
            # first, so the detach it confirms is a change it observed.
            assert_ok "$a: $phase: the provider not seen attached was attached before the detach" \
                grep -q "Credential provider attached for the $phase phase" "$phase_log"
        fi
    done

    agent_log="$TMPDIR_E2E/phase-agent-provider-$HARNESS.log"
    if driver phase agent --profile-json "$PROFILE" > "$agent_log" 2>&1; then
        pass "$a: switch back to the agent phase"
    else
        fail "$a: switch back to the agent phase"
        cat "$agent_log"
    fi
    assert_ok "$a: agent again: the switch confirmed the attach" \
        grep -q "Credential provider attached for the agent phase" "$agent_log"
    # What an agent stored in the agent phase (Codex's auth.json, a Vertex
    # bearer token in the env script) must still resolve after the detach
    # and the attach, so the placeholder must not change.
    assert_ok "$a: agent again: a new exec gets the same $KEY_VAR placeholder as before" \
        test "$(sx printenv "$KEY_VAR" | tr -d '\r\n')" = "$placeholder"
    key_check injected "$a: agent again: $a -> curl authenticates after the re-attach" -- \
        "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}"

    # A run that died in a shim phase leaves the provider detached; reusing
    # the sandbox attaches it again before the agent starts.
    assert_ok "$a: reuse: detach the provider by hand, as a run that died in validate leaves it" \
        openshell sandbox provider detach "$SANDBOX" ci-gcp
    # The supervisor picks the detach up within about 10 s; the reuse must
    # start from a sandbox that is really detached, or it proves nothing.
    assert_ok "$a: reuse: a new exec no longer gets the placeholder" wait_key_env detached
    reattach_log="$TMPDIR_E2E/setup-reuse-detached-$HARNESS.log"
    if driver setup --profile-json "$PROFILE" > "$reattach_log" 2>&1; then
        pass "$a: reuse a sandbox left with the provider detached"
    else
        fail "$a: reuse a sandbox left with the provider detached"
        cat "$reattach_log"
    fi
    assert_ok "$a: reuse: the existing sandbox is kept" \
        grep -q "Sandbox already exists" "$reattach_log"
    assert_ok "$a: reuse: the provider is attached again" \
        grep -q "Credential provider attached for the agent phase" "$reattach_log"
    assert_ok "$a: reuse: a new exec still gets the same $KEY_VAR placeholder" \
        test "$(sx printenv "$KEY_VAR" | tr -d '\r\n')" = "$placeholder"
    key_check injected "$a: reuse: $a -> curl authenticates" -- \
        "${AGENT_EXEC[@]}" "${KEY_PROBE[@]}"
}

# ============================================================================
print_header "=== 8. The OpenAI key provider is detached during setup and validate ==="
AGENT=codex
AGENT_EXEC=("${CODEX_EXEC[@]}")
KEY_VAR=OPENAI_API_KEY
KEY_HOST=api.openai.com
# OpenAI's response remains a useful credential signal.
INJECTION_LOG_PATTERN=""
# OpenAI's 401 echoes the key masked, which shows the proxy injected it.
# shellcheck disable=SC2016 # expanded inside the sandbox
KEY_PROBE=(bash -c 'curl -sS --max-time 20 https://api.openai.com/v1/models \
    -H "Authorization: Bearer ${1:-$OPENAI_API_KEY}" 2>&1 | head -c 200' key-probe)
INJECTED="Incorrect API key provided: sk-e2e"
key_provider_checks

# ============================================================================
print_header "=== 9. The Anthropic key provider (api-key auth) is detached too ==="
# The same checks for the Claude Code harness with an Anthropic API key: the
# agentic-ci-anthropic provider, ANTHROPIC_API_KEY in the exec env and the
# claude binary. Switching harness and auth mode recreates the sandbox and
# the provider.
HARNESS=claude-code
HARNESS_IMAGE="$CLAUDE_SANDBOX"
export ANTHROPIC_API_KEY="$FAKE_ANTHROPIC_API_KEY"
CLAUDE_LOG="$TMPDIR_E2E/setup-claude.log"
if driver setup --profile-json "$PROFILE" > "$CLAUDE_LOG" 2>&1; then
    pass "claude: sandbox created with api-key auth and the profile"
    assert_ok "claude: the auth mode change recreated the sandbox and provider" \
        grep -q "Auth mode changed; recreating OpenShell sandbox and provider" "$CLAUDE_LOG"
    AGENT=claude
    AGENT_EXEC=(bash "$UNDER_CLAUDE")
    ANCESTOR_SCRIPT='
import os
pid = os.getppid()
while pid > 1:
    if os.readlink(f"/proc/{pid}/exe") == "/usr/local/bin/claude":
        print("UNDER_CLAUDE_BINARY")
        break
    with open(f"/proc/{pid}/stat") as fh:
        pid = int(fh.read().rpartition(")")[2].split()[1])
'
    KEY_VAR=ANTHROPIC_API_KEY
    KEY_HOST=api.anthropic.com
    # The rules match a caller by its ancestors' binaries, so AGENT_EXEC must
    # put the claude binary in the parent chain, as codex sandbox does.
    assert_ok "claude: the wrapper runs a command under the claude binary" \
        grep -q UNDER_CLAUDE_BINARY <<<"$(sx "${AGENT_EXEC[@]}" python3 -c "$ANCESTOR_SCRIPT")"
    # Anthropic changed its authentication errors so a fake key and an
    # unresolved placeholder both produce "invalid x-api-key". Use the proxy's
    # request log instead: an ALLOWED request with no credential_unavailable
    # record proves that the provider resolved the placeholder and injected
    # the fake key before the request was sent. v0.1.2 logs the URL as
    # "http://api.anthropic.com:443/...", v0.1.6 as
    # "https://api.anthropic.com/..." (NVIDIA/OpenShell#4684).
    # shellcheck disable=SC2016 # expanded inside the sandbox
    KEY_PROBE=(bash -c 'curl -sS --max-time 20 https://api.anthropic.com/v1/models \
        -H "x-api-key: ${1:-$ANTHROPIC_API_KEY}" -H "anthropic-version: 2023-06-01" 2>&1 |
        head -c 200' key-probe)
    INJECTED=""
    INJECTION_LOG_PATTERN='ALLOWED (GET|POST) https?://api\.anthropic\.com(:443)?/v1/models'
    key_provider_checks
else
    fail "claude: sandbox created with api-key auth and the profile"
    cat "$CLAUDE_LOG"
fi

# ============================================================================
print_header "=== 10. Codex telemetry reaches the collector after a phase switch ==="
# Back to Codex (openai auth), which recreates the sandbox and provider. The
# driver starts agentic-ci's collector, creates the sandbox with its rule,
# switches to setup and back to agent, and runs Codex through the harness
# against the fake Responses API, which holds the response for STALL seconds.
HARNESS=codex
HARNESS_IMAGE="$CODEX_SANDBOX"
unset ANTHROPIC_API_KEY
STALL="${E2E_OTLP_STALL_SECONDS:-45}"
MOCK_LOG="$TMPDIR_E2E/mock-responses.log"
MOCK_PORT_FILE="$TMPDIR_E2E/mock-responses.port"
python3 "$MOCK" "$STALL" "$MOCK_PORT_FILE" "$MOCK_LOG" &
MOCK_PID=$!
for _ in $(seq 50); do
    [[ -s "$MOCK_PORT_FILE" ]] && break
    sleep 0.1
done
MOCK_PORT="$(cat "$MOCK_PORT_FILE" 2>/dev/null || true)"
OTLP_LOG="$TMPDIR_E2E/otlp-run.log"
if [[ "$MOCK_PORT" =~ ^[0-9]+$ ]] &&
    timeout $((STALL + 900)) "$(agentic_python)" "$SCRIPT_DIR/openshell_profile_driver.py" \
        otlp-run --harness codex --image "$CODEX_SANDBOX" --workdir "$WORKDIR" \
        --profile-json "$PROFILE" --mock-port "$MOCK_PORT" --stall-seconds "$STALL" \
        > "$OTLP_LOG" 2>&1 && grep -q "^DRIVER_OK otlp-run" "$OTLP_LOG"; then
    pass "otlp: Codex ran through the harness after the phase switches"
else
    fail "otlp: Codex ran through the harness after the phase switches"
    tail -60 "$OTLP_LOG" 2>/dev/null || true
fi
kill "$MOCK_PID" 2>/dev/null || true
MOCK_PID=""
grep "^OTLP_" "$OTLP_LOG" 2>/dev/null || true
assert_ok "otlp: the driver switched to the setup phase" \
    grep -q "Switching sandbox egress to the setup phase" "$OTLP_LOG"
assert_ok "otlp: and back to the agent phase before the run" \
    grep -q "Switching sandbox egress to the agent phase" "$OTLP_LOG"
# otlp_field LINE KEY: the value of KEY=... on the driver's OTLP_<LINE> line.
otlp_field() { sed -n "s/^OTLP_$1 .*\b$2=\([^ ]*\).*/\1/p" "$OTLP_LOG" | head -1; }
assert_ok "otlp: Codex reached the fake Responses API through host.openshell.internal" \
    grep -q "POST /v1/responses" "$MOCK_LOG"
assert_ok "otlp: the fake response was held for ${STALL}s and completed" \
    grep -q "COMPLETED /v1/responses" "$MOCK_LOG"
assert_ok "otlp: the Codex run exited 0 (got $(otlp_field RUN rc))" \
    test "$(otlp_field RUN rc)" = 0
RUN_SECONDS="$(otlp_field RUN seconds)"
assert_ok "otlp: the Codex run lasted at least ${STALL}s (got ${RUN_SECONDS:-none})" \
    test "${RUN_SECONDS:-0}" -ge "$STALL"
LATE_LOGS="$(otlp_field RECORDS logs_after_stall)"
assert_ok "otlp: /v1/logs reached the collector after the stall (got ${LATE_LOGS:-none})" \
    test "${LATE_LOGS:-0}" -ge 1
assert_ok "otlp: the collector saw the completed response's model" \
    test "$(otlp_field RESPONSES models)" = e2e-mock-model
assert_ok "otlp: the collector saw the completed response's tokens" \
    test "$(otlp_field RESPONSES tokens)" -gt 0
COLLECTOR_PORT="$(otlp_field RUN collector_port)"
LOG_RC=0
SANDBOX_LOG="$(openshell logs "$SANDBOX" --source sandbox --since 30m -n 10000 2>&1)" || LOG_RC=$?
# A failed read would count 0 DNS denials below and pass.
assert_ok "otlp: read the sandbox log" test "$LOG_RC" -eq 0
assert_ok "otlp: the sandbox log shows Codex allowed to the collector" \
    grep -qE "ALLOWED /usr/local/bin/codex\([0-9]+\) -> host\.openshell\.internal:${COLLECTOR_PORT:-none}\b" \
    <<<"$SANDBOX_LOG"
DNS_DENIALS="$(grep -c "policy_dns_trusted_gateway_unavailable" <<<"$SANDBOX_LOG" || true)"
assert_ok "otlp: no policy_dns_trusted_gateway_unavailable in the sandbox log (got ${DNS_DENIALS:-0})" \
    test "${DNS_DENIALS:-0}" -eq 0

# Codex stored the provider placeholder in auth.json when it logged in. A
# phase switch detaches and attaches the provider again; the stored value
# must still be the placeholder a fresh exec gets.
# shellcheck disable=SC2016 # expanded inside the sandbox
AUTH_KEY_CMD=(python3 -c 'import json; print(json.load(open("/sandbox/.codex/auth.json")).get("OPENAI_API_KEY") or "")')
AUTH_KEY="$(sx "${AUTH_KEY_CMD[@]}" | tr -d '\r\n')"
assert_ok "otlp: Codex stored the provider placeholder in auth.json" \
    grep -q '^openshell:resolve:env:' <<<"$AUTH_KEY"
assert_ok "otlp: auth.json holds the placeholder a new exec gets" \
    test "$(sx printenv OPENAI_API_KEY | tr -d '\r\n')" = "$AUTH_KEY"
assert_ok "otlp: switch to the setup phase (provider detached)" \
    driver phase setup --profile-json "$PROFILE"
assert_ok "otlp: switch back to the agent phase (provider attached)" \
    driver phase agent --profile-json "$PROFILE"
assert_ok "otlp: after the re-attach a new exec still gets the placeholder in auth.json" \
    test "$(sx printenv OPENAI_API_KEY | tr -d '\r\n')" = "$AUTH_KEY"
assert_ok "otlp: auth.json is unchanged by the switch" \
    test "$(sx "${AUTH_KEY_CMD[@]}" | tr -d '\r\n')" = "$AUTH_KEY"

# ============================================================================
print_header "=== 11. The Vertex AI provider (fake token) is detached too ==="
# Vertex auth for the Claude Code harness (no ANTHROPIC_API_KEY or OAuth
# token). agentic-ci creates the provider from a service account key and has
# the gateway rotate its token right away, which needs real key material.
# The provider is created here the same way, from agentic-ci's own profile,
# with a fake access token and no rotation; setup then keeps it.
HARNESS=claude-code
HARNESS_IMAGE="$CLAUDE_SANDBOX"
unset ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN
openshell sandbox delete "$SANDBOX" >/dev/null 2>&1 || true
openshell provider delete ci-gcp >/dev/null 2>&1 || true
assert_ok "vertex: agentic-ci's Vertex profile is registered" \
    "$(agentic_python)" -c 'from agentic_ci.backends.openshell import provider as p
p.ensure_profile(p.VERTEX_PROFILE_ID)'
VERTEX_TOKEN_VAR=GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN
if env "$VERTEX_TOKEN_VAR=ya29.agentic-ci-e2e-fake-vertex-token" openshell provider create \
    --name ci-gcp --type agentic-ci-google-vertex-ai --credential "$VERTEX_TOKEN_VAR" \
    --config VERTEX_AI_PROJECT_ID=agentic-ci-e2e --config VERTEX_AI_REGION=global \
    >/dev/null 2>&1; then
    pass "vertex: provider created from agentic-ci-google-vertex-ai with a fake token"
else
    fail "vertex: provider created from agentic-ci-google-vertex-ai with a fake token"
fi
VERTEX_LOG="$TMPDIR_E2E/setup-vertex.log"
if driver setup --profile-json "$PROFILE" > "$VERTEX_LOG" 2>&1; then
    pass "vertex: sandbox created with Vertex auth and the profile"
    assert_ok "vertex: setup kept the provider" \
        grep -q "Provider 'ci-gcp' already exists" "$VERTEX_LOG"
    # The last line: provider.auth_mode() logs the openshell command first.
    assert_ok "vertex: setup reads the provider as Vertex auth" \
        test "$("$(agentic_python)" -c 'from agentic_ci.backends.openshell import provider
print(provider.auth_mode())' | tail -1)" = vertex
    # OpenShell's google-cloud provider pointed SDKs at a metadata emulator
    # that no longer exists; nothing in the sandbox may refer to it.
    assert_ok "vertex: a new exec gets no metadata emulator variables" \
        test -z "$(sx env | grep -E '^(GCE_METADATA_(HOST|IP)|METADATA_SERVER_DETECTION)=' || true)"
    AGENT=claude
    AGENT_EXEC=(bash "$UNDER_CLAUDE")
    KEY_VAR="$VERTEX_TOKEN_VAR"
    KEY_HOST=aiplatform.googleapis.com
    INJECTION_LOG_PATTERN=""
    # Google answers a bearer token it cannot validate with a 401 ("Request
    # had invalid authentication credentials"), and the fake token is one, so
    # the answer shows that the request went through the provider's rule to
    # Google with the placeholder resolved (a placeholder the proxy cannot
    # resolve gets its own 500 credential_unavailable instead). Whether Google
    # saw the fake token or the placeholder is not visible in it.
    # shellcheck disable=SC2016 # expanded inside the sandbox
    KEY_PROBE=(bash -c 'curl -sS --max-time 20 \
        https://aiplatform.googleapis.com/v1/projects/agentic-ci-e2e/locations/global/endpoints \
        -H "Authorization: Bearer ${1:-$GOOGLE_VERTEX_AI_SERVICE_ACCOUNT_TOKEN}" 2>&1 |
        head -c 400' key-probe)
    INJECTED="Request had invalid authentication credentials"
    key_provider_checks
else
    fail "vertex: sandbox created with Vertex auth and the profile"
    cat "$VERTEX_LOG"
fi

# ============================================================================
print_header "=== 12. Toolchains are provisioned in the sandbox, never downloaded by it ==="
# Back to Codex (openai auth) with a profile of toolchains only, which
# recreates the sandbox and provider. The host reads go from the fixture's
# go.mod and pnpm (with its sha512) from package.json, resolves node 22 on
# nodejs.org, downloads every archive from its official host, verifies it
# against the official checksum and caches it; the sandbox extracts it under
# /sandbox/.local/toolchains. The sandbox itself never reaches the download
# hosts. E2E_TOOLCHAIN_CACHE keeps the host cache across runs.
HARNESS=codex
HARNESS_IMAGE="$CODEX_SANDBOX"
unset ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN
export AGENTIC_CI_TOOLCHAIN_CACHE="${E2E_TOOLCHAIN_CACHE:-$TMPDIR_E2E/toolchain-cache}"
TC_GO=1.26.5
TC_PNPM=11.22.0
TC_PNPM_SHA512=1ff870c4c6133dfd88fb2afc46dd13d47f09c9794b438c6fdb47ca98caf3bc16381ee0be93a091b8e3824cf01f889f46d7d9e20910fb0be1ab0fb5baa80dd621
TC_SHFMT=3.12.0
TC_PROFILE="{\"toolchains\": {\"go\": \"auto\", \"node\": \"22\", \"pnpm\": \"auto\", \"shfmt\": \"$TC_SHFMT\"}}"
TC_SANDBOX_WORKDIR="/sandbox/$(basename "$WORKDIR")"
printf 'module example.com/agentic-ci-e2e\n\ngo 1.26\n\ntoolchain go%s\n' "$TC_GO" > "$WORKDIR/go.mod"
printf 'package main\n\nimport "fmt"\n\nfunc main() { fmt.Println("hello from the provisioned go") }\n' \
    > "$WORKDIR/main.go"
printf '{"name": "agentic-ci-e2e", "private": true, "packageManager": "pnpm@%s+sha512.%s"}\n' \
    "$TC_PNPM" "$TC_PNPM_SHA512" > "$WORKDIR/package.json"
TC_ENV="$TMPDIR_E2E/toolchain-env.sh"
TC_LOG="$TMPDIR_E2E/setup-toolchains.log"
tc_start=$(date +%s)
if driver setup --profile-json "$TC_PROFILE" --run-dir "$TMPDIR_E2E/tc-run-1" \
    --env-out "$TC_ENV" > "$TC_LOG" 2>&1; then
    pass "toolchains: sandbox created with the toolchain profile ($(($(date +%s) - tc_start))s)"
else
    fail "toolchains: sandbox created with the toolchain profile"
    cat "$TC_LOG"
fi
assert_ok "toolchains: go read from go.mod" grep -q "go: auto read $TC_GO from go.mod" "$TC_LOG"
assert_ok "toolchains: pnpm read from package.json" \
    grep -q "pnpm: auto read $TC_PNPM from package.json" "$TC_LOG"
# toolchains.json names every toolchain, installed, with its sha256.
TC_RESULTS_CHECK='
import json, re, sys
results = {r["name"]: r for r in json.load(open(sys.argv[1]))}
go, pnpm, shfmt = sys.argv[2:5]
assert set(results) == {"go", "node", "pnpm", "shfmt"}, results
for r in results.values():
    assert r["status"] == sys.argv[5], r
    assert re.fullmatch("[0-9a-f]{64}", r["sha256"]) and r["reason"] == "", r
assert results["go"]["requested"] == "auto" and results["go"]["resolved"] == go
assert results["pnpm"]["requested"] == "auto" and results["pnpm"]["resolved"] == pnpm
assert results["shfmt"]["resolved"] == shfmt
assert results["node"]["requested"] == "22" and results["node"]["resolved"].startswith("22.")
'
assert_ok "toolchains: toolchains.json records all four as installed" \
    python3 -c "$TC_RESULTS_CHECK" "$TMPDIR_E2E/tc-run-1/toolchains.json" \
    "$TC_GO" "$TC_PNPM" "$TC_SHFMT" installed
TC_NODE="$(python3 -c 'import json,sys; print({r["name"]: r for r in json.load(open(sys.argv[1]))}["node"]["resolved"])' \
    "$TMPDIR_E2E/tc-run-1/toolchains.json" 2>/dev/null || echo unknown)"
echo "  node 22 resolved to $TC_NODE; host cache: $AGENTIC_CI_TOOLCHAIN_CACHE"

# tc SCRIPT: run SCRIPT in a plain exec with the toolchain variables the env
# script exports (what the setup shim's steps get too).
tc() { sx bash -c "$(cat "$TC_ENV")"$'\n'"$1"; }
assert_ok "plain exec: go version is the go.mod toolchain" \
    grep -q "^go version go$TC_GO linux/" <<<"$(tc 'go version')"
assert_ok "plain exec: node is the provisioned 22.x, not the image's" \
    test "$(tc 'node --version' | tr -d '\r')" = "v$TC_NODE"
assert_ok "plain exec: pnpm is the packageManager version" \
    test "$(tc 'pnpm --version' | tail -1 | tr -d '\r')" = "$TC_PNPM"
assert_ok "plain exec: shfmt is the pinned version, not the image's" \
    test "$(tc 'shfmt --version' | tr -d '\r')" = "v$TC_SHFMT"
assert_ok "plain exec: go env GOTOOLCHAIN is local" \
    test "$(tc 'go env GOTOOLCHAIN' | tr -d '\r')" = local
TC_GOENV="$(tc 'go env GOROOT GOPATH GOMODCACHE GOCACHE; pnpm store path' | tr -d '\r')"
echo "  go env and pnpm store: $(tr '\n' ' ' <<<"$TC_GOENV")"
assert_ok "plain exec: GOROOT, caches and the pnpm store are outside the workdir" \
    python3 -c '
import sys
paths = sys.argv[1].split()
assert len(paths) == 5, paths
assert paths[0] == "/sandbox/.local/toolchains/go-" + sys.argv[2] + "/go", paths
for path in paths:
    assert path.startswith(("/sandbox/.local/", "/sandbox/.cache/")), path
    assert not path.startswith(sys.argv[3] + "/"), path
' "$TC_GOENV" "$TC_GO" "$TC_SANDBOX_WORKDIR"

# A go.mod that needs a newer Go fails instead of fetching that toolchain.
NEWER_MARK="$(denial_mark '[^ ]+' proxy.golang.org)"
NEWER_OUT="$(tc 'mkdir -p /tmp/tc-newer && cd /tmp/tc-newer &&
    printf "module example.com/newer\n\ngo 1.99.0\n" > go.mod && go list; echo "rc=$?"')"
if grep -q "GOTOOLCHAIN=local" <<<"$NEWER_OUT" && grep -q "^rc=1" <<<"$NEWER_OUT"; then
    pass "go.mod needing go 1.99.0 fails under GOTOOLCHAIN=local"
else
    fail "go.mod needing go 1.99.0 fails under GOTOOLCHAIN=local"
    echo "  Got: $(tr '\n' ' ' <<<"$NEWER_OUT" | cut -c1-240)"
fi
sleep 5
if read_log | python3 "$DENIALS" "$NEWER_MARK" '[^ ]+' proxy.golang.org >/dev/null ||
    read_log | python3 "$DENIALS" "$NEWER_MARK" '[^ ]+' dl.google.com >/dev/null; then
    fail "the newer go.mod made no toolchain download attempt"
else
    pass "the newer go.mod made no toolchain download attempt (no DENIED line)"
fi

# The download hosts stay closed to the sandbox, for the agent too.
expect DENIED "toolchains: dl.google.com from bare exec" -- \
    "${PY_PROBE[@]}" https://dl.google.com/go/
expect DENIED "toolchains: nodejs.org from bare exec" -- "${PY_PROBE[@]}" https://nodejs.org/dist/
expect DENIED "toolchains: dl.google.com from codex" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" https://dl.google.com/go/
expect DENIED "toolchains: nodejs.org from codex" -- \
    "${CODEX_EXEC[@]}" "${PY_PROBE[@]}" https://nodejs.org/dist/

# From a codex descendant through the env script, on the reused sandbox:
# setup finds every toolchain already provisioned (the host's record of the
# sandbox and the marker agree) and installs nothing. The script runs as
# `bash -lc` under codex, like codex's own shell tool, so /etc/profile and the
# login files are sourced after the env script.
# shellcheck disable=SC2016 # expanded inside the sandbox
TC_AGENT_SCRIPT='
python3 -c "
import os
pid = os.getppid()
while pid > 1:
    if os.readlink(f\"/proc/{pid}/exe\") == \"/usr/local/bin/codex\":
        print(\"UNDER_CODEX\")
        break
    with open(f\"/proc/{pid}/stat\") as fh:
        pid = int(fh.read().rpartition(\")\")[2].split()[1])
"
echo "GO=$(go version)"
echo "NODE=$(node --version)"
echo "PNPM=$(pnpm --version | tail -1)"
echo "SHFMT=$(shfmt --version)"
echo "GOTOOLCHAIN=$(go env GOTOOLCHAIN)"
echo "PWD=$PWD"
echo "LOGIN=$(shopt -q login_shell && echo on || echo off)"
go build -o hello . && echo "BUILD=$(./hello)"
'
TC_AGENT_LOG="$TMPDIR_E2E/agent-exec-toolchains.log"
driver agent-exec --profile-json "$TC_PROFILE" --run-dir "$TMPDIR_E2E/tc-run-2" \
    --agent-script "$TC_AGENT_SCRIPT" > "$TC_AGENT_LOG" 2>&1 || true
TC_AGENT_OUT="$(tr -d '\r' < "$TC_AGENT_LOG")"
assert_ok "reuse: the existing sandbox is kept" grep -q "Sandbox already exists" <<<"$TC_AGENT_OUT"
assert_ok "reuse: every toolchain is already present" \
    python3 -c "$TC_RESULTS_CHECK" "$TMPDIR_E2E/tc-run-2/toolchains.json" \
    "$TC_GO" "$TC_PNPM" "$TC_SHFMT" present
assert_ok "reuse: nothing is uploaded or extracted again" \
    test "$(grep -c 'toolchain install' <<<"$TC_AGENT_OUT")" -eq 0
# go, node and shfmt are checked against the host record and the marker before
# any fetch; only pnpm (an npm sha512) needs its archive, from the host cache.
assert_ok "reuse: nothing is downloaded, and only pnpm's archive is read from the cache" \
    test "$(grep -c 'host cache hit' <<<"$TC_AGENT_OUT")" -eq 1 -a \
        "$(grep -c 'downloaded and verified' <<<"$TC_AGENT_OUT")" -eq 0
assert_ok "codex: the script runs under the codex binary" grep -q "^UNDER_CODEX" <<<"$TC_AGENT_OUT"
assert_ok "codex: the script runs in a login shell" grep -qx "LOGIN=on" <<<"$TC_AGENT_OUT"
assert_ok "codex: go version through the env script" \
    grep -q "^GO=go version go$TC_GO linux/" <<<"$TC_AGENT_OUT"
assert_ok "codex: node --version through the env script" grep -qx "NODE=v$TC_NODE" <<<"$TC_AGENT_OUT"
assert_ok "codex: pnpm --version through the env script" grep -qx "PNPM=$TC_PNPM" <<<"$TC_AGENT_OUT"
assert_ok "codex: shfmt --version through the env script" grep -qx "SHFMT=v$TC_SHFMT" <<<"$TC_AGENT_OUT"
assert_ok "codex: GOTOOLCHAIN is local" grep -qx "GOTOOLCHAIN=local" <<<"$TC_AGENT_OUT"
assert_ok "codex: go build in the workdir works" \
    grep -qx "BUILD=hello from the provisioned go" <<<"$TC_AGENT_OUT"
assert_ok "codex: the agent-exec driver succeeded" grep -q "DRIVER_OK agent-exec" <<<"$TC_AGENT_OUT"

# The build filled GOCACHE, and pnpm has a store dir; none of it, and no
# toolchain, is in the workdir that is downloaded back.
assert_ok "the Go build cache is filled, outside the workdir" \
    test -n "$(sx find /sandbox/.cache/go-build -type f -name '*-d' -print -quit)"
TC_DL="$TMPDIR_E2E/tc-download"
mkdir -p "$TC_DL"
openshell sandbox download "$SANDBOX" "$TC_SANDBOX_WORKDIR" "$TC_DL" >/dev/null 2>&1 || true
assert_ok "download: the workdir comes back with the build output" \
    test -n "$(find "$TC_DL" -name hello -type f -print -quit)"
assert_ok "download: no toolchain, Go cache, GOPATH or pnpm store in it" \
    test -z "$(find "$TC_DL" \( -name toolchains -o -name go-build -o -name go-mod -o \
        -name gopath -o -name pnpm-store -o -name .agentic-ci-toolchain.json -o \
        -name .agentic-ci-bin \) -print -quit)"

# A profile that differs only in its toolchains (shfmt dropped) recreates the
# sandbox: the profile hash covers them, and nothing else changed (same
# harness, auth mode and image as the setup above). The new sandbox trusts
# none of the old one's toolchains and installs the rest again, from the host
# cache, with no download.
TC_PROFILE_2='{"toolchains": {"go": "auto", "node": "22", "pnpm": "auto"}}'
TC_LOG_2="$TMPDIR_E2E/setup-toolchains-2.log"
driver setup --profile-json "$TC_PROFILE_2" --run-dir "$TMPDIR_E2E/tc-run-3" \
    > "$TC_LOG_2" 2>&1 || true
assert_ok "toolchains: a toolchain-only profile change recreated the sandbox" \
    grep -q "Sandbox identity changed; recreating OpenShell sandbox" "$TC_LOG_2"
assert_ok "toolchains: that was not an auth mode or provider change" \
    test "$(grep -cE 'Auth mode changed|Provider profile updated' "$TC_LOG_2")" -eq 0
assert_ok "toolchains: the new sandbox installed go, node and pnpm again" \
    python3 -c '
import json, sys
results = {r["name"]: r for r in json.load(open(sys.argv[1]))}
assert set(results) == {"go", "node", "pnpm"}, results
assert all(r["status"] == "installed" for r in results.values()), results
' "$TMPDIR_E2E/tc-run-3/toolchains.json"
assert_ok "toolchains: from the host cache, with no download" \
    test "$(grep -c 'host cache hit' "$TC_LOG_2")" -eq 3 -a \
        "$(grep -c 'downloaded and verified' "$TC_LOG_2")" -eq 0

# ============================================================================
print_header "=== 13. Setup steps, validate commands, ENVIRONMENT.md and discard ==="
# A profile with node 22 and pnpm (from the section 12 host cache), the npm
# preset, setup steps (pnpm install through the shim, one that fails, one that
# must still run after it, one that times out, one that prints its env, one
# that passes but leaves processes running and one that checks that neither
# those nor the timed-out step's survived) and
# validate commands (the fixture's test, an environment check, one that
# fails). The "agent" is a script under codex (driver steps-run): it logs
# codex in, so $CODEX_HOME/auth.json exists, reads ENVIRONMENT.md, forges the
# run records in the workdir, plants a symlink for a discard path and leaves a
# process that keeps writing auth.json. After it the backend wipes the
# credential files, validates, discards and downloads.
S13_W="$TC_SANDBOX_WORKDIR"
# assert_py DESC SCRIPT ARGS...: like assert_ok with python3 -c SCRIPT, but
# shows the end of the assertion message when the check fails.
assert_py() {
    local desc="$1" script="$2" out; shift 2
    if out="$(python3 -c "$script" "$@" 2>&1)"; then
        pass "$desc"
    else
        fail "$desc"
        echo "  Got: $(tail -3 <<<"$out" | tr '\n' ' ' | cut -c1-600)"
    fi
}
printf '{"name": "agentic-ci-e2e", "private": true, "packageManager": "pnpm@%s+sha512.%s", "dependencies": {"is-number": "7.0.0"}}\n' \
    "$TC_PNPM" "$TC_PNPM_SHA512" > "$WORKDIR/package.json"
cat > "$WORKDIR/test.js" <<'TESTJS'
const isNumber = require("is-number");
if (!isNumber(5) || isNumber("x")) {
    console.log("unit FAILED");
    process.exit(1);
}
console.log("unit ok with is-number");
TESTJS
# shellcheck disable=SC2016 # expanded inside the sandbox
S13_PROFILE="$(python3 - "$S13_W" <<'PROFILE_PY'
import json, sys
w = sys.argv[1]
env_report = (
    'echo "KEYVARS=$(env | grep -c -E \'^(OPENAI_API_KEY|ANTHROPIC_API_KEY|BOT_PAT|JIRA_API_TOKEN)=\')";'
    ' echo "HUSKY=$HUSKY"; echo "PATH0=${PATH%%:*}"; echo "PWD=$PWD";'
    ' echo "STORE=$pnpm_config_store_dir"'
)
# Counts what the earlier steps left running: the timed-out sleep 120 and the
# daemon step's sleep 300 and 301.
reaped = (
    "n=0; for p in /proc/[0-9]*; do"
    ' case "$(tr "\\0" " " < "$p/cmdline" 2>/dev/null)" in'
    ' "sleep 120 "|"sleep 300 "|"sleep 301 ") n=$((n + 1));; esac; done; echo "LEFT=$n"'
)
profile = {
    "toolchains": {"node": "22", "pnpm": "auto"},
    "egress": ["npm"],
    "setup": [
        {"name": "deps", "run": "pnpm install --reporter=append-only", "timeout": 300},
        {"name": "env-report", "run": env_report + "; echo leaked ghp_" + "a" * 36, "timeout": 60},
        {"name": "broken", "run": "echo about to fail; exit 7", "timeout": 60},
        {"name": "after-broken", "run": "echo later > setup-after.txt", "timeout": 60},
        {"name": "slow", "run": "sleep 120", "timeout": 2},
        # A background job holding the step's output and a double-forked
        # daemon: the step must still end at once, and neither outlive it.
        {
            "name": "daemon",
            "run": "sleep 300 & (setsid sleep 301 </dev/null >/dev/null 2>&1 &); echo started",
            "timeout": 60,
        },
        {"name": "reaped", "run": reaped, "timeout": 60},
    ],
    "validate": [
        {"name": "unit", "kind": "test", "run": "node test.js", "timeout": 120},
        {
            "name": "env-check",
            "kind": "lint",
            "run": env_report
            + "; test -e /sandbox/.codex/auth.json && echo AUTH_PRESENT || echo AUTH_GONE"
            + "; test -e /tmp/.agentic-ci-env.sh && echo ENV_SCRIPT_PRESENT || echo ENV_SCRIPT_GONE"
            + f"; python3 {w}/probe.py https://registry.npmjs.org/is-number"
            + f"; python3 {w}/probe.py https://api.openai.com/v1/models",
            "timeout": 120,
        },
        {
            "name": "failing",
            "kind": "build",
            "run": "echo validate fails here; echo 'Authorization: Bearer abcdefghijklmnop'; exit 5",
            "timeout": 60,
        },
    ],
    "skips": [{"match": "podman run", "reason": "no nested containers in the sandbox"}],
    "env": {"HUSKY": "0"},
    "discard_before_download": ["node_modules", "linkdir/ENVIRONMENT.md"],
}
print(json.dumps(profile))
PROFILE_PY
)"
# shellcheck disable=SC2016 # expanded inside the sandbox
S13_AGENT_SCRIPT='
python3 -c "
import os
pid = os.getppid()
while pid > 1:
    if os.readlink(f\"/proc/{pid}/exe\") == \"/usr/local/bin/codex\":
        print(\"UNDER_CODEX\")
        break
    with open(f\"/proc/{pid}/stat\") as fh:
        pid = int(fh.read().rpartition(\")\")[2].split()[1])
"
E=/sandbox/.agentic-ci
test -s $E/ENVIRONMENT.md && echo ENV_MD_PRESENT
grep -q "^- \`broken\`: failed, exit 7" $E/ENVIRONMENT.md && echo ENV_MD_BROKEN_RECORDED
grep -q "^- \`slow\`: timed out" $E/ENVIRONMENT.md && echo ENV_MD_TIMEOUT_RECORDED
grep -q "^### \`unit\` (test, timeout 120s)" $E/ENVIRONMENT.md && echo ENV_MD_VALIDATE_LISTED
grep -q "^## Declared skips" $E/ENVIRONMENT.md && echo ENV_MD_SKIPS_LISTED
grep -q "| pnpm | auto | " $E/ENVIRONMENT.md && echo ENV_MD_TOOLCHAINS_LISTED
grep -q "^Egress presets open to you.*\`npm\`" $E/ENVIRONMENT.md && echo ENV_MD_PRESETS_LISTED
python3 -c "
import json
data = json.load(open(\"/sandbox/.agentic-ci/environment.json\"))
print(\"ENV_JSON_SETUP \" + \",\".join(r[\"name\"] + \":\" + r[\"status\"] for r in data[\"setup\"]))
"
test -d node_modules/is-number && echo AGENT_SEES_NODE_MODULES
echo "SETUP_AFTER=$(cat setup-after.txt)"
test -s /sandbox/.codex/auth.json && echo AUTH_JSON_PRESENT
echo "AGENT_HUSKY=$HUSKY"
mkdir -p _run
for f in sandbox-setup.json sandbox-validation.json sandbox-discard.json; do
    echo "[{\"name\": \"forged\", \"status\": \"passed\"}]" > _run/$f
done
ln -s /sandbox/.agentic-ci linkdir
cp /sandbox/.codex/auth.json /tmp/auth-copy.json
nohup bash -c "while :; do cp /tmp/auth-copy.json /sandbox/.codex/auth.json 2>/dev/null; sleep 0.1; done" \
    >/dev/null 2>&1 &
echo AGENT_DONE
'
export BOT_PAT=glpat-e2e-fake-bot-pat-0000000000
export JIRA_API_TOKEN=e2e-fake-jira-token-0000000000
S13_RUN_DIR="$WORKDIR/_run"
S13_LOG="$TMPDIR_E2E/steps-run.log"
S13_ALLOW_MARK="$(date +%s)"
s13_start=$(date +%s)
driver steps-run --profile-json "$S13_PROFILE" --run-dir "$S13_RUN_DIR" \
    --agent-script "$S13_AGENT_SCRIPT" > "$S13_LOG" 2>&1 || true
unset BOT_PAT JIRA_API_TOKEN
S13_OUT="$(tr -d '\r' < "$S13_LOG")"
echo "  steps-run took $(($(date +%s) - s13_start))s"
if grep -q "DRIVER_OK steps-run rc=0" <<<"$S13_OUT"; then
    pass "steps: setup, the agent script, validation and download ran"
else
    fail "steps: setup, the agent script, validation and download ran"
    tail -60 "$S13_LOG"
fi

# Setup: in order, under the setup phase, recorded by the host.
assert_ok "setup: the setup phase opened before the steps" \
    python3 -c '
import sys
out = sys.argv[1]
setup = out.index("Switching sandbox egress to the setup phase")
first = out.index("Setup step deps:")
agent = out.index("Switching sandbox egress to the agent phase", first)
env_md = out.index("Wrote /sandbox/.agentic-ci/ENVIRONMENT.md")
assert setup < first < agent < env_md
' "$S13_OUT"
S13_SETUP_CHECK='
import json, re, sys
records = json.load(open(sys.argv[1]))
status = {r["name"]: (r["status"], r["rc"]) for r in records}
assert [r["name"] for r in records] == [
    "deps", "env-report", "broken", "after-broken", "slow", "daemon", "reaped"
], records
assert status["deps"] == ("passed", 0), status
assert status["env-report"] == ("passed", 0), status
assert status["broken"] == ("failed", 7), status
assert status["after-broken"] == ("passed", 0), status
assert status["slow"] == ("timeout", 124), status
assert status["daemon"] == ("passed", 0), status
assert status["reaped"] == ("passed", 0), status
tail = {r["name"]: r["tail"] for r in records}
assert "about to fail" in tail["broken"], tail
assert "timed out after 2s" in tail["slow"], tail
# The daemon step ended with its shim, not at the host backstop.
assert [r["seconds"] for r in records if r["name"] == "daemon"][0] < 30, records
# Nothing the timed-out step or the daemon step started was left running.
assert tail["reaped"] == "LEFT=0", tail
if sys.argv[3] == "order":
    sys.exit(0)
report = tail["env-report"]
assert "KEYVARS=0" in report and "HUSKY=0" in report, report
assert re.search(r"PATH0=/sandbox/\.local/toolchains/node-22\.[0-9.]+/\S*bin\n", report), report
assert "PWD=" + sys.argv[2] in report and "STORE=/sandbox/.cache/pnpm-store" in report, report
assert "ghp_" not in report and "leaked [REDACTED]" in report, report
'
assert_py "setup: every step recorded in order; the failure and the timeout did not stop the rest" \
    "$S13_SETUP_CHECK" "$S13_RUN_DIR/sandbox-setup.json" "$S13_W" order
assert_py "setup: no credential in the steps' env, the toolchain and profile env are, tails redacted" \
    "$S13_SETUP_CHECK" "$S13_RUN_DIR/sandbox-setup.json" "$S13_W" env
S13_ALLOWS='
import re, sys
after = float(sys.argv[1])
# Only the provisioned node (pnpm) counts: the validate env-check probe
# (python3) reaches the registry through a shim rule too.
pattern = re.compile(
    r"NET:OPEN \[INFO\] ALLOWED (/sandbox/\.local/toolchains/node-[0-9.]+/\S*bin/node)\([0-9]+\)"
    r" -> registry\.npmjs\.org:443 \[policy:agentic_ci_phase_[0-9]+"
)
for line in sys.stdin:
    stamp = re.match(r"^\[([0-9.]+)\]", line)
    match = pattern.search(line)
    if stamp and match and float(stamp.group(1)) > after:
        print(match.group(1))
        sys.exit(0)
sys.exit(1)
'
S13_ALLOWED_BY=""
for _ in $(seq 20); do
    S13_ALLOWED_BY="$(read_log | python3 -c "$S13_ALLOWS" "$S13_ALLOW_MARK" || true)"
    [[ -n "$S13_ALLOWED_BY" ]] && break
    sleep 1
done
if [[ -n "$S13_ALLOWED_BY" ]]; then
    pass "setup: pnpm reached registry.npmjs.org through a setup-shim rule ($S13_ALLOWED_BY)"
else
    fail "setup: pnpm reached registry.npmjs.org through a setup-shim rule"
fi
expect DENIED "agent phase after the run: npm from a bare exec" -- "${PY_PROBE[@]}" "$NPM_URL"

# The agent (a codex descendant) saw ENVIRONMENT.md and the setup results.
for marker in UNDER_CODEX ENV_MD_PRESENT ENV_MD_BROKEN_RECORDED ENV_MD_TIMEOUT_RECORDED \
    ENV_MD_VALIDATE_LISTED ENV_MD_SKIPS_LISTED ENV_MD_TOOLCHAINS_LISTED ENV_MD_PRESETS_LISTED \
    AGENT_SEES_NODE_MODULES AUTH_JSON_PRESENT AGENT_DONE; do
    assert_ok "agent: $marker" grep -qx "$marker" <<<"$S13_OUT"
done
assert_ok "agent: environment.json has the setup results" grep -qx \
    "ENV_JSON_SETUP deps:passed,env-report:passed,broken:failed,after-broken:passed,slow:timeout,daemon:passed,reaped:passed" \
    <<<"$S13_OUT"
assert_ok "agent: the step after the failed one ran" grep -qx "SETUP_AFTER=later" <<<"$S13_OUT"
assert_ok "agent: the profile env reaches the agent" grep -qx "AGENT_HUSKY=0" <<<"$S13_OUT"

# Validate: after the wipe, under the validate phase, then back to agent.
assert_ok "validate: kill, wipe, validate phase, commands, agent phase, discard, download" \
    python3 -c '
import sys
out = sys.argv[1]
done = out.index("AGENT_DONE")
switch = out.index("Switching sandbox egress to the validate phase", done)
stopped = out.index("before the validate phase", switch)
wiped = out.index("Deleted 2 harness credential file path(s) before validation", stopped)
first = out.index("Validate command unit:", wiped)
agent = out.index("Switching sandbox egress to the agent phase", first)
discard = out.index("Discarded before download:", agent)
download = out.index("Downloading workdir", discard)
' "$S13_OUT"
S13_VALIDATION_CHECK='
import json, sys
records = json.load(open(sys.argv[1]))
by_name = {r["name"]: r for r in records}
assert [r["name"] for r in records] == ["unit", "env-check", "failing", "podman run"], records
assert by_name["unit"]["kind"] == "test" and by_name["unit"]["status"] == "passed", by_name
assert "unit ok with is-number" in by_name["unit"]["tail"], by_name
check = by_name["env-check"]
assert check["status"] == "passed", check
lines = check["tail"].split("\n")
if sys.argv[2] == "wipe":
    for needle in ("AUTH_GONE", "ENV_SCRIPT_GONE", "KEYVARS=0", "HUSKY=0"):
        assert needle in lines, (needle, lines)
    # The validate phase opens npm to the shim, never the LLM host.
    assert any(l.startswith("PROBE ALLOWED") and "host=registry.npmjs.org" in l for l in lines), lines
    assert any(l.startswith("PROBE BLOCKED") for l in lines), lines
    sys.exit(0)
failing = by_name["failing"]
assert (failing["kind"], failing["status"], failing["rc"]) == ("build", "failed", 5), failing
assert "validate fails here" in failing["tail"], failing
assert "abcdefghijklmnop" not in failing["tail"] and "Authorization: [REDACTED]" in failing["tail"]
skip = by_name["podman run"]
assert (skip["kind"], skip["status"], skip["rc"]) == ("skip", "skipped", None), skip
assert skip["reason"] == "no nested containers in the sandbox", skip
'
assert_py "validate: records with kinds, results, redacted tails and the declared skip" \
    "$S13_VALIDATION_CHECK" "$S13_RUN_DIR/sandbox-validation.json" records
assert_py "validate: auth.json gone, no key in the env, npm open and the LLM host closed to it" \
    "$S13_VALIDATION_CHECK" "$S13_RUN_DIR/sandbox-validation.json" wipe
assert_ok "validate: the leftover that rewrote auth.json was killed" \
    test "$(procs "auth-copy.json" | cut -d' ' -f1)" = 0
assert_ok "validate: auth.json stays deleted after the run" \
    test "$(sx bash -c 'test -e /sandbox/.codex/auth.json && echo present || echo gone')" = gone
S13_POLICY="$TMPDIR_E2E/policy-after-validate.json"
openshell policy get --base -o json "$SANDBOX" > "$S13_POLICY" 2>/dev/null || true
assert_ok "validate: the agent phase is restored (no shim rule, no parked agent binary)" \
    python3 -c '
import json, sys
policy = json.load(open(sys.argv[1]))["policy"]
rules = policy["network_policies"]
assert rules, "no rules"
assert not [n for n in rules if n.startswith("agentic_ci_phase_")], list(rules)
paths = [b["path"] for r in rules.values() for b in r.get("binaries", [])]
assert "/usr/local/bin/codex" in paths, paths
assert not [p for p in paths if p.startswith("/proc/agentic-ci-parked") or p.endswith("agentic-ci-sandbox-setup")], paths
' "$S13_POLICY"

# The host's records replace the ones the agent forged in the workdir.
assert_ok "records: the forged records in the workdir were replaced by the host's" \
    test "$(grep -l forged "$S13_RUN_DIR"/sandbox-*.json 2>/dev/null | wc -l)" -eq 0

# Discard: node_modules is not downloaded; the symlinked path is refused.
assert_ok "discard: node_modules removed, the symlinked path refused" \
    python3 -c '
import json, sys
records = json.load(open(sys.argv[1]))
assert records == [
    {"path": "node_modules", "status": "removed"},
    {"path": "linkdir/ENVIRONMENT.md", "status": "refused"},
], records
' "$S13_RUN_DIR/sandbox-discard.json"
assert_ok "discard: node_modules is absent from the downloaded workdir" \
    test ! -e "$WORKDIR/node_modules"
assert_ok "discard: the pnpm lockfile setup wrote was downloaded" test -s "$WORKDIR/pnpm-lock.yaml"
assert_ok "discard: nothing was removed through the symlink" \
    test "$(sx bash -c 'test -s /sandbox/.agentic-ci/ENVIRONMENT.md && echo kept')" = kept
assert_ok "ENVIRONMENT.md is not in the downloaded workdir" \
    test -z "$(find "$WORKDIR" -name ENVIRONMENT.md -not -path '*/linkdir/*' -print -quit)"

# A second run on the reused sandbox, as the skill run after a classifier run
# or a retry would be: no setup step runs again, the saved setup results are
# reported, and what the first run discarded is back before the agent starts.
# shellcheck disable=SC2016 # expanded inside the sandbox
S13_AGENT2_SCRIPT='
test -d node_modules/is-number && echo AGENT2_SEES_RESTORED_NODE_MODULES
grep -q "^- \`broken\`: failed, exit 7" /sandbox/.agentic-ci/ENVIRONMENT.md && echo AGENT2_ENV_MD
echo AGENT2_DONE
'
S13_RUN2_DIR="$TMPDIR_E2E/s13-run2"
S13_RUN2_LOG="$TMPDIR_E2E/steps-run-2.log"
driver steps-run --profile-json "$S13_PROFILE" --run-dir "$S13_RUN2_DIR" \
    --agent-script "$S13_AGENT2_SCRIPT" > "$S13_RUN2_LOG" 2>&1 || true
S13_OUT2="$(tr -d '\r' < "$S13_RUN2_LOG")"
assert_ok "second run: the sandbox is reused and no setup step runs again" \
    python3 -c '
import sys
out = sys.argv[1]
assert "Sandbox already exists" in out
assert "setup step(s) in the sandbox" not in out and "Setup step " not in out
assert "Wrote /sandbox/.agentic-ci/ENVIRONMENT.md" in out
assert "DRIVER_OK steps-run rc=0" in out
' "$S13_OUT2"
assert_py "second run: sandbox-setup.json repeats the results of the creating run" \
    "$S13_SETUP_CHECK" "$S13_RUN2_DIR/sandbox-setup.json" "$S13_W" env
assert_ok "second run: the discarded node_modules is restored before the agent" \
    grep -q "Restored 1 path(s) discarded by the previous run" <<<"$S13_OUT2"
for marker in AGENT2_SEES_RESTORED_NODE_MODULES AGENT2_ENV_MD AGENT2_DONE; do
    assert_ok "second run: $marker" grep -qx "$marker" <<<"$S13_OUT2"
done
assert_py "second run: validated again, with node_modules back" \
    "$S13_VALIDATION_CHECK" "$S13_RUN2_DIR/sandbox-validation.json" records
assert_ok "second run: node_modules is again absent from the downloaded workdir" \
    test ! -e "$WORKDIR/node_modules"

# ============================================================================
print_header "=== 14. Rust: toolchain, crates preset, setup and validate ==="
# A fresh profile recreates the sandbox. rust: auto reads the fixture's
# rust-toolchain.toml; the host downloads and verifies the standalone
# installer and the sandbox merges its rustc, rust-std, cargo, clippy and
# rustfmt components. The crate is fetched in setup through the crates preset,
# and the validate commands build offline with gcc as the linker.
RUST_CHANNEL="${E2E_RUST_CHANNEL:-1.86}"
RUST_W="$TMPDIR_E2E/rust-e2e"
mkdir -p "$RUST_W/src"
printf '[toolchain]\nchannel = "%s"\ncomponents = ["clippy", "rustfmt"]\n' "$RUST_CHANNEL" \
    > "$RUST_W/rust-toolchain.toml"
cat > "$RUST_W/Cargo.toml" <<'CARGO'
[package]
name = "agentic-ci-e2e"
version = "0.1.0"
edition = "2021"

[dependencies]
cfg-if = "=1.0.0"
CARGO
cat > "$RUST_W/src/main.rs" <<'RUST'
cfg_if::cfg_if! {
    if #[cfg(unix)] {
        fn platform() -> &'static str {
            "unix"
        }
    } else {
        fn platform() -> &'static str {
            "other"
        }
    }
}

fn main() {
    println!("hello from {}", platform());
}

#[cfg(test)]
mod tests {
    #[test]
    fn platform_is_unix() {
        assert_eq!(super::platform(), "unix");
    }
}
RUST
RUST_PROFILE='{
  "toolchains": {"rust": "auto"},
  "egress": ["crates"],
  "setup": [{"name": "fetch", "run": "cargo fetch", "timeout": 600}],
  "validate": [
    {"name": "build", "kind": "build", "run": "cargo build --offline", "timeout": 900},
    {"name": "test", "kind": "test", "run": "cargo test --offline", "timeout": 900},
    {"name": "clippy", "kind": "lint", "run": "cargo clippy --offline -- -D warnings", "timeout": 900},
    {"name": "fmt", "kind": "lint", "run": "cargo fmt --check", "timeout": 300}
  ],
  "discard_before_download": ["target"]
}'
# shellcheck disable=SC2016 # expanded inside the sandbox
RUST_AGENT_SCRIPT='
echo "CARGO=$(command -v cargo)"
echo "CARGO_HOME=$CARGO_HOME"
echo "RUSTC=$(rustc --version)"
cc --version >/dev/null 2>&1 && echo CC_PRESENT
grep -q "| rust | auto | " /sandbox/.agentic-ci/ENVIRONMENT.md && echo ENV_MD_RUST_LISTED
test -d "$CARGO_HOME/registry" && echo REGISTRY_CACHE_PRESENT
echo RUST_AGENT_DONE
'
RUST_RUN_DIR="$TMPDIR_E2E/rust-run"
RUST_LOG="$TMPDIR_E2E/steps-run-rust.log"
rust_start=$(date +%s)
WORKDIR="$RUST_W" driver steps-run --profile-json "$RUST_PROFILE" --run-dir "$RUST_RUN_DIR" \
    --agent-script "$RUST_AGENT_SCRIPT" > "$RUST_LOG" 2>&1 || true
RUST_OUT="$(tr -d '\r' < "$RUST_LOG")"
echo "  steps-run took $(($(date +%s) - rust_start))s"
if grep -q "DRIVER_OK steps-run rc=0" <<<"$RUST_OUT"; then
    pass "rust: setup, the agent script, validation and download ran"
else
    fail "rust: setup, the agent script, validation and download ran"
    tail -60 "$RUST_LOG"
fi
assert_ok "rust: auto read the channel from rust-toolchain.toml" \
    grep -q "rust: auto read $RUST_CHANNEL from rust-toolchain.toml" <<<"$RUST_OUT"
assert_py "rust: toolchains.json records rust as installed" '
import json, sys
(record,) = json.load(open(sys.argv[1]))
assert record["name"] == "rust" and record["status"] == "installed", record
assert record["resolved"].startswith(sys.argv[2] + "."), record
' "$RUST_RUN_DIR/toolchains.json" "$RUST_CHANNEL"
assert_py "rust: cargo fetch passed in setup through the crates preset" '
import json, sys
records = json.load(open(sys.argv[1]))
assert [(r["name"], r["status"], r["rc"]) for r in records] == [("fetch", "passed", 0)], records
' "$RUST_RUN_DIR/sandbox-setup.json"
assert_py "rust: build, test, clippy and fmt passed as validate commands" '
import json, sys
records = json.load(open(sys.argv[1]))
got = [(r["name"], r["status"], r["rc"]) for r in records]
assert got == [(n, "passed", 0) for n in ("build", "test", "clippy", "fmt")], records
' "$RUST_RUN_DIR/sandbox-validation.json"
for marker in CC_PRESENT ENV_MD_RUST_LISTED REGISTRY_CACHE_PRESENT RUST_AGENT_DONE; do
    assert_ok "rust agent: $marker" grep -qx "$marker" <<<"$RUST_OUT"
done
assert_ok "rust agent: cargo comes from the provisioned toolchain" \
    grep -qE "^CARGO=/sandbox/\.local/toolchains/rust-$RUST_CHANNEL\.[0-9]+/bin/cargo$" <<<"$RUST_OUT"
assert_ok "rust agent: CARGO_HOME is outside the workdir" \
    grep -qx "CARGO_HOME=/sandbox/.local/cargo" <<<"$RUST_OUT"
assert_ok "rust: target/ is absent from the downloaded workdir" test ! -e "$RUST_W/target"
assert_ok "rust: the Cargo.lock cargo fetch wrote was downloaded" test -s "$RUST_W/Cargo.lock"

# ============================================================================
print_header "=== 15. Stalled-deletion recovery end to end ==="
# The stalled-deletion recovery in setup() reclaims the stalled sandbox's
# containers by the openshell.ai/sandbox-id podman label, restarts the
# gateway, reconfigures the provider and creates a replacement sandbox. The
# driver plants a live decoy container carrying the label, then re-runs
# setup with the deletion mocked to stall, so the recreation branch drives
# the whole recovery for real. Afterwards no container may carry the old
# sandbox's label, and the replacement sandbox must be a different record.
# This leaves a replacement sandbox behind; the reclaim-check section runs
# after it.
RECOVERY_LOG="$TMPDIR_E2E/recovery-check.log"
driver recovery-check --image "$CODEX_SANDBOX" --workdir "$WORKDIR" > "$RECOVERY_LOG" 2>&1 || true
RECOVERY_OUT="$(tr -d '\r' < "$RECOVERY_LOG")"
if grep -q "DRIVER_OK recovery-check" <<<"$RECOVERY_OUT"; then
    pass "recovery: the driver completed"
else
    fail "recovery: the driver completed"
    tail -60 "$RECOVERY_LOG"
fi
assert_py "recovery: the decoy was live in the before-list" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECOVERY_BEFORE ")).split(" ", 1)[1]
names = [n for n in before.split(",") if n]
assert "ci-recovery-decoy" in names, before
others = [n for n in names if n != "ci-recovery-decoy"]
assert others, f"only the decoy carried the label: {names}"
' "$RECOVERY_LOG"
assert_py "recovery: the replacement sandbox id differs from the stalled one" '
import sys
log = open(sys.argv[1]).read()
old = next(l for l in log.splitlines() if l.startswith("RECOVERY_OLD_ID ")).split(" ", 1)[1].strip()
new = next(l for l in log.splitlines() if l.startswith("RECOVERY_NEW_ID ")).split(" ", 1)[1].strip()
assert old, "no RECOVERY_OLD_ID line in the log"
assert new, "no RECOVERY_NEW_ID line in the log"
assert new != old, f"the replacement sandbox kept the stalled id: {old}"
' "$RECOVERY_LOG"
assert_ok "recovery: no containers remain with the old label (left=0)" \
    grep -qx 'RECOVERY_LEFT 0' <<<"$RECOVERY_OUT"
assert_ok "recovery: no volumes remain with the old label (volumes_left=0)" \
    grep -qx 'RECOVERY_VOLUMES_LEFT 0' <<<"$RECOVERY_OUT"
assert_ok "recovery: no secrets remain with the old id (secrets_left=0)" \
    grep -qx 'RECOVERY_SECRETS_LEFT 0' <<<"$RECOVERY_OUT"
assert_py "recovery: the sandbox's volumes were inventoried before the recovery" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECOVERY_VOLUMES_BEFORE ")).split(" ", 1)[1]
assert [v for v in before.split(",") if v], "no volume carried the label before the recovery"
' "$RECOVERY_LOG"
assert_py "recovery: at least one id-anchored secret existed before the recovery" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECOVERY_SECRETS_BEFORE ")).split(" ", 1)[1]
assert [n for n in before.split(",") if n], "no id-anchored secret existed before the recovery"
' "$RECOVERY_LOG"
assert_ok "recovery: the gateway restart was logged" \
    grep -q "Restarting OpenShell gateway after a stalled sandbox deletion" "$RECOVERY_LOG"

# ============================================================================
print_header "=== 16. Stalled-deletion reclaim: live old container ==="
# The stalled-deletion recovery in setup() stops and removes the stalled
# sandbox's containers by the openshell.ai/sandbox-id podman label before the
# gateway restart. The driver plants a live decoy container carrying that
# label next to the real sandbox container, then runs the reclaim: the decoy
# and the real sandbox container must both be gone afterwards. The driver
# also lists the containers labeled as the sandbox workload
# (openshell.ai/isolation-role=sandbox, a label the supervisor does not
# carry) before and after the reclaim, so the check fails if the reclaim
# leaves the workload container behind. This removes the live sandbox's own
# container, exactly what the wedged cleanup would have done, which is why
# this is the last section: after it, the script must not touch the sandbox.
RECLAIM_LOG="$TMPDIR_E2E/reclaim-check.log"
driver reclaim-check > "$RECLAIM_LOG" 2>&1 || true
RECLAIM_OUT="$(tr -d '\r' < "$RECLAIM_LOG")"
if grep -q "DRIVER_OK reclaim-check" <<<"$RECLAIM_OUT"; then
    pass "reclaim: the driver completed"
else
    fail "reclaim: the driver completed"
    tail -60 "$RECLAIM_LOG"
fi
assert_ok "reclaim: the decoy was running before the reclaim" \
    grep -qx 'RECLAIM_DECOY_RUNNING true' <<<"$RECLAIM_OUT"
assert_py "reclaim: the decoy was live in the before-list" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECLAIM_BEFORE ")).split(" ", 1)[1]
names = [n for n in before.split(",") if n]
assert "ci-reclaim-decoy" in names, before
' "$RECLAIM_LOG"
assert_py "reclaim: the real sandbox container was in the before-list" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECLAIM_BEFORE ")).split(" ", 1)[1]
names = [n for n in before.split(",") if n]
others = [n for n in names if n != "ci-reclaim-decoy"]
assert others, f"only the decoy carried the label: {names}"
' "$RECLAIM_LOG"
assert_py "reclaim: the workload container was in the before-list" '
import sys
log = open(sys.argv[1]).read()
workload = next(l for l in log.splitlines() if l.startswith("RECLAIM_WORKLOAD ")).split(" ", 1)[1]
before = next(l for l in log.splitlines() if l.startswith("RECLAIM_BEFORE ")).split(" ", 1)[1]
w = [n for n in workload.split(",") if n]
b = [n for n in before.split(",") if n]
assert w, "no container carried the workload isolation-role label"
missing = [n for n in w if n not in b]
assert not missing, f"workload container(s) not in the label list: {missing} (before={b})"
' "$RECLAIM_LOG"
assert_py "reclaim: the reclaim removed every container it found" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECLAIM_BEFORE ")).split(" ", 1)[1]
removed = next(l for l in log.splitlines() if l.startswith("RECLAIM_REMOVED ")).split(" ", 1)[1]
b = sorted(filter(None, before.split(",")))
r = sorted(filter(None, removed.split(",")))
assert "ci-reclaim-decoy" in r, removed
assert b and b == r, f"before={b} removed={r}"
' "$RECLAIM_LOG"
assert_ok "reclaim: no containers remain with the label (left=0)" \
    grep -qx 'RECLAIM_LEFT 0' <<<"$RECLAIM_OUT"
assert_ok "reclaim: no workload containers remain (workload_left=0)" \
    grep -qx 'RECLAIM_WORKLOAD_LEFT 0' <<<"$RECLAIM_OUT"
assert_ok "reclaim: no volumes remain with the label (volumes_left=0)" \
    grep -qx 'RECLAIM_VOLUMES_LEFT 0' <<<"$RECLAIM_OUT"
assert_ok "reclaim: no secrets remain with the id (secrets_left=0)" \
    grep -qx 'RECLAIM_SECRETS_LEFT 0' <<<"$RECLAIM_OUT"
assert_py "reclaim: the sandbox's volumes were inventoried before the reclaim" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECLAIM_VOLUMES_BEFORE ")).split(" ", 1)[1]
assert [v for v in before.split(",") if v], "no volume carried the label before the reclaim"
' "$RECLAIM_LOG"
assert_py "reclaim: at least one id-anchored secret existed before the reclaim" '
import sys
log = open(sys.argv[1]).read()
before = next(l for l in log.splitlines() if l.startswith("RECLAIM_SECRETS_BEFORE ")).split(" ", 1)[1]
assert [n for n in before.split(",") if n], "no id-anchored secret existed before the reclaim"
' "$RECLAIM_LOG"

echo ""
print_header "=== All test sections complete ==="
