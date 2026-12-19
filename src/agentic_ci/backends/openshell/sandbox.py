"""OpenShell sandbox lifecycle management."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import quote

import yaml

from agentic_ci import log
from agentic_ci.backends.openshell import gateway
from agentic_ci.backends.openshell.policy import (
    BASE_POLICY,
    EGRESS_PHASES,
    ENCODED_SLASH_HOSTS,
    resolve_endpoints,
)
from agentic_ci.backends.openshell.provider import PROVIDER_NAME, requires_provider
from agentic_ci.sandbox_profile import SandboxProfile, is_raw_endpoint

SANDBOX_NAME = "ci"

AGENT_BINARY_PATHS = (
    "/usr/local/bin/claude",
    "/usr/local/sbin/claude",
    "/usr/local/bin/opencode",
    "/usr/local/sbin/opencode",
    "/usr/local/bin/codex",
    "/usr/local/sbin/codex",
)

# Setup and validate steps run under this shim, shipped in the sandbox images.
# OpenShell matches a connection to rules by the caller's executable and its
# parent chain, so rules bound to the shim apply to a step and everything it
# starts, and to nothing else. The shim forks and waits instead of exec-ing,
# so it stays in the parent chain.
#
# The shim lets setup and validate reach preset hosts without widening the
# agent's egress. It is an extra layer, not isolation: any sandbox process can
# run it, including one the agent left behind, and it would get the shim's
# egress whenever shim rules are live. What keeps the agent out is that shim
# rules exist only in the setup and validate phases, the agent's rules are
# parked then, every process left from an earlier exec is killed before a
# shim phase opens (stop_leftover_processes), and the credential provider is
# detached while it is open (detach_provider).
SANDBOX_SETUP_SHIM = "/usr/local/bin/agentic-ci-sandbox-setup"

# Rules the phase switch adds are named PHASE_RULE_PREFIX + index. Any rule
# with this prefix is replaced on every switch.
PHASE_RULE_PREFIX = "agentic_ci_phase_"

# Rules OpenShell composes for an attached provider. They are not part of
# ``policy get --base`` and the server refuses them in ``policy set``.
_PROVIDER_RULE_PREFIX = "_provider_"

# While the setup shim's egress is open (the setup and validate phases), every
# agent binary path in a user rule is rewritten to this prefix plus the path,
# so the rule stays in the policy with its credential bindings but matches no
# process: a step cannot reach agent egress by running an agent binary under
# the shim. The agent phase strips the prefix again. Nothing can be created
# under /proc, so no executable can ever have a parked path.
PARKED_BINARY_PREFIX = "/proc/agentic-ci-parked"

_ALLOWED_IP_OPTION = "allowed-ip="


def _run(args, **kwargs):
    """Run a CLI command (openshell, or host podman for the reclaim path) with logging."""
    log.detail("exec", " ".join(args))
    return subprocess.run(args, **kwargs)


def exists():
    """Check if the sandbox already exists."""
    result = _run(
        ["openshell", "sandbox", "get", SANDBOX_NAME],
        capture_output=True,
    )
    return result.returncode == 0


def create(
    image: str | None = None,
    policy_path: str | None = None,
    otel_port: int | None = None,
    workdir: str = ".",
    approval_mode: str | None = None,
    auth_mode: str | None = None,
    memory: str | None = None,
    cpu: str | None = None,
    gpu: int | None = None,
    profile: SandboxProfile | None = None,
) -> None:
    """Create a persistent sandbox with the CI provider attached, if *auth_mode* uses one.

    The sandbox is created first, then the network policy is applied
    via ``openshell policy update --wait`` to ensure the supervisor
    has compiled and activated the rules before the agent starts.

    ``memory``, ``cpu`` and ``gpu`` size the sandbox. All three default to
    ``None``, which passes no resource flag and leaves the effective limits to
    the compute driver and host configuration. An agent that exceeds a memory
    limit is OOM-killed by the cgroup, and from inside the sandbox that looks
    like the sandbox simply vanishing: the supervisor's log stops mid-line and
    the next command reports ``sandbox is not ready``.

    Args:
        image: Sandbox image to create from.
        policy_path: Path to a network policy file to merge in.
        otel_port: Port for the OTEL collector on the host.
        workdir: Directory the policy file is resolved relative to.
        approval_mode: Enables agent policy proposals when set.
        memory: Memory limit, e.g. ``"8Gi"``. None uses OpenShell's default.
        cpu: CPU limit, e.g. ``"4"`` or ``"2.5"``. None uses OpenShell's default.
        gpu: GPU count to request, e.g. ``1``. None requests no GPU, which
            means an accelerator on the host is not visible to the agent even
            when the container running this can see it.
        profile: Sandbox profile whose agent-phase egress is added to the
            policy. None keeps the policy exactly as without profiles.
    """
    args = [
        "openshell",
        "sandbox",
        "create",
        "--name",
        SANDBOX_NAME,
        "--no-tty",
        "--no-auto-providers",
    ]
    if requires_provider(auth_mode):
        args.extend(["--provider", PROVIDER_NAME])
    if approval_mode:
        args.extend(["--approval-mode", approval_mode])
    if image:
        args.extend(["--from", image])
    if memory:
        args.extend(["--memory", str(memory)])
    if cpu:
        args.extend(["--cpu", str(cpu)])
    if gpu:
        args.extend(["--gpu", str(gpu)])
    # Always hand the supervisor an explicit base policy; see BASE_POLICY
    # for why image policy discovery must not run.
    fd, base_policy_file = tempfile.mkstemp(prefix="agentic-ci-base-policy-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w") as fh:
            yaml.safe_dump(BASE_POLICY, fh, default_flow_style=False)
        args.extend(["--policy", base_policy_file])
        # The trailing argv becomes the sandbox's canonical main process.
        # Use a persistent process so the supervisor stays alive to accept
        # policy updates; --detach returns control to the caller immediately.
        args.extend(["--detach", "--", "sleep", "infinity"])
        _run(args, check=True)
    finally:
        os.unlink(base_policy_file)

    if approval_mode:
        _run(
            [
                "openshell",
                "settings",
                "set",
                SANDBOX_NAME,
                "--key",
                "agent_policy_proposals_enabled",
                "--value",
                "true",
            ],
            check=True,
        )

    _apply_policy(
        policy_path,
        otel_port=otel_port,
        workdir=workdir,
        auth_mode=auth_mode,
        profile=profile,
    )


def _apply_policy(policy_path, otel_port=None, workdir=".", auth_mode=None, profile=None):
    """Apply network policy endpoints and wait for activation.

    Uses ``openshell policy update`` to add endpoints incrementally, which
    preserves filesystem_policy and the other static fields of the base
    policy. The inference endpoints and credential resolution of an
    attached provider come from the rule OpenShell composes from its
    profile, so nothing is bound to the provider here: OpenShell refuses a
    sandbox policy that binds a provider whose profile declares endpoints.
    """
    endpoints = resolve_endpoints(
        policy_path, workdir=workdir, auth_mode=auth_mode, profile=profile
    )
    if otel_port:
        endpoints.append(f"host.openshell.internal:{otel_port}:read-write")
    if not endpoints:
        return

    args = [
        "openshell",
        "policy",
        "update",
        "--wait",
    ]
    for binary_path in AGENT_BINARY_PATHS:
        args.extend(["--binary", binary_path])
    for ep in endpoints:
        args.extend(["--add-endpoint", ep])
    args.append(SANDBOX_NAME)
    _run(args, check=True)
    if any(_endpoint_host(ep) in ENCODED_SLASH_HOSTS for ep in endpoints):
        # --add-endpoint cannot set allow_encoded_slash, and a profile without
        # setup or validate steps never switches phases, so apply the agent
        # phase now: its policy carries the option (see build_phase_policy).
        apply_phase_policy("agent", [])


def _endpoint_host(spec):
    """Return the host of a ``host:port:...`` endpoint string, trimmed and lower-cased."""
    return spec.split(":", 1)[0].strip().lower()


def _endpoint_to_policy(spec, index):
    """Convert one ``host:port:access[:protocol[:enforcement[:options]]]`` string.

    Returns the endpoint mapping a policy file uses (the shape
    ``openshell policy get -o json`` prints). The grammar is the one a central
    profile's raw egress must follow (:func:`agentic_ci.sandbox_profile.is_raw_endpoint`).
    Only ``allowed-ip=`` options are accepted: the credential options are
    never given to a setup-shim rule. Raises ``ValueError`` naming only the
    endpoint's position, never its text.
    """
    if not is_raw_endpoint(spec):
        raise ValueError(
            f"phase endpoint {index} is not host:port:access[:protocol[:enforcement[:options]]]"
        )
    host, port, access, protocol, enforcement, options = (spec.split(":") + [""] * 6)[:6]
    endpoint = {"host": host, "port": int(port), "access": access}
    if protocol:
        endpoint["protocol"] = protocol
    if enforcement:
        endpoint["enforcement"] = enforcement
    allowed_ips = []
    for option in options.split(",") if options else ():
        if not option.startswith(_ALLOWED_IP_OPTION):
            raise ValueError(
                f"phase endpoint {index} has a credential option, "
                "which a setup-shim rule never gets"
            )
        value = option[len(_ALLOWED_IP_OPTION) :]
        if value not in allowed_ips:
            allowed_ips.append(value)
    if allowed_ips:
        endpoint["allowed_ips"] = allowed_ips
    return endpoint


def _rebind(rule, park):
    """Return *rule* with its ``binaries`` adjusted for a phase, or None to drop it.

    Removes :data:`SANDBOX_SETUP_SHIM`, dropping the rule only when the shim
    was its only binary. With *park*, every agent binary path gets
    :data:`PARKED_BINARY_PREFIX`; without it, parked paths get their original
    path back (without duplicating one that is already there). A rule is
    never turned into one with an empty ``binaries`` list, whose meaning
    differs across OpenShell versions (it depends on the release and on
    ``require_binary_identity``: no binary at all, or any binary); a rule
    that already had no binaries is left as it is.
    """
    binaries = rule.get("binaries") if isinstance(rule, dict) else None
    if not isinstance(binaries, list) or not binaries:
        return rule
    kept = []
    for binary in binaries:
        path = binary.get("path") if isinstance(binary, dict) else None
        if path == SANDBOX_SETUP_SHIM:
            continue
        if isinstance(path, str):
            if park and path in AGENT_BINARY_PATHS:
                binary = {**binary, "path": PARKED_BINARY_PREFIX + path}
            elif not park and path.startswith(PARKED_BINARY_PREFIX + "/"):
                binary = {**binary, "path": path[len(PARKED_BINARY_PREFIX) :]}
            if any(isinstance(b, dict) and b.get("path") == binary["path"] for b in kept):
                continue
        kept.append(binary)
    if not kept:
        return None
    rule["binaries"] = kept
    return rule


def build_phase_policy(base_get_output, endpoints: Iterable[str], *, park_agent=False):
    """Build the policy for an egress phase from ``openshell policy get --base -o json``.

    Takes the ``.policy`` object, deep-copies it, and in ``network_policies``:

    1. drops every rule named with :data:`PHASE_RULE_PREFIX` (the previous
       phase's rules) or ``_provider_`` (composed by the server);
    2. removes :data:`SANDBOX_SETUP_SHIM` from every other rule's
       ``binaries``, dropping a rule only when the shim was its only binary;
    3. with *park_agent* (the setup and validate phases), parks every agent
       binary path under :data:`PARKED_BINARY_PREFIX` so no process matches
       the agent's rules while the shim's egress is open; without it (the
       agent phase), restores the parked paths;
    4. adds one rule per endpoint, in order and de-duplicated, named
       ``PHASE_RULE_PREFIX + index`` and bound to the shim only;
    5. sets ``allow_encoded_slash`` on every L7 (``rest``) endpoint for a
       host in :data:`ENCODED_SLASH_HOSTS`, in the shim's rules and the
       agent's alike, since ``openshell policy update`` cannot set it and
       two endpoints for one host must agree on it.

    One rule per endpoint mirrors the rules ``openshell policy update``
    creates and the shape the September 2026 spike verified, and keeps each
    endpoint's options independent. Every other field (``version``,
    ``filesystem_policy``, ``landlock``, ``process``, rule names and endpoints,
    and the credential bindings on user rules) is returned unchanged:
    ``openshell policy set`` needs the whole object and refuses to drop the
    static fields of a live sandbox.

    Returns the raw policy dict for ``openshell policy set``. Raises
    ``ValueError`` when ``.policy`` or its ``network_policies`` is missing or
    an endpoint is malformed; the message never includes policy content.
    """
    raw_policy = base_get_output.get("policy") if isinstance(base_get_output, dict) else None
    if not isinstance(raw_policy, dict):
        raise ValueError("policy get output has no 'policy' object")
    if not isinstance(raw_policy.get("network_policies"), dict):
        raise ValueError("policy get output has no 'network_policies' mapping")

    new_rules = [
        _endpoint_to_policy(spec, index) for index, spec in enumerate(dict.fromkeys(endpoints))
    ]

    policy = copy.deepcopy(raw_policy)
    rules = {}
    for name, rule in policy["network_policies"].items():
        if str(name).startswith((PHASE_RULE_PREFIX, _PROVIDER_RULE_PREFIX)):
            continue
        kept = _rebind(rule, park_agent)
        if kept is not None:
            rules[name] = kept
    for index, endpoint in enumerate(new_rules):
        name = f"{PHASE_RULE_PREFIX}{index}"
        rules[name] = {
            "name": name,
            "endpoints": [endpoint],
            "binaries": [{"path": SANDBOX_SETUP_SHIM}],
        }
    _allow_encoded_slashes(rules)
    policy["network_policies"] = rules
    return policy


def _allow_encoded_slashes(rules):
    """Set ``allow_encoded_slash`` on the L7 endpoints of :data:`ENCODED_SLASH_HOSTS` hosts.

    Only ``rest`` endpoints get it: the option belongs to OpenShell's HTTP
    request checks, and an L4 endpoint inspects no request.
    """
    for rule in rules.values():
        endpoints = rule.get("endpoints") if isinstance(rule, dict) else None
        for endpoint in endpoints if isinstance(endpoints, list) else ():
            if (
                isinstance(endpoint, dict)
                and endpoint.get("protocol") == "rest"
                and str(endpoint.get("host", "")).strip().lower() in ENCODED_SLASH_HOSTS
            ):
                endpoint["allow_encoded_slash"] = True


def _log_stderr(result):
    stderr = (result.stderr or "").strip()
    if stderr:
        log.detail("openshell stderr", stderr)


# Bounds for the gateway calls of a phase switch, so a gateway that stops
# answering fails the switch instead of hanging the run. `policy set --wait`
# waits up to its own 60 s default for the supervisor to load the policy.
_POLICY_GET_TIMEOUT_SECONDS = 30
_POLICY_SET_TIMEOUT_SECONDS = 90


def apply_phase_policy(phase, endpoints):
    """Switch the sandbox's setup-shim egress to *phase*.

    Reads the base policy, builds the phase policy with
    :func:`build_phase_policy` and applies the whole object with
    ``openshell policy set --wait``. ``openshell policy update`` is never
    used here: it folds an endpoint whose host overlaps an existing rule into
    that rule, where the shim could not be removed again.

    *phase* is one of ``setup``, ``validate`` or ``agent``. ``setup`` and
    ``validate`` also park the agent's rules (see :data:`PARKED_BINARY_PREFIX`),
    so running an agent binary under the shim gains nothing. ``agent`` strips
    every shim-bound rule, restores the agent's rules and takes no endpoints.
    Any policy change closes every open proxied connection in the sandbox,
    so switch only while nothing runs there. Nothing is applied when the
    policy would not change, so switching to the phase already in effect is
    free.

    Raises ``RuntimeError`` when an ``openshell`` command fails or prints
    unusable output. The message names the step and the failure class only;
    stderr goes to the job log.
    """
    if phase not in EGRESS_PHASES:
        raise ValueError(f"phase must be one of {', '.join(EGRESS_PHASES)}, not {phase!r}")
    endpoints = list(endpoints)
    if phase == "agent" and endpoints:
        raise ValueError("the agent phase opens no setup-shim endpoints")

    try:
        result = _run(
            ["openshell", "policy", "get", "--base", "-o", "json", SANDBOX_NAME],
            capture_output=True,
            text=True,
            timeout=_POLICY_GET_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Could not switch to the {phase} egress phase: openshell policy get "
            f"timed out ({type(exc).__name__}); see the job log"
        ) from exc
    if result.returncode != 0:
        _log_stderr(result)
        raise RuntimeError(
            f"Could not switch to the {phase} egress phase: openshell policy get "
            f"exited with status {result.returncode}; see the job log"
        )
    try:
        current = json.loads(result.stdout)
        policy = build_phase_policy(current, endpoints, park_agent=phase != "agent")
    except ValueError as exc:
        raise RuntimeError(
            f"Could not switch to the {phase} egress phase: unusable policy get output "
            f"({type(exc).__name__}); see the job log"
        ) from exc

    if policy == current["policy"]:
        log.info(f"Egress phase {phase}: policy unchanged")
        return

    fd, policy_file = tempfile.mkstemp(prefix="agentic-ci-phase-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w") as fh:
            yaml.safe_dump(policy, fh, default_flow_style=False)
        result = _run(
            ["openshell", "policy", "set", "--wait", "--policy", policy_file, SANDBOX_NAME],
            capture_output=True,
            text=True,
            timeout=_POLICY_SET_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Could not switch to the {phase} egress phase: openshell policy set "
            f"timed out ({type(exc).__name__}); see the job log"
        ) from exc
    finally:
        os.unlink(policy_file)
    if result.returncode != 0:
        _log_stderr(result)
        raise RuntimeError(
            f"Could not switch to the {phase} egress phase: openshell policy set "
            f"exited with status {result.returncode}; see the job log"
        )
    opened = len(dict.fromkeys(endpoints))
    log.info(f"Egress phase {phase}: {opened} setup-shim endpoint(s) open")


# In-sandbox helpers run with the image's own interpreter, by absolute path:
# PATH starts with /sandbox/.local/bin, which the agent can write. -I ignores
# PYTHON* variables, the user site and the working directory; -S skips site.
_SANDBOX_PYTHON = ("/usr/bin/python3", "-I", "-S", "-c")

# Every internal exec passes --no-login-shell. Without it OpenShell runs the
# command as "bash -lc", which sources the agent-writable ~/.bash_profile
# first: code the agent left there could define a shell function named
# /usr/bin/python3 that forges the scan's or the probe's output, or set an
# EXIT trap that starts a daemon once the scan is done. With it the command
# runs under "bash -c", which reads no startup file. A supervisor too old to
# honor the flag refuses the exec (non-zero exit), which fails closed. Setup
# and validate steps, once they run through the shim, need it as well.
_INTERNAL_EXEC = ("openshell", "sandbox", "exec", "--name", SANDBOX_NAME, "--no-tty")
_NO_LOGIN_SHELL = "--no-login-shell"

# Finds or kills the sandbox user's processes from inside the sandbox.
# OpenShell has no per-exec kill: a process an exec leaves running (a
# "nohup ... &", a setsid daemon) survives the exec, reparented to the
# supervisor. Run as the sandbox user, this sees exactly the processes that
# user can signal.
#
#   main          print "MAIN <pid> <start_time>" for the sandbox's main
#                 process: the only process of this user whose parent is
#                 this exec's parent (the supervisor), which must be
#                 "sleep infinity" (its command line is printed for the job
#                 log; no agent code has run yet). Exits 3 when there is
#                 none yet, 5 when there is more than one, 6 when it is
#                 something else.
#   kill PID START DEADLINE
#                 SIGKILL every other process of this user, except this one
#                 and its ancestors, then scan again until none is left or
#                 DEADLINE seconds pass (exit 4). PID is spared only while
#                 its start time is START. When it is not, the record is
#                 stale (the supervisor exits with its entrypoint, so a live
#                 sandbox still has it), and the scan kills nothing and
#                 exits 7: killing the real main process would take the
#                 sandbox down.
#
# Processes are signalled one by one, never by process group or session:
# exec'd commands share the supervisor's process group and session (1), and
# kill(-1) would signal every process, the main one included. Stopping each
# round's processes before killing them keeps a watcher from respawning the
# ones it sees die. A zombie (every thread exited) counts as gone. Only
# ENOENT and ESRCH mean a process is gone; a /proc entry that cannot be read
# for any other reason counts as a live process of this user, so the scan
# fails closed. Process names are printed with ascii() for the job log only.
# The definitions are kept apart so tests can load them without running the
# scan.
_PROCESS_HELPERS = r"""
import errno
import os
import signal
import sys
import time

