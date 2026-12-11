"""E2E driver for sandbox-profile egress on the OpenShell backend.

``tests/e2e/e2e-openshell-profile.sh`` probes the network from inside the
sandbox; this driver does the parts that are Python API only. It builds an
:class:`~agentic_ci.backends.openshell.OpenShellBackend` for the Codex
harness (OpenAI key) or the Claude Code harness (Anthropic API key),
optionally with a central sandbox profile, and then either creates the
sandbox (``setup``) or switches the setup shim's egress (``phase``). A
switch also kills the processes earlier execs left running and detaches the
credential provider (openai, api-key or vertex) for the setup and validate
phases (attaches it for agent).

``otlp-run`` checks Codex telemetry through the sandbox: it starts
agentic-ci's OTLP collector, creates the sandbox with the collector rule,
switches to the setup phase and back to the agent phase, and runs Codex
through the harness (the env script, ``codex login`` and the OTLP exporter
flags) against a fake Responses API that the shell script serves on
``host.openshell.internal:<mock-port>``. It prints ``OTLP_*`` lines that
describe what reached the collector.

With toolchains in the profile, ``setup`` also provisions them (real
downloads on the host); ``--run-dir`` receives ``toolchains.json`` and
``--env-out`` the toolchain lines the env script exports. ``agent-exec``
sets the sandbox up (a reuse, so provisioning skips what the sandbox has),
writes the env script and runs ``--agent-script`` under ``codex sandbox``
through it, the way the agent itself is started, in a ``bash -lc`` login
shell like the one codex's shell tool gives the agent's commands.

``steps-run`` exercises the profile's setup and validate steps: it sets the
sandbox up (the setup steps run under the setup phase and ENVIRONMENT.md is
written), then runs ``OpenShellBackend.run()`` with an agent that is
``--agent-script`` run as ``bash -lc`` under ``codex sandbox`` after
``codex login`` (so ``$CODEX_HOME/auth.json`` exists, as in a real run).
After it, ``run()`` wipes the credential files, runs the validate commands,
discards the ``discard_before_download`` paths and downloads the workdir; the
records land in ``--run-dir``.

``reclaim-check`` reproduces the stalled-deletion recovery: it creates the
sandbox, plants a live decoy container carrying the sandbox's
``openshell.ai/sandbox-id`` podman label, then runs
``sandbox.reclaim_stalled_containers(record_id)`` and prints ``RECLAIM_*``
lines. The reclaim removes the live sandbox's own container too, exactly what
the wedged cleanup would have done, so this must be the last sandbox section
in the script. Run it through that script only: its preflight (which runs
while both ``CI`` and ``E2E_REPLACE_OPENSHELL`` are unset or empty, so a
non-empty ``CI=false`` sidesteps it) refuses to start over a gateway or
sandbox it did not create, and the subcommand alone would reclaim whatever
``ci`` sandbox the gateway serves, including one a developer kept with
``agentic-ci run --keep``.

No LLM is called: the credential provider needs a key to be created, and the
shell script passes a fake one.

Usage::

    python3 tests/e2e/openshell_profile_driver.py setup --image IMG --workdir DIR \\
        [--harness {codex,claude-code}] [--profile-json '{"egress": ["npm", "goproxy"]}']
    python3 tests/e2e/openshell_profile_driver.py phase {setup,validate,agent} \\
        --image IMG --workdir DIR [--harness {codex,claude-code}] \\
        --profile-json '{"egress": ["npm", "goproxy"]}'
    python3 tests/e2e/openshell_profile_driver.py otlp-run --image IMG --workdir DIR \\
        --profile-json '{"egress": ["npm"]}' --mock-port PORT --stall-seconds SECONDS
    python3 tests/e2e/openshell_profile_driver.py agent-exec --image IMG --workdir DIR \\
        --profile-json '{"toolchains": {"go": "auto"}}' --agent-script 'go version'
    python3 tests/e2e/openshell_profile_driver.py steps-run --image IMG --workdir DIR \\
        --profile-json '{"setup": [...], "validate": [...]}' --run-dir DIR/_run \\
        --agent-script 'cat /sandbox/.agentic-ci/ENVIRONMENT.md'
    python3 tests/e2e/openshell_profile_driver.py reclaim-check --image IMG --workdir DIR

The Claude Code harness selects api-key auth only when ANTHROPIC_API_KEY is
set in the environment, and Vertex auth when neither it nor
CLAUDE_CODE_OAUTH_TOKEN is.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from agentic_ci import otel
from agentic_ci.backends.openshell import OpenShellBackend, sandbox
from agentic_ci.harness import ClaudeCodeHarness, CodexHarness, Harness
from agentic_ci.sandbox_profile import parse_profile

_HARNESSES: dict[str, type[Harness]] = {"codex": CodexHarness, "claude-code": ClaudeCodeHarness}

# The model name the otlp-run command gives Codex; the fake Responses API
# accepts any, and the collector must report it back.
OTLP_MODEL = "e2e-mock-model"

# Bound for the podman calls the reclaim-check subcommand makes.
_RECLAIM_PODMAN_TIMEOUT_SECONDS = 120.0


def _recorded_podman_socket() -> str | None:
    """Return the socket the running gateway's compute driver recorded, or None.

    A raw read of the podman-socket record file under
    ``$HOME/.local/state/openshell``, with the path knowledge deliberately
    repeated here instead of imported from the production modules: the
    oracle stays independent of the code under test. Only the trailing
    newline the writer appends is removed; an unreadable record reads as
    None as well.
    """
    path = os.path.join(os.path.expanduser("~/.local/state/openshell"), "podman-socket")
    try:
        with open(path, newline="") as fh:
            sock = fh.read().removesuffix("\n")
    except (OSError, UnicodeDecodeError):
        return None
    return sock or None


def _reclaim_podman_url() -> list[str]:
    """Pin the raw podman CLI to the store the gateway's compute driver uses.

    The bare CLI follows ``CONTAINER_CONNECTION``/``CONTAINER_HOST``, so the
    check must pin the same store the gateway's driver uses. The socket is
    read from the gateway's own record file (a raw read, not a call into the
    production ``driver_socket``/``_podman_url_args`` helpers, keeping the
    oracle independent): a gateway left over from a session with a different
    socket environment would otherwise make this check plant and list the
    decoy in the wrong store. The E2E normally starts its own gateway, whose
    record exists; the fallback to the current-environment derivation (with
    the same precedence the driver applies: ``OPENSHELL_PODMAN_SOCKET``,
    then ``$XDG_RUNTIME_DIR/podman/podman.sock``, then
    ``/run/user/<uid>/podman/podman.sock``) covers a hand-started gateway
    from before the record existed.
    """
    sock = _recorded_podman_socket()
    if sock is None:
        sock = os.environ.get("OPENSHELL_PODMAN_SOCKET")
    if not sock:
        xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        sock = f"{xdg}/podman/podman.sock"
    # Percent-encode like production _podman_url_args: the podman CLI decodes
    # URL escapes in --url while the driver dials the recorded path literally.
    return ["--url", f"unix://{quote(sock, safe='/')}"]


def _reclaim_label_ps(record_id: str) -> list[str]:
    """Names of the containers carrying the sandbox id label, by a raw podman call.

    Independent of the code under test, like the raw ``podman run`` that
    plants the decoy.
    """
    result = subprocess.run(
        [
            "podman",
            *_reclaim_podman_url(),
            "ps",
            "-a",
            "--filter",
            f"label=openshell.ai/sandbox-id={record_id}",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        reason = result.stderr.strip() or f"exit status {result.returncode}"
        raise RuntimeError(f"podman ps failed: {reason}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _reclaim_role_ps(record_id: str) -> list[str]:
    """Names of the sandbox's workload containers, by a raw podman call.

    Independent of the code under test, like the raw ``podman run`` that
    plants the decoy. The OpenShell podman driver labels the workload
    container with ``openshell.ai/isolation-role=sandbox``; the supervisor
    carries a different role. Both also carry the sandbox id label, so the
    isolation-role query is scoped to this sandbox's id as well: store-wide,
    an unrelated sandbox's workload container would false-fail the check on
    a shared store. The repeated ``--filter`` flags AND together.
    """
    result = subprocess.run(
        [
            "podman",
            *_reclaim_podman_url(),
            "ps",
            "-a",
            "--filter",
            "label=openshell.ai/isolation-role=sandbox",
            "--filter",
            f"label=openshell.ai/sandbox-id={record_id}",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        reason = result.stderr.strip() or f"exit status {result.returncode}"
        raise RuntimeError(f"podman ps failed: {reason}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


class _ScriptAgentHarness(CodexHarness):
    """Codex whose "agent" is a script: ``codex login``, then the script under ``codex sandbox``."""

    def __init__(self, script: str) -> None:
        self._script = script

    def build_args(
        self, prompt, model, extra_args=None, otel_endpoint=None, externally_sandboxed=False
    ):
        return [
            "bash",
            "-c",
            'printf "%s" "$OPENAI_API_KEY" | codex login --with-api-key >/dev/null 2>&1'
            " || echo CODEX_LOGIN_FAILED; "
            'exec codex sandbox -c \'sandbox_mode="danger-full-access"\' -- bash -lc "$1"',
            "--",
            self._script,
        ]


def _backend(args: argparse.Namespace, policy: str | None = None) -> OpenShellBackend:
    profile = None
    if args.profile_json:
        profile = parse_profile(json.loads(args.profile_json), source="central").profile
    harness: Harness
    if args.command == "steps-run":
        harness = _ScriptAgentHarness(args.agent_script)
    else:
        harness = _HARNESSES[args.harness]()
    backend = OpenShellBackend(
        workdir=str(args.workdir),
        image=args.image,
        policy=policy,
        harness=harness,
        sandbox_profile=profile,
    )
    backend.run_dir = args.run_dir
    return backend


def _setup(backend: OpenShellBackend, args: argparse.Namespace) -> None:
    """``backend.setup()``, then write the toolchain env lines to ``--env-out``."""
    backend.setup()
    if args.env_out is not None:
        lines = backend.toolchain_env.script_lines()
        args.env_out.write_text("".join(f"{line}\n" for line in lines))


def _agent_exec(backend: OpenShellBackend, args: argparse.Namespace) -> int:
    """Run ``--agent-script`` as ``bash -lc`` under ``codex sandbox`` through the env script."""
    _setup(backend, args)
    backend._write_env_script("e2e-model")
    command = backend._agent_command(
        f"/sandbox/{args.workdir.name}",
        [
            "codex",
            "sandbox",
            "-c",
            'sandbox_mode="danger-full-access"',
            "--",
            # A login shell, as codex's shell tool runs the agent's commands.
            "bash",
            "-lc",
            args.agent_script,
        ],
    )
    result = subprocess.run(
        [
            "openshell",
            "sandbox",
            "exec",
            "--name",
            sandbox.SANDBOX_NAME,
            "--no-tty",
            "--",
            *command,
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    print(result.stdout, end="", flush=True)
    print(result.stderr, end="", file=sys.stderr, flush=True)
    return result.returncode


def _mock_provider_args(mock_port: int) -> list[str]:
    """Codex ``-c`` flags that point it at the fake Responses API on the host alias."""
    base_url = f"http://host.openshell.internal:{mock_port}/v1"
    provider = f'{{name="agentic-ci e2e mock", base_url="{base_url}", wire_api="responses"}}'
    return ["-c", 'model_provider="e2emock"', "-c", f"model_providers.e2emock={provider}"]


def _otlp_run(args: argparse.Namespace) -> int:
    """Run Codex once through the harness with OTLP on; print what the collector got."""
    run_dir = tempfile.mkdtemp(prefix="agentic-ci-e2e-otlp.")
    # The fake Responses API listens on the host; only the agent binaries may
    # reach it, like the collector.
    policy_file = Path(run_dir) / "mock-policy.yml"
    policy_file.write_text(
        f"endpoints:\n  - 'host.openshell.internal:{args.mock_port}:read-write'\n"
    )
    backend = _backend(args, policy=str(policy_file))
    proc, port, log_file, rate_file = otel.start_collector(
        run_dir, bind_addr=backend.collector_bind_address
    )
    os.environ["OTEL_RATE_FILE"] = rate_file
    try:
        backend.setup(otel_port=port)
        # Setup, then agent: the collector rule is parked and restored.
        backend._set_egress_phase("setup")
        backend._set_egress_phase("agent")
        start = time.time()
        rc = backend.run(
            prompt="Reply with only the word pong.",
            model=OTLP_MODEL,
            otel_port=port,
            otel_rate_file=rate_file,
            extra_args=_mock_provider_args(args.mock_port),
        )
        seconds = time.time() - start
    finally:
        otel.stop_collector(proc)
    records = []
    if os.path.exists(log_file):
        with open(log_file) as fh:
            records = [json.loads(line) for line in fh if line.strip()]
    logs = [r for r in records if "/v1/logs" in r.get("path", "")]
    late = [
        r for r in logs if datetime.fromisoformat(r["ts"]).timestamp() >= start + args.stall_seconds
    ]
    token_totals, _, api_requests, _ = otel.parse_metrics(records)
    models = ",".join(sorted({model for model, _ in token_totals})) or "-"
    tokens = sum(token_totals.values())
    # Floor, not round: a run of 149.5 s must not pass a 150 s stall check.
    print(f"OTLP_RUN rc={rc} seconds={int(seconds)} collector_port={port}", flush=True)
    print(f"OTLP_RECORDS {len(records)} logs={len(logs)} logs_after_stall={len(late)}")
    print(f"OTLP_RESPONSES {len(api_requests)} models={models} tokens={tokens:.0f}")
    return rc


def _reclaim_check(args: argparse.Namespace) -> int:
    """Plant a live decoy labeled with the sandbox's id, then reclaim by label.

    This removes the live sandbox's container too, exactly what the wedged
    cleanup would have done; it must be the last sandbox section in the
    script.
    """
    backend = _backend(args)
    backend.setup()
    record_id = sandbox.sandbox_id()
    if record_id is None:
        # The record must exist for this check: there is nothing to reclaim
        # and no id to filter the listings by.
        print("RECLAIM_ERROR the sandbox record is gone before the check", flush=True)
        return 1
    print(f"RECLAIM_ID {record_id}", flush=True)
    # A leftover decoy from a previous failed run would make the podman run
    # fail with a name conflict and poison every rerun on the same host;
    # remove any and ignore the result.
    subprocess.run(
        ["podman", *_reclaim_podman_url(), "rm", "-f", "ci-reclaim-decoy"],
        capture_output=True,
        text=True,
        timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
        check=False,
    )
    decoy = subprocess.run(
        [
            "podman",
            *_reclaim_podman_url(),
            "run",
            "-d",
            "--name",
            "ci-reclaim-decoy",
            "--label",
            f"openshell.ai/sandbox-id={record_id}",
            "--entrypoint",
            "/bin/sh",
            args.image,
            "-c",
            "sleep 600",
        ],
        capture_output=True,
        text=True,
        timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
    )
    if decoy.returncode != 0:
        print(f"RECLAIM_DECOY_FAILED {decoy.stderr.strip()}", flush=True)
        return 1
    decoy_id = decoy.stdout.strip()
    try:
        # The decoy must actually be running before the reclaim; a stopped
        # or missing decoy would pass the failure-side assertions without
        # proving anything. The ps -a based listings below stay as they
        # are: stopped containers must still count as leftovers in the
        # survivor check.
        inspect = subprocess.run(
            [
                "podman",
                *_reclaim_podman_url(),
                "inspect",
                "-f",
                "{{.State.Running}}",
                decoy_id,
            ],
            capture_output=True,
            text=True,
            timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
        )
        decoy_running = inspect.returncode == 0 and inspect.stdout.strip() == "true"
        print(f"RECLAIM_DECOY_RUNNING {'true' if decoy_running else 'false'}", flush=True)
        if not decoy_running:
            print("RECLAIM_DECOY_FAILED the decoy is not running before the reclaim", flush=True)
            return 1
        workload = _reclaim_role_ps(record_id)
        print(f"RECLAIM_WORKLOAD {','.join(workload)}", flush=True)
        before = _reclaim_label_ps(record_id)
        print(f"RECLAIM_BEFORE {','.join(before)}", flush=True)
        removed = sandbox.reclaim_stalled_containers(record_id)
        print(f"RECLAIM_REMOVED {','.join(removed)}", flush=True)
        left = _reclaim_label_ps(record_id)
        print(f"RECLAIM_LEFT {len(left)}", flush=True)
        workload_left = _reclaim_role_ps(record_id)
        print(f"RECLAIM_WORKLOAD_LEFT {len(workload_left)}", flush=True)
        failures = []
        if not workload:
            failures.append(
                "no container carried the workload isolation-role label before the reclaim"
            )
        else:
            missing = [name for name in workload if name not in before]
            if missing:
                failures.append(
                    f"the workload container(s) were not in the label list: {','.join(missing)}"
                )
        if workload_left:
            failures.append(
                f"workload containers still carry the isolation-role label:"
                f" {','.join(workload_left)}"
            )
        if "ci-reclaim-decoy" not in before:
            failures.append("the decoy was not live before the reclaim")
        if len(before) < 2:
            failures.append("the real sandbox container was not in the label list")
        if "ci-reclaim-decoy" not in removed:
            failures.append("the reclaim did not remove the decoy")
        if len(set(before) - set(removed)) > 0:
            left_behind = ",".join(sorted(set(before) - set(removed)))
            failures.append(f"the reclaim left containers behind: {left_behind}")
        if left:
            failures.append(f"containers still carry the label: {','.join(left)}")
        for failure in failures:
            print(f"RECLAIM_ASSERT {failure}", flush=True)
        return 1 if failures else 0
    finally:
        # The reclaim removes the decoy itself on the success path, so this
        # only acts on the id when it still exists. A cleanup failure must
        # not replace the original failure.
        if decoy_id:
            try:
                subprocess.run(
                    ["podman", *_reclaim_podman_url(), "rm", "-f", decoy_id],
                    capture_output=True,
                    timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
                    check=False,
                )
            except Exception:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description="E2E driver for sandbox-profile egress.")
    choices = ["setup", "phase", "otlp-run", "agent-exec", "steps-run", "reclaim-check"]
    parser.add_argument("command", choices=choices)
    parser.add_argument("phase", nargs="?", choices=["setup", "validate", "agent"])
    parser.add_argument("--image", required=True)
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--harness", choices=sorted(_HARNESSES), default="codex")
    parser.add_argument("--profile-json", default=None)
    parser.add_argument("--mock-port", type=int, default=0)
    parser.add_argument("--stall-seconds", type=int, default=0)
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--env-out", type=Path, default=None)
    parser.add_argument("--agent-script", default="")
    args = parser.parse_args()

    if args.command == "otlp-run":
        if not args.mock_port:
            parser.error("otlp-run needs --mock-port")
        rc = _otlp_run(args)
        if rc != 0:
            print(f"DRIVER_FAIL otlp-run rc={rc}", flush=True)
            return 1
        print("DRIVER_OK otlp-run", flush=True)
        return 0
    if args.command == "reclaim-check":
        # A failure (including a reclaim that refuses to vouch for the
        # cleanup) ends with DRIVER_FAIL and a nonzero exit.
        try:
            rc = _reclaim_check(args)
        except Exception as err:
            print(f"RECLAIM_ERROR {err}", flush=True)
            rc = 1
        print(f"DRIVER_{'OK' if rc == 0 else 'FAIL'} reclaim-check", flush=True)
        return 0 if rc == 0 else 1
    backend = _backend(args)
    if args.command == "steps-run":
        backend.setup()
        rc = backend.run("unused: the agent is a script", "e2e-model", streaming=False)
        print(f"DRIVER_{'OK' if rc == 0 else 'FAIL'} steps-run rc={rc}", flush=True)
        return 0 if rc == 0 else 1
    if args.command == "agent-exec":
        rc = _agent_exec(backend, args)
        print(f"DRIVER_{'OK' if rc == 0 else 'FAIL'} agent-exec rc={rc}", flush=True)
        return 0 if rc == 0 else 1
    if args.command == "setup":
        _setup(backend, args)
    else:
        if args.phase is None:
            parser.error("phase needs setup, validate or agent")
        if backend.sandbox_profile is None:
            parser.error("phase needs --profile-json")
        backend._set_egress_phase(args.phase)
    print(f"DRIVER_OK {args.command} {args.phase or ''}".rstrip(), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