UID = os.getuid()
SELF = os.getpid()
GONE = (errno.ENOENT, errno.ESRCH)
UNREADABLE = "?"


def stat(path):
    try:
        with open(f"/proc/{path}/stat", "rb") as fh:
            data = fh.read()
    except OSError as exc:
        return None if exc.errno in GONE else UNREADABLE
    head, _, tail = data.rpartition(b")")
    fields = tail.split()
    if not head or len(fields) < 20:
        return UNREADABLE
    comm = head.partition(b"(")[2].decode("utf-8", "replace")
    return fields[0].decode(), int(fields[1]), int(fields[19]), comm


def owned(pid):
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("Uid:"):
                    return UID in [int(u) for u in line.split()[1:]]
    except OSError as exc:
        if exc.errno in GONE:
            return False
    except ValueError:
        pass
    return True


def alive(pid):
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError as exc:
        return exc.errno not in GONE
    for tid in tids:
        info = stat(f"{pid}/task/{tid}")
        if info == UNREADABLE or (info is not None and info[0] not in ("Z", "X")):
            return True
    return False


def lineage():
    seen = set()
    pid = SELF
    while pid > 0 and pid not in seen:
        seen.add(pid)
        info = stat(pid)
        if not isinstance(info, tuple):
            break
        pid = info[1]
    return seen


def others(spared):
    for name in os.listdir("/proc"):
        if name.isdigit() and int(name) not in spared and owned(int(name)):
            yield int(name)


def cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def is_sleep_infinity(data):
    argv = data.split(b"\0")
    if argv and argv[-1] == b"":
        argv.pop()
    name = [os.path.basename(arg) for arg in argv]
    if len(argv) == 2:
        return name[0] == b"sleep" and argv[1] == b"infinity"
    # A multi-call coreutils (the Hummingbird images) installs sleep as a
    # "#!/usr/bin/coreutils --coreutils-prog-shebang=sleep" script.
    return (
        len(argv) == 4
        and name[0] == b"coreutils"
        and argv[1] == b"--coreutils-prog-shebang=sleep"
        and name[2] == b"sleep"
        and argv[3] == b"infinity"
    )
"""

_PROCESS_SCRIPT = (
    _PROCESS_HELPERS
    + r"""

spared = lineage()
if sys.argv[1] == "main":
    parent = stat(SELF)[1]
    found = []
    for pid in others(spared):
        info = stat(pid)
        if isinstance(info, tuple) and info[1] == parent and alive(pid):
            found.append((info[2], pid))
    print(f"CANDIDATES {len(found)}")
    if not found:
        print("NO_MAIN")
        sys.exit(3)
    if len(found) > 1:
        print("AMBIGUOUS")
        sys.exit(5)
    start, pid = found[0]
    data = cmdline(pid)
    print(f"CMDLINE {ascii(data)}")
    if not is_sleep_infinity(data):
        print("NOT_SLEEP")
        sys.exit(6)
    print(f"MAIN {pid} {start}")
    sys.exit(0)

main_pid, main_start = int(sys.argv[2]), int(sys.argv[3])
info = stat(main_pid)
if not (isinstance(info, tuple) and info[2] == main_start and alive(main_pid)):
    print("MAIN_GONE")
    sys.exit(7)
spared.add(main_pid)
killed = {}
deadline = time.monotonic() + float(sys.argv[4])
while True:
    left = [pid for pid in others(spared) if alive(pid)]
    if not left or time.monotonic() > deadline:
        break
    for pid in left:
        info = stat(pid)
        killed.setdefault(pid, info[3] if isinstance(info, tuple) else "?")
    for sig in (signal.SIGSTOP, signal.SIGKILL):
        for pid in left:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
    time.sleep(0.1)
for pid, comm in sorted(killed.items()):
    print(f"KILLED pid={pid} comm={ascii(comm)}")
print(f"LEFT {len(left)}")
sys.exit(4 if left else 0)
"""
)

# Exit statuses of _PROCESS_SCRIPT, and what each means for the error text.
_SCAN_NO_MAIN = 3
_SCAN_SURVIVORS = 4
_SCAN_MAIN_GONE = 7
_SCAN_FAILURES = {
    _SCAN_NO_MAIN: "no process was found",
    5: "more than one candidate process was found",
    6: "the only candidate is not the sandbox's sleep infinity",
    _SCAN_MAIN_GONE: (
        "the recorded main process is not running, so the record is stale; "
        "run agentic-ci stop to recreate the sandbox"
    ),
}

# How long the in-sandbox scan keeps killing before it gives up, and how long
# the host waits for the exec as a whole. A leftover can stop or kill the
# scan itself (same user), which then fails closed on the timeout.
_KILL_DEADLINE_SECONDS = 10
_PROCESS_EXEC_TIMEOUT_SECONDS = 60

# How long find_main_process() waits for the entrypoint to be spawned after
# ``sandbox create --detach`` returns, and how often it looks.
_MAIN_WAIT_SECONDS = 10
_MAIN_POLL_SECONDS = 1


@dataclass(frozen=True)
class MainProcess:
    """The sandbox's canonical main process (``sleep infinity`` from :func:`create`).

    ``start_time`` is field 22 of ``/proc/<pid>/stat`` (clock ticks after
    boot). Together with the PID it identifies the process even if the agent
    names another process ``sleep infinity`` or the PID is reused.
    """

    pid: int
    start_time: int

    def to_record(self) -> dict[str, int]:
        return {"pid": self.pid, "start_time": self.start_time}

    @classmethod
    def from_record(cls, record: object) -> MainProcess | None:
        """Read a :meth:`to_record` mapping, or return None if it is not one."""
        if not isinstance(record, dict):
            return None
        pid, start_time = record.get("pid"), record.get("start_time")
        if type(pid) is not int or type(start_time) is not int or pid <= 0 or start_time < 0:
            return None
        return cls(pid=pid, start_time=start_time)


def python_exec_args(script: str, args: Sequence[str]) -> list[str]:
    """The argv that runs *script* with the sandbox's python, as the sandbox user, no login shell.

    For in-sandbox helpers that manage the process themselves, such as the
    setup and validate step runner (``agentic_ci.backends.openshell.steps``).
    """
    return [*_INTERNAL_EXEC, _NO_LOGIN_SHELL, "--", *_SANDBOX_PYTHON, script, *args]


def _exec_python(label, script, args, timeout=_PROCESS_EXEC_TIMEOUT_SECONDS):
    """Run *script* with the sandbox's python as the sandbox user, with no login shell.

    Logs *label* in place of the script text. Returns the CompletedProcess;
    raises ``subprocess.TimeoutExpired`` after *timeout* seconds.
    """
    prefix = [*_INTERNAL_EXEC, _NO_LOGIN_SHELL, "--"]
    log.detail("exec", " ".join([*prefix, *_SANDBOX_PYTHON, f"<{label}>", *args]))
    return subprocess.run(
        python_exec_args(script, args),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def exec_python(label, script, args, timeout=_PROCESS_EXEC_TIMEOUT_SECONDS):
    """Run *script* with the sandbox image's ``/usr/bin/python3`` (see :func:`_exec_python`).

    For in-sandbox helpers outside this module, such as toolchain
    installation (``agentic_ci.backends.openshell.provision``).
    """
    return _exec_python(label, script, args, timeout=timeout)


def _process_script(args, what):
    """Run :data:`_PROCESS_SCRIPT` in the sandbox; return its exit status and stdout lines.

    Raises ``RuntimeError`` naming *what* and the failure class only when the
    exec times out; the output (which can hold process names) goes to the job
    log.
    """
    try:
        result = _exec_python("process scan", _PROCESS_SCRIPT, args)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Could not {what}: the in-sandbox process scan timed out ({type(exc).__name__})"
        ) from exc
    lines = (result.stdout or "").splitlines()
    for line in lines:
        log.detail("sandbox processes", line)
    _log_stderr(result)
    return result.returncode, lines


def _scan_failed(what, returncode):
    """The ``RuntimeError`` for a scan that exited with *returncode*: a class, no output."""
    reason = _SCAN_FAILURES.get(
        returncode, f"the in-sandbox process scan exited with status {returncode}"
    )
    return RuntimeError(f"Could not {what}: {reason}; see the job log")


def find_main_process() -> MainProcess:
    """Identify the sandbox's main process, right after :func:`create`.

    Call it before anything else runs in the sandbox: the main process is the
    only sandbox-user child of the supervisor, and it must be ``sleep
    infinity``. Waits up to :data:`_MAIN_WAIT_SECONDS` for it to appear.
    Raises ``RuntimeError`` when there is none, more than one, or it is
    something else.
    """
    what = "identify the sandbox's main process"
    deadline = time.monotonic() + _MAIN_WAIT_SECONDS
    while True:
        returncode, lines = _process_script(["main"], what)
        if returncode != _SCAN_NO_MAIN or time.monotonic() >= deadline:
            break
        time.sleep(_MAIN_POLL_SECONDS)
    if returncode != 0:
        raise _scan_failed(what, returncode)
    for line in lines:
        parts = line.split()
        if len(parts) == 3 and parts[0] == "MAIN" and parts[1].isdigit() and parts[2].isdigit():
            main = MainProcess(pid=int(parts[1]), start_time=int(parts[2]))
            log.info(f"Sandbox main process: pid {main.pid}")
            return main
    raise RuntimeError(f"Could not {what}: unusable scan output; see the job log")


def stop_leftover_processes(main: MainProcess, phase: str) -> None:
    """Kill every sandbox-user process except *main* before *phase* opens.

    Processes started by earlier execs (the agent, earlier setup or validate
    steps, and whatever they started, daemons included) are still running
    after their exec ends. The setup shim is not a boundary against them:
    once the setup or validate phase opens, any of them could run it. So
    every one of them is killed first; the main process (matched by PID and
    start time), the supervisor (root) and the killing exec itself survive.

    Raises ``RuntimeError`` (a class and a count, never a process name or
    command line) when a process is still alive afterwards, or when *main* is
    not running: the record is then stale, nothing is killed, and the sandbox
    must be recreated. The caller must not run the phase. Details go to the
    job log.
    """
    what = f"stop the processes left in the sandbox before the {phase} phase"
    returncode, lines = _process_script(
        ["kill", str(main.pid), str(main.start_time), str(_KILL_DEADLINE_SECONDS)], what
    )
    if returncode == _SCAN_SURVIVORS:
        left = next((line.split()[1] for line in lines if line.startswith("LEFT ")), "?")
        raise RuntimeError(
            f"Could not {what}: {left if left.isdigit() else 'some'} process(es) survived; "
            "see the job log"
        )
    if returncode != 0:
        raise _scan_failed(what, returncode)
    if "LEFT 0" not in lines:
        raise RuntimeError(f"Could not {what}: unusable scan output; see the job log")
    killed = sum(1 for line in lines if line.startswith("KILLED "))
    log.info(f"Stopped {killed} leftover sandbox process(es) before the {phase} phase")


# How long a switch waits for the supervisor to pick up an attach or detach.
# OpenShell's supervisor polls the gateway every 10 s, so a running sandbox
# keeps injecting a detached provider's key for up to about that long.
# ``openshell sandbox provider attach|detach --wait`` returns once the
# supervisor has installed the change (credentials, policy and the
# environment of new processes), and the probe that follows then confirms
# it at once; the probe stays as a bounded, fail-closed check.
_PROVIDER_WAIT_SECONDS = 30
_PROVIDER_POLL_SECONDS = 2
# A probe exec gets the time left before the deadline, but at least this.
_PROVIDER_PROBE_MIN_TIMEOUT_SECONDS = 5
# The --wait bound handed to openshell, and how much longer the command may
# take before it counts as a gateway that does not answer.
_PROVIDER_COMMAND_WAIT_SECONDS = _PROVIDER_WAIT_SECONDS
_PROVIDER_COMMAND_TIMEOUT_SECONDS = _PROVIDER_COMMAND_WAIT_SECONDS + 15
# A provider attach or detach right after another sandbox update (the phase's
# `policy set --wait`) can lose the gateway's optimistic concurrency check:
# "sandbox was modified by another operation. Please retry the command."
# Only that conflict is retried, after these delays (seconds).
_PROVIDER_CONFLICT_MARKER = "modified by another operation"
_PROVIDER_CONFLICT_DELAYS = (1.0, 3.0, 5.0)

# Prefix of the placeholder OpenShell puts in a provider credential's
# variable. Only the prefix is ever compared; the value is not printed.
_PLACEHOLDER_PREFIX = "openshell:resolve:env:"

# Prints ATTACHED when any of the variables named in its arguments holds a
# provider placeholder, else DETACHED, and nothing else.
_PROVIDER_ENV_SCRIPT = (
    "import os, sys; "
    "print('ATTACHED' if any(os.environ.get(name, '')"
    f".startswith({_PLACEHOLDER_PREFIX!r}) for name in sys.argv[1:]) else 'DETACHED')"
)


def _provider_command(action: str, phase: str) -> None:
    what = f"Could not {action} the credential provider for the {phase} phase"
    delays = iter(_PROVIDER_CONFLICT_DELAYS)
    while True:
        try:
            result = _run(
                [
                    "openshell",
                    "sandbox",
                    "provider",
                    action,
                    "--wait",
                    "--timeout",
                    str(_PROVIDER_COMMAND_WAIT_SECONDS),
                    SANDBOX_NAME,
                    PROVIDER_NAME,
                ],
                capture_output=True,
                text=True,
                timeout=_PROVIDER_COMMAND_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"{what}: openshell sandbox provider {action} timed out ({type(exc).__name__})"
            ) from exc
        if result.returncode == 0:
            return
        _log_stderr(result)
        delay = next(delays, None)
        if delay is None or _PROVIDER_CONFLICT_MARKER not in (result.stderr or ""):
            raise RuntimeError(
                f"{what}: openshell sandbox provider {action} exited with status "
                f"{result.returncode}; see the job log"
            )
        log.detail(
            f"openshell sandbox provider {action}",
            f"conflicted with another sandbox update; retrying in {delay:g}s",
        )
        time.sleep(delay)


def detach_provider(phase: str) -> None:
    """Detach the CI provider from the sandbox for a setup or validate *phase*.

    The rule OpenShell composes from a provider profile binds the API hosts
    to the agent binaries and is not part of ``policy get --base``, so
    parking the agent's rules cannot remove it: a step running an agent
    binary under the shim could still spend the credential. Detaching is the
    only lever. ``--wait`` returns once the supervisor has installed the
    change. Idempotent: detaching a detached provider succeeds at once.
    Follow it with :func:`wait_for_provider_env` before any step runs.
    """
    _provider_command("detach", phase)


def attach_provider(phase: str) -> None:
    """Attach the CI provider again, idempotently."""
    _provider_command("attach", phase)


def provider_env_state(
    env_vars: Sequence[str], timeout: float = _PROCESS_EXEC_TIMEOUT_SECONDS
) -> str | None:
    """Return ``ATTACHED`` or ``DETACHED`` as a fresh exec sees *env_vars*, or None.

    ``ATTACHED`` when any of *env_vars* holds a provider placeholder. None
    means the probe failed (a timeout, a refused exec, odd output) and says
    nothing about the provider.
    """
    names = _env_var_names(env_vars)
    try:
        result = _exec_python("provider probe", _PROVIDER_ENV_SCRIPT, names, timeout=timeout)
    except subprocess.TimeoutExpired:
        log.detail("provider probe", "timed out")
        return None
    if result.returncode != 0:
        _log_stderr(result)
        return None
    state = (result.stdout or "").strip()
    return state if state in ("ATTACHED", "DETACHED") else None


def _env_var_names(env_vars: Sequence[str]) -> list[str]:
    """*env_vars* as a list, refusing a bare string (which would probe each character)."""
    if isinstance(env_vars, str) or not env_vars:
        raise ValueError("env_vars must be a non-empty sequence of variable names")
    return list(env_vars)


def wait_for_provider_env(env_vars: Sequence[str], *, attached: bool, phase: str) -> None:
    """Wait until the supervisor has applied an attach or detach of the provider.

    A new exec gets the provider's variables from the supervisor's current
    provider snapshot, which OpenShell replaces together with the credential
    bindings the proxy injects from. So a fresh exec in which one of
    *env_vars* holds a provider placeholder proves the credential is injected
    again, and one in which none does proves the proxy no longer resolves any
    placeholder for it, including one issued before the detach. It proves
    nothing about the network rule composed from the provider profile: the
    supervisor reloads the policy right after the environment, in the same
    poll, and a ``policy set --wait`` issued after the detach confirms it
    (see ``OpenShellBackend._set_egress_phase``). The probe needs no network.

    A DETACHED result only counts when the probe has been seen to report
    ATTACHED for this sandbox: call it with ``attached=False`` only after an
    ``attached=True`` wait or an ATTACHED :func:`provider_env_state`.

    Polls for up to :data:`_PROVIDER_WAIT_SECONDS` in total, probe execs
    included, and raises ``RuntimeError`` when the state cannot be confirmed,
    so the caller does not run the phase.
    """
    names = _env_var_names(env_vars)
    want = "ATTACHED" if attached else "DETACHED"
    deadline = time.monotonic() + _PROVIDER_WAIT_SECONDS
    while True:
        left = max(_PROVIDER_PROBE_MIN_TIMEOUT_SECONDS, deadline - time.monotonic())
        if provider_env_state(names, timeout=left) == want:
            log.info(f"Credential provider {want.lower()} for the {phase} phase")
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(_PROVIDER_POLL_SECONDS)
    action = "resume" if attached else "stop"
    raise RuntimeError(
        f"Could not confirm that credential injection {action}s for the {phase} phase "
        f"within {_PROVIDER_WAIT_SECONDS}s; see the job log"
    )


def upload(local_path, timeout=None):
    """Upload a local path into the sandbox.

    With *timeout* (seconds), ``subprocess.TimeoutExpired`` is raised when the
    upload takes longer; without it the upload is not bounded.
    """
    kwargs = {} if timeout is None else {"timeout": timeout}
    _run(
        ["openshell", "sandbox", "upload", "--no-git-ignore", SANDBOX_NAME, local_path],
        check=True,
        **kwargs,
    )


def download(sandbox_path, local_dest):
    """Download a path from the sandbox to a local destination."""
    _run(
        ["openshell", "sandbox", "download", SANDBOX_NAME, sandbox_path, local_dest],
        check=True,
    )


def exec_cmd(cmd):
    """Run a command inside the sandbox. Returns the CompletedProcess."""
    return _run(
        ["openshell", "sandbox", "exec", "--name", SANDBOX_NAME, "--no-tty", "--"] + cmd,
        check=True,
    )


def exec_cmd_streaming(cmd):
    """Run a command inside the sandbox with stdout piped. Returns a Popen."""
    args = ["openshell", "sandbox", "exec", "--name", SANDBOX_NAME, "--no-tty", "--"] + cmd
    log.detail("exec", " ".join(args))
    return subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


# OpenShell v0.1.11 accepts a sandbox deletion and finishes the cleanup in
# the background ("cleanup is pending"), and until it completes the gateway
# refuses to delete a provider the sandbox still references ("provider
# '<id>' is attached to sandbox(es): ..."). Deletion therefore waits for
# the sandbox to disappear; the sandbox-recreation path in the backend
# deletes the provider right after, and stop() reports the sandbox deleted.
_DELETE_WAIT_SECONDS = 60.0
# The initial delete RPC awaits the compute driver, so it can hang the
# same way a poll can; bound it too. Generous, because the accept
# legitimately waits on containers stopping. A bound on the CLI call, not
# a stall verdict: on a timeout delete() falls through to the wait loop,
# which confirms whether the cleanup is progressing.
_DELETE_ACCEPT_TIMEOUT_SECONDS = 60.0
_DELETE_POLL_SECONDS = 1.0
# Each poll is bounded so a hung gateway cannot block the wait past its
# deadline.
_DELETE_POLL_TIMEOUT_SECONDS = 10.0
# What ``openshell sandbox get`` prints on stderr once the sandbox is gone:
# Error: code: 'Some requested entity was not found', message: "sandbox
# not found". Only that means the deletion finished; any other failure
# (a dead or hung gateway, a CLI error) keeps polling, so a transient
# error cannot read as a completed deletion and resurface the provider
# attachment race in the caller.
_SANDBOX_NOT_FOUND = b"sandbox not found"


def delete():
    """Delete the sandbox and wait for the gateway to finish the cleanup."""
    accept_timed_out = False
    try:
        _run(
            ["openshell", "sandbox", "delete", SANDBOX_NAME],
            check=True,
            timeout=_DELETE_ACCEPT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # A hung accept is not itself a stall: the gateway may have taken
        # the deletion anyway (a slow-but-healthy accept under load), or
        # the RPC never went through. The wait loop below is the single
        # stall oracle: if the record disappears, the deletion finished;
        # if it stays present, the wait ends with the same stall-family
        # RuntimeError the setup() recovery catches.
        accept_timed_out = True
    deadline = time.monotonic() + _DELETE_WAIT_SECONDS
    last = "the sandbox was still present"
    while True:
        try:
            result = _run(
                ["openshell", "sandbox", "get", SANDBOX_NAME],
                capture_output=True,
                timeout=_DELETE_POLL_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            last = "sandbox get timed out"
        else:
            if result.returncode != 0:
                if _SANDBOX_NOT_FOUND in result.stderr:
                    return
                stderr = result.stderr.decode("utf-8", "replace").strip()
                if stderr:
                    last = stderr.splitlines()[-1].strip()
                else:
                    last = f"exit status {result.returncode}"
            else:
                # A successful poll retires an earlier failure, so the
                # timeout names the state of the actual last poll.
                last = "the sandbox was still present"
        if time.monotonic() >= deadline:
            break
        time.sleep(_DELETE_POLL_SECONDS)
    # Naming a hung initial delete keeps the message's wall-clock story
    # honest: with it, delete() spent its accept bound before the wait.
    message = (
        f"sandbox {SANDBOX_NAME} deletion did not finish within "
        f"{_DELETE_WAIT_SECONDS:g}s; last poll: {last}"
    )
    if accept_timed_out:
        message += (
            f" (the initial delete command also did not return within"
            f" {_DELETE_ACCEPT_TIMEOUT_SECONDS:g}s)"
        )
    raise RuntimeError(message)


# The podman label the OpenShell podman compute driver applies to every
# container it runs for a sandbox (openshell-core driver_utils.rs); the
# sandbox id identifies its containers exactly.
_SANDBOX_ID_LABEL = "openshell.ai/sandbox-id"
# One bounded query against a limping gateway.
_RECLAIM_GET_TIMEOUT_SECONDS = 30.0
# rm -f stops containers first, so this bound covers a slow stop too.
_RECLAIM_PODMAN_TIMEOUT_SECONDS = 60.0
# A nonzero `podman ps` exit is transient until proven otherwise: retry it
# this many times in total, with a short wait between attempts, like
# delete()'s polls tolerate transient errors. A ps that hangs or a missing
# podman binary is not a blip and is never retried.
_RECLAIM_RETRY_ATTEMPTS = 3
_RECLAIM_RETRY_SECONDS = 2.0


def _decode(output) -> str:
    """Decode a captured subprocess stream (bytes or str) to text."""
    if output is None:
        return ""
    if isinstance(output, bytes):
        return output.decode("utf-8", "replace")
    return str(output)


def _podman_url_args() -> list[str]:
    """Return podman CLI args pinning the service socket the reclaim path talks to.

    The OpenShell podman compute driver resolves its connection with
    ``OPENSHELL_PODMAN_SOCKET`` first, then the XDG default rootless socket
    (``$XDG_RUNTIME_DIR/podman/podman.sock``, falling back to
    ``/run/user/<uid>``), all fixed when the gateway process started. The
    reclaim must query the store the running gateway's driver uses, so the
    socket is read from the gateway's own record (written by
    :func:`gateway.start`), never from the current environment: a user
    shell's ``CONTAINER_CONNECTION`` or a changed ``XDG_RUNTIME_DIR`` must
    not redirect the reclaim to another store, where the stalled sandbox's
    containers are invisible and their names could be reused. When the
    gateway state has no recorded socket, fail closed.

    The record mirrors the driver's selection: a set
    ``OPENSHELL_PODMAN_SOCKET`` is honored verbatim, and only the unset
    case probes candidates for responsiveness (the same probe the driver
    applies). The residual divergence is only the driver's podman-CLI
    fallback when no candidate responds, which no supported deployment
    produces.

    The path is percent-encoded in the URL: the compute driver dials the
    recorded path literally, while the podman CLI decodes URL escapes in
    ``--url``, so a raw path containing ``%xx`` would be dialed at the
    decoded path instead of the driver's socket.
    """
    sock = gateway.driver_socket()
    if sock is None:
        raise RuntimeError(
            "could not determine the podman store the gateway's compute driver uses;"
            " the gateway state has no recorded socket"
        )
    return ["--url", f"unix://{quote(sock, safe='/')}"]


def record() -> dict | None:
    """Return the *SANDBOX_NAME* sandbox record, or None when it is gone.

    One ``openshell sandbox get`` call, returning the parsed JSON object.
    The gateway still serves ``sandbox get`` while the record sits in phase
    Deleting, so the stalled-deletion recovery can read the id and the phase
    from it before the delete. Fail closed on any failure: the caller must
    not guess which containers belong to the stalled sandbox. The one
    exception is the not-found stderr signature: when the get reports
    ``sandbox not found`` the deletion finished after all (the wait deadline
    in :func:`delete` expired but the cleanup completed on its own), and
    there is no record to identify containers against, so None is returned.
    Every other failure raises the RuntimeError family.
    """
    try:
        result = _run(
            ["openshell", "sandbox", "get", SANDBOX_NAME, "-o", "json"],
            capture_output=True,
            timeout=_RECLAIM_GET_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as err:
        raise RuntimeError(
            f"could not read the OpenShell sandbox record for sandbox {SANDBOX_NAME}:"
            f" the get command timed out after {_RECLAIM_GET_TIMEOUT_SECONDS:g}s;"
            " refusing to guess which containers belong to it"
        ) from err
    except FileNotFoundError as err:
        raise RuntimeError(
            f"could not read the OpenShell sandbox record for sandbox {SANDBOX_NAME}:"
            " the openshell CLI is not installed or not on PATH;"
            " refusing to guess which containers belong to it"
        ) from err
    if result.returncode != 0:
        stderr = _decode(result.stderr)
        if _SANDBOX_NOT_FOUND.decode() in stderr:
            return None
        reason = stderr.strip() or f"exit status {result.returncode}"
        raise RuntimeError(
            f"could not read the OpenShell sandbox record for sandbox {SANDBOX_NAME}:"
            f" {reason}; refusing to guess which containers belong to it"
        )
    try:
        record_obj = json.loads(_decode(result.stdout))
    except json.JSONDecodeError as err:
        raise RuntimeError(
            f"could not read the OpenShell sandbox record for sandbox {SANDBOX_NAME}:"
            f" the get output is not valid JSON ({err});"
            " refusing to guess which containers belong to it"
        ) from err
    if not isinstance(record_obj, dict):
        raise RuntimeError(
            f"could not read the OpenShell sandbox record for sandbox {SANDBOX_NAME}:"
            " the get output is not a JSON object;"
            " refusing to guess which containers belong to it"
        )
    return record_obj


def record_id(record: dict | None) -> str | None:
    """Return the id of *record* when it is a non-empty string, else None.

    Lenient by contract: this serves the tolerant up-front read, where a
    missing or id-less record does not abort anything. The id is needed
    only to attribute containers before a stalled deletion is reclaimed, so
    a missing id means the reclaim fails closed at the stall, never an
    abort here. Callers that attribute leftovers must treat None as
    unconfirmable. The id is returned verbatim, without stripping.
    """
    if record is None:
        return None
    rid = record.get("id")
    if isinstance(rid, str) and rid.strip():
        return rid
    return None


def record_is_deleting(record: dict | None) -> bool:
    """Return True when *record* is a present record in phase Deleting.

    The phase literal belongs to this module, which owns the CLI record
    contract, so callers ask here instead of spelling it out themselves.
    """
    return record is not None and record.get("phase") == "Deleting"


def sandbox_id() -> str | None:
    """Return the id of the *SANDBOX_NAME* sandbox record, or None when it is gone.

    The id of the record :func:`record` reads; see there for the failure
    contract. A record without a non-empty id raises the RuntimeError family.
    """
    record_obj = record()
    if record_obj is None:
        return None
    record_id = record_obj.get("id")
    if not isinstance(record_id, str) or not record_id.strip():
        raise RuntimeError(
            f"could not read the OpenShell sandbox record for sandbox {SANDBOX_NAME}:"
            " the record has no non-empty id; refusing to guess which containers"
            " belong to it"
        )
    return record_id


def _podman_listing(args: list[str], *, what: str, cmd: str) -> subprocess.CompletedProcess:
    """Run a podman list command, returning the completed process on exit 0.

    A nonzero exit is treated as transient until proven otherwise: it is
    retried up to :data:`_RECLAIM_RETRY_ATTEMPTS` times with
    :data:`_RECLAIM_RETRY_SECONDS` between attempts, like delete()'s polls
    tolerate transient errors. Timeouts and a missing podman stay
    fail-fast: a hung command or a missing binary is not a blip. A
    persistent nonzero exit after the attempts raises ``RuntimeError``.
    *what* is the phrase the error messages attribute the failure to (for
    example ``the containers of sandbox ci (id abc)``); *cmd* names the
    command in the messages (for example ``podman ps``).
    """
    attempt = 1
    while True:
        try:
            result = _run(
                args,
                capture_output=True,
                timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as err:
            raise RuntimeError(
                f"could not list {what}: {cmd} timed out after {_RECLAIM_PODMAN_TIMEOUT_SECONDS:g}s"
            ) from err
        except FileNotFoundError as err:
            raise RuntimeError(
                f"could not list {what}: podman is not installed or not on PATH"
            ) from err
        if result.returncode == 0:
            return result
        reason = _decode(result.stderr).strip() or f"exit status {result.returncode}"
        if attempt >= _RECLAIM_RETRY_ATTEMPTS:
            raise RuntimeError(f"could not list {what}: {cmd} failed: {reason}")
        log.detail(
            f"{cmd} for sandbox {SANDBOX_NAME}",
            f"failed: {reason}; retrying in {_RECLAIM_RETRY_SECONDS:g}s"
            f" (attempt {attempt}/{_RECLAIM_RETRY_ATTEMPTS})",
        )
        time.sleep(_RECLAIM_RETRY_SECONDS)
        attempt += 1


def _tab_separated_rows(
    result: subprocess.CompletedProcess, *, what: str, cmd: str
) -> list[tuple[str, str]]:
    """Parse ``<id><tab><name>`` rows, raising ``RuntimeError`` on a malformed row."""
    rows = []
    for row in _decode(result.stdout).splitlines():
        if not row.strip():
            continue
        parts = row.split("\t")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            log.detail(
                f"{cmd} for sandbox {SANDBOX_NAME}", "printed a row that is not <id><tab><name>"
            )
            raise RuntimeError(f"could not list {what}: {cmd} printed a malformed row")
        rows.append((parts[0].strip(), parts[1].strip()))
    return rows


def _labeled_containers(record_id: str) -> list[tuple[str, str]]:
    """Return the (id, name) of every container carrying the sandbox id label.

    A nonzero ``podman ps`` exit is retried up to :data:`_RECLAIM_RETRY_ATTEMPTS`
    times with :data:`_RECLAIM_RETRY_SECONDS` between attempts, like delete()'s
    polls tolerate transient errors. Timeouts and a missing podman stay
    fail-fast: a hung ps or a missing binary is not a blip. A persistent
    nonzero exit after the attempts raises ``RuntimeError``.

    Rows are ``<id><tab><name>`` with ``--no-trunc`` keeping the id whole;
    the id is what the batched ``podman rm -f`` targets. A row that does not
    split into exactly two fields on the tab raises ``RuntimeError`` under
    the could-not-list message.
    """
    what = f"the containers of sandbox {SANDBOX_NAME} (id {record_id})"
    result = _podman_listing(
        [
            "podman",
            *_podman_url_args(),
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            f"label={_SANDBOX_ID_LABEL}={record_id}",
            "--format",
            "{{.ID}}\t{{.Names}}",
        ],
        what=what,
        cmd="podman ps",
    )
    return _tab_separated_rows(result, what=what, cmd="podman ps")


def _labeled_volumes(record_id: str) -> list[str]:
    """Return the name of every volume carrying the sandbox id label.

    The podman compute driver creates the sandbox's volumes with the
    ``openshell.ai/sandbox-id`` label (the workspace, channel and control
    volumes), so a label-filtered ``podman volume ls`` lists exactly the
    leftovers. One name per line; the same transient-failure retry and
    fail-closed contract as :func:`_labeled_containers` applies.
    """
    result = _podman_listing(
        [
            "podman",
            *_podman_url_args(),
            "volume",
            "ls",
            "--filter",
            f"label={_SANDBOX_ID_LABEL}={record_id}",
            "--format",
            "{{.Name}}",
        ],
        what=f"the volumes of sandbox {SANDBOX_NAME} (id {record_id})",
        cmd="podman volume ls",
    )
    return [line.strip() for line in _decode(result.stdout).splitlines() if line.strip()]


def _sandbox_secrets(record_id: str) -> list[tuple[str, str]]:
    """Return the (id, name) of every secret the podman driver named for the sandbox.

    The driver creates the per-sandbox secrets (the token, proxy-auth,
    resolver and TLS CA secrets) through the libpod secrets API **without**
    labels, and ``podman secret ls`` accepts only ``name`` and ``id``
    filters, so a label filter cannot select them. The secret names embed
    the sandbox id (``openshell-<kind>-<id>``), so the listing filters on a
    name regex anchored on the captured id, with the id quoted as a Go
    regexp literal; the id is what ``podman secret rm`` targets. The same
    transient-failure retry and fail-closed contract as
    :func:`_labeled_containers` applies. Rows are ``<id><tab><name>``; a
    row that does not split into exactly two fields on the tab raises
    ``RuntimeError`` under the could-not-list message.
    """
    what = f"the secrets of sandbox {SANDBOX_NAME} (id {record_id})"
    result = _podman_listing(
        [
            "podman",
            *_podman_url_args(),
            "secret",
            "ls",
            "--filter",
            f"name=^openshell-.*-\\Q{record_id}\\E$",
            "--format",
            "{{.ID}}\t{{.Name}}",
        ],
        what=what,
        cmd="podman secret ls",
    )
    return _tab_separated_rows(result, what=what, cmd="podman secret ls")


def _advisory_rm(cmd: str, args: list[str], *, what: str) -> None:
    """Run a batched ``rm`` that is advisory; the confirmation re-list is the oracle.

    An id can vanish between the listing and the removal, and ``rm`` errors
    on missing ids, which is not a cleanup failure. Any spawn-level failure
    (timeout, or an OSError like PermissionError, EAGAIN, ENOMEM or the
    missing podman binary) is advisory for the same reason; a nonzero exit
    is logged and tolerated. What remains is decided by the confirmation
    re-list, never by this call's outcome.
    """
    try:
        result = _run(
            args,
            capture_output=True,
            timeout=_RECLAIM_PODMAN_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError) as err:
        log.detail(
            cmd,
            f"{type(err).__name__}; the confirmation re-list decides",
        )
        return
    if result.returncode != 0:
        lines = _decode(result.stderr).strip().splitlines()
        tail = lines[-1].strip() if lines else f"exit status {result.returncode}"
        log.info(
            f"{cmd} of the stalled sandbox's {what} exited with"
            f" status {result.returncode}: {tail}; the confirmation re-list decides"
        )


def reclaim_stalled_containers(record_id: str) -> list[str]:
    """Stop and remove the stalled sandbox's containers, volumes and secrets.

    *record_id* is the id of the sandbox record, captured by the caller
    before the deletion was attempted. The capture happens up front because
    a concurrent process can recreate a sandbox under the same name at any
    time during the delete wait; resolving the record by name here would
    then kill the replacement's containers. A vanished record therefore
    cannot be discovered by this function: the containers carry the id as
    the ``openshell.ai/sandbox-id`` podman label, which identifies exactly
    what the stalled cleanup left behind, and a record that vanished on its
    own simply yields no labeled containers.

    Fail closed on any step: the caller must not create another sandbox
    over untracked leftovers. A cleanup that finished its containers but
    wedged on the record reclaims nothing and proceeds. The list holds the
    removed containers' names; [] means the stalled sandbox left no
    containers behind.

    The reclaim also removes the id's volumes and secrets, not just its
    containers: the driver's volumes carry the same
    ``openshell.ai/sandbox-id`` label and its per-sandbox secrets embed
    the id in their names, so they are selected by the same captured id.
    Volumes and secrets are named by the old sandbox's unique id, so they
    cannot collide with the new sandbox, but they are removed anyway so
    nothing lingers. Removed volumes and secrets are logged, not returned:
    the return value is the container names, kept stable for the callers.

    The removal targets container and secret ids, not names: a name freed
    by a removed resource can be reused by a foreign resource that does not
    carry the label, and the confirmation re-list (which filters by label,
    or by the id-anchored name pattern for secrets) cannot catch that. The
    podman-assigned id identifies the resource exactly. Names are kept for
    the log lines, the return value and the survivors message.

    The confirmation re-list is the single fail-closed oracle, mirroring
    delete()'s wait loop: the batched ``rm`` is advisory, not fatal (an
    id can vanish between the listing and the rm, and ``podman rm``
    errors on missing ids, which is not a cleanup failure), and it is the
    re-list that decides whether anything is left. A surviving volume or
    secret raises the same RuntimeError family as a surviving container,
    so every caller's preserve/raise handling applies unchanged.
    """
    containers = _labeled_containers(record_id)
    names = [name for _, name in containers]
    if containers:
        # Ids, not names: a freed name can be reused by a foreign
        # container without the label, which the confirmation
        # re-list cannot catch.
        _advisory_rm(
            "podman rm -f",
            ["podman", *_podman_url_args(), "rm", "-f", *[cid for cid, _ in containers]],
            what="containers",
        )
    remaining = _labeled_containers(record_id)
    if remaining:
        raise RuntimeError(
            f"could not reclaim the stalled sandbox's containers:"
            f" still present after removal: {', '.join(name for _, name in remaining)}"
        )
    volumes = _labeled_volumes(record_id)
    if volumes:
        # Volume names, not container ids: `podman volume rm` takes names.
        _advisory_rm(
            "podman volume rm",
            ["podman", *_podman_url_args(), "volume", "rm", *volumes],
            what="volumes",
        )
    remaining_volumes = _labeled_volumes(record_id)
    if remaining_volumes:
        raise RuntimeError(
            f"could not reclaim the stalled sandbox's volumes:"
            f" still present after removal: {', '.join(remaining_volumes)}"
        )
    if volumes:
        log.info(
            f"Stopped and removed the stalled sandbox's volumes by label: {', '.join(volumes)}"
        )
    secrets = _sandbox_secrets(record_id)
    if secrets:
        # Ids, not names: a freed secret name can be reused by a foreign
        # secret without the id-anchored name pattern, which the
        # confirmation re-list cannot catch.
        _advisory_rm(
            "podman secret rm",
            ["podman", *_podman_url_args(), "secret", "rm", *[sid for sid, _ in secrets]],
            what="secrets",
        )
    remaining_secrets = _sandbox_secrets(record_id)
    if remaining_secrets:
        raise RuntimeError(
            f"could not reclaim the stalled sandbox's secrets:"
            f" still present after removal: {', '.join(name for _, name in remaining_secrets)}"
        )
    if secrets:
        log.info(
            f"Stopped and removed the stalled sandbox's secrets:"
            f" {', '.join(name for _, name in secrets)}"
        )
    return names
