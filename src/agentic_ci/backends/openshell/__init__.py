"""OpenShell sandbox backend for agentic-ci."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from agentic_ci import log, toolchains
from agentic_ci.backend import Backend
from agentic_ci.backends.openshell import environment, gateway, provider, sandbox, steps
from agentic_ci.backends.openshell.policy import phase_endpoints
from agentic_ci.backends.openshell.provision import OpenShellInstaller
from agentic_ci.fsutil import loggable, unlink_parts
from agentic_ci.harness import AGENT_EFFORT_ENV_VAR
from agentic_ci.redact import secret_values
from agentic_ci.sandbox_profile import profile_hash

if TYPE_CHECKING:
    from agentic_ci.harness import Harness
    from agentic_ci.sandbox_profile import SandboxProfile

# GCP access tokens minted by the OpenShell gateway live for 3600s. The
# gateway's refresh worker is supposed to rotate them ahead of expiry, but
# around the hourly boundary a transient mint failure (retried only every 60s)
# can let the token lapse, producing a burst of 401s that exhausts the agent's
# retry budget and kills the run mid-way (see NVIDIA/OpenShell PR #1763).
#
# Force a rotation well inside the token lifetime so a freshly minted token is
# always present, tolerating a couple of failed rotations without draining the
# token's remaining life.
_TOKEN_KEEPALIVE_INTERVAL = 1200  # rotate every 20 min

# Phase-offset the first rotation by 10 min so the 20-min cadence lands at
# 10/30/50/70/... min, never coinciding with the ~hourly expiry boundary that
# the gateway refresh worker and the agent's client token cache already act on.
# Rotating on top of that natural re-fetch correlated with extra transient
# errors; offsetting avoids the collision.
_TOKEN_KEEPALIVE_OFFSET = 600  # 10 min


def _token_keepalive(stop: threading.Event) -> None:
    """Force-rotate the gateway's GCP access token on a phase-offset 20-min
    cadence until *stop* is set. Failures are logged but never raised."""
    if stop.wait(_TOKEN_KEEPALIVE_OFFSET):
        return
    while True:
        try:
            provider.rotate_token()
        except subprocess.CalledProcessError as exc:
            print(
                f"  [token-keepalive] rotate failed (rc={exc.returncode}): "
                f"{exc.stderr.strip() if exc.stderr else ''}",
                flush=True,
            )
        if stop.wait(_TOKEN_KEEPALIVE_INTERVAL):
            return


# Claude Code's API retry budget (the "Retry N/10" counter in the stream).
# The default is 10, but a Vertex token-rotation lapse can produce a burst of
# retryable "unknown" errors that, on stock 60-min token intervals, exhausted
# all 10 retries and killed the run. The 20-min token keepalive shortens those
# windows; this widens the budget so even an unlucky long lapse recovers.
# Belt-and-suspenders with the keepalive above. Overridable via env var.
_DEFAULT_MAX_RETRIES = "20"

_OPENSHELL_HOST = "host.openshell.internal"
_OPENAI_CREDENTIAL_ENV_VARS = frozenset({"OPENAI_API_KEY"})
_OPENSHELL_STATE_ENV = "AGENTIC_CI_OPENSHELL_STATE"
_DEFAULT_OPENSHELL_STATE = Path.home() / ".config" / "agentic-ci" / "openshell-sandbox.json"


def _openshell_state_path() -> Path:
    return Path(os.environ.get(_OPENSHELL_STATE_ENV, _DEFAULT_OPENSHELL_STATE))


def _load_sandbox_identity() -> dict | None:
    try:
        data = json.loads(_openshell_state_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _save_sandbox_identity(identity: dict) -> None:
    state_path = _openshell_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(identity, sort_keys=True) + "\n", encoding="utf-8")


def _clear_sandbox_identity() -> None:
    try:
        _openshell_state_path().unlink()
    except FileNotFoundError:
        pass


def _pending_reclaim_path() -> Path:
    # Derived from the full configured identity filename (not a fixed
    # sibling name) so the sidecar can never BE the identity file: a
    # configured AGENTIC_CI_OPENSHELL_STATE ending in pending-reclaim.json
    # would otherwise be clobbered by the save and deleted by the clear,
    # and two distinct identity files in one directory would share a
    # single pending state. A basename that would exceed the filesystem's
    # 255-byte NAME_MAX falls back to a bounded hash-derived name, so a
    # pathological configured path cannot make every save and clear fail
    # (an ENAMETOOLONG unlink reads as a failed clear and would keep the
    # gateway up on every plain stop).
    state = _openshell_state_path()
    name = f"{state.name}.pending-reclaim.json"
    # os.fsencode: the configured path may carry non-UTF-8 bytes (Linux
    # env vars decode with surrogateescape), where a plain .encode()
    # raises and kills backend construction.
    if len(os.fsencode(name)) > 255:
        digest = hashlib.sha256(os.fsencode(state.name)).hexdigest()[:16]
        name = f"pr-{digest}.pending-reclaim.json"
    return state.with_name(name)


def _load_pending_reclaim() -> dict | None:
    try:
        data = json.loads(_pending_reclaim_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    # The sidecar is written only by _save_pending_reclaim; anything else
    # (a corrupt file, or the identity state itself when
    # AGENTIC_CI_OPENSHELL_STATE points at pending-reclaim.json) is absent,
    # never a spurious preserve. A record without the containers_confirmed
    # flag is tolerated and defaults to False: the containers are
    # unconfirmed unless a cleanup was confirmed.
    if not isinstance(data, dict):
        return None
    if set(data) == {"sandbox_id"}:
        data = {**data, "containers_confirmed": False}
    if set(data) != {"sandbox_id", "containers_confirmed"}:
        return None
    if data["sandbox_id"] is not None and not isinstance(data["sandbox_id"], str):
        return None
    if not isinstance(data["containers_confirmed"], bool):
        return None
    return data


def _save_pending_reclaim(record_id: str | None, containers_confirmed: bool = False) -> None:
    # Best effort by design: the call sites run inside stop()'s stall
    # handlers, where an escaping OSError would mask the agent's exit code
    # and skip the reclaim. The in-memory flag is the working state for
    # this process; the sidecar only extends it to later invocations, so
    # a failed write is logged and survived. containers_confirmed defaults
    # to False: the containers are unconfirmed unless a confirmed cleanup
    # is being recorded (only the gateway lingers then).
    path = _pending_reclaim_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write through a temp file in the same directory: a failed write
        # must not destroy a previously valid record (write_text truncates
        # before writing, and ENOSPC would leave it empty - reading as
        # absent and silently disabling preserve mode).
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="pending-reclaim.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"sandbox_id": record_id, "containers_confirmed": containers_confirmed}
                    )
                    + "\n"
                )
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as err:
        log.info(f"WARNING: the pending-reclaim state could not be saved: {err}")


def _clear_pending_reclaim() -> bool:
    # Best effort like the save: the clear runs inside stop()'s stall
    # handlers (the reclaim-success path is reached exactly when the save
    # failed but the reclaim succeeded), where an escaping OSError would
    # mask the agent's exit code. Any unlink error (a directory at the
    # path, EACCES) is logged and survived: the in-memory flag is cleared
    # either way. The on-disk result is reported so callers can keep the
    # teardown from stranding the obligation: a fresh invocation loads the
    # stale sidecar and its settlement would abort forever through the
    # socket record and the podman service the teardown drops.
    # Returns True when the unlink succeeded or nothing existed, False
    # when the sidecar could not be removed.
    try:
        _pending_reclaim_path().unlink()
    except FileNotFoundError:
        return True
    except OSError as err:
        log.info(f"WARNING: the pending-reclaim state could not be cleared: {err}")
        return False
    return True


# The pending-reclaim sidecar exists exactly while a stopped run left
# unconfirmed containers behind, or while a confirmed cleanup's gateway
# lingers. Every backend instance (a new CLI invocation included) must
# honor it until a reclaim, a confirmed deletion or a not-found record
# confirms the leftovers are gone; the confirmation points clear it.
# The containers_confirmed flag distinguishes the two: False (the default)
# means the containers are unconfirmed and the pending id names them;
# True means the cleanup is done and only the gateway lingers.


def _sandbox_identity(
    harness_name: str,
    image: str | None,
    auth_mode: str,
    credential: str | None = None,
    profile: SandboxProfile | None = None,
) -> dict:
    """Describe a sandbox so ``setup()`` can tell whether an existing one fits.

    The key fingerprint and the profile hash are recorded only when set, so
    without them the identity (and the file it is saved to) is unchanged. A
    rotated key or a changed profile recreates the sandbox instead of reusing
    a stale placeholder or old egress.
    """
    identity = {"auth_mode": auth_mode, "harness": harness_name, "image": image}
    if credential is not None:
        # Fingerprint of a key the agent gets only through the provider. A
        # rotated key must recreate the sandbox: updating the provider alone
        # reaches a running sandbox only after a delay, and a placeholder
        # issued before the update keeps resolving to the old key.
        identity["credential"] = credential
    if profile is not None:
        identity["profile_hash"] = profile_hash(profile)
    return identity


# Key of the sandbox's main process (sandbox.MainProcess.to_record()) in the
# saved identity. Recorded only for a profile sandbox, which is the only kind
# whose phase switches kill leftover processes. It describes the sandbox
# rather than what it was asked for, so it is left out of identity matching.
_MAIN_PROCESS_KEY = "main_process"

# Key of the host's record of the toolchains provisioned in the sandbox
# (target directory to archive sha256) in the saved identity. Recorded only
# for a profile with toolchains. A reused sandbox skips a toolchain only when
# this record and the in-sandbox marker agree (see provision.py): the marker
# alone lives in a directory the agent can write. Like the main process, it
# describes the sandbox and is left out of identity matching.
_TOOLCHAINS_KEY = "toolchains"

# Key of the setup step records (StepRecord.to_dict()) in the saved identity.
# Recorded only for a profile with setup steps, which run when the sandbox is
# created; a reused sandbox reports them again (in ENVIRONMENT.md and
# _run/sandbox-setup.json) instead of running the steps a second time.
_SETUP_KEY = "setup"

_DESCRIPTIVE_KEYS = frozenset({_MAIN_PROCESS_KEY, _TOOLCHAINS_KEY, _SETUP_KEY})


def _identity_fields(identity: dict) -> dict:
    """*identity* without what it records about the sandbox, for matching."""
    return {k: v for k, v in identity.items() if k not in _DESCRIPTIVE_KEYS}


def _saved_setup_records(identity: dict | None) -> tuple[steps.StepRecord, ...]:
    """The setup step records of the saved identity; entries that do not parse are dropped."""
    records = (identity or {}).get(_SETUP_KEY)
    if not isinstance(records, list):
        return ()
    parsed = (steps.StepRecord.from_dict(record) for record in records)
    return tuple(record for record in parsed if record is not None)


# Removes a workdir-relative path in the sandbox without a shell: exec_cmd
# runs a login shell that sources the agent-writable profile and resolves
# commands through the agent-writable PATH, so a planted profile could make
# an rm "succeed" without removing anything (see sandbox.py's own note on
# forged exec output). The script unlinks relative to a descriptor and
# prints CLEARED only when the path is gone.
_CLEAR_FILE_SCRIPT = """
import os
import sys

base, rel = sys.argv[1], sys.argv[2]
parts = [part for part in rel.split("/") if part and part != "."]
o_path = getattr(os, "O_PATH", os.O_RDONLY)
try:
    if ".." in parts:
        raise OSError("traversal")
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, o_path | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        try:
            os.unlink(parts[-1], dir_fd=fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(fd)
    print("CLEARED")
except FileNotFoundError:
    # A missing parent means nothing can exist below it: the file is gone.
    print("CLEARED")
except OSError:
    print("UNCLEARABLE")
"""

# Run records the host writes into the run directory. run() writes them again
# after the workdir download, which brings the sandbox's copy of _run back.
_SETUP_RECORD = "sandbox-setup.json"
_VALIDATION_RECORD = "sandbox-validation.json"
_DISCARD_RECORD = "sandbox-discard.json"
_TOOLCHAIN_RECORD = "toolchains.json"
_RUN_RECORDS = (_SETUP_RECORD, _VALIDATION_RECORD, _DISCARD_RECORD, _TOOLCHAIN_RECORD)
# The driver-orphan note shared by the stalled-deletion recovery in setup()
# and by stop()'s handler, so the two copies cannot drift: the gateway-spawned
# compute-driver subprocess handling the cleanup may be orphaned; look for the
# spawned driver process as well as podman ps. The recovery path reclaims the
# stalled sandbox's containers before restarting the gateway (see
# sandbox.reclaim_stalled_containers); stop() attempts the same reclaim on a
# best-effort basis, logging a failure and never re-raising.
_STALLED_DELETE_NOTE = (
    "  The OpenShell compute-driver subprocess the gateway spawned to"
    " clean up the sandbox may be orphaned; check podman ps."
)

# The variable an env script line exports.
_EXPORT_RE = re.compile(r"\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=")


def _json_writer(records: tuple) -> Callable[[Path], None]:
    """A writer of *records* (each with ``to_dict()``) as a JSON list, for a run record."""
    data = [record.to_dict() for record in records]
    return lambda path: steps.write_json(path, data)


def _toolchain_records(identity: dict | None) -> dict[str, str]:
    """The valid entries of the saved toolchain record (target to sha256)."""
    records = (identity or {}).get(_TOOLCHAINS_KEY)
    if not isinstance(records, dict):
        return {}
    prefix = toolchains.SANDBOX_TOOLCHAIN_ROOT + "/"
    return {
        target: sha256
        for target, sha256 in records.items()
        if isinstance(target, str)
        and target.startswith(prefix)
        and isinstance(sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", sha256)
    }


class OpenShellBackend(Backend):
    """Runs an AI agent inside an OpenShell sandbox.

    OpenShell provides security-focused sandboxing with network policy
    enforcement, filesystem isolation, and Landlock-based access control.
    Authentication is handled through an OpenShell provider created from
    one of agentic-ci's provider profiles (Vertex AI, Anthropic or OpenAI;
    none for a Claude subscription OAuth token). The gateway holds the real
    credential and injects a placeholder into the sandbox; the supervisor
    proxy swaps it for the real value on requests to the profile's
    endpoints from the agent binaries.

    Unlike PodmanBackend, which bind-mounts the workdir so changes are
    visible immediately on the host, OpenShellBackend copies the workdir
    into the sandbox on setup() and copies it back after run() completes.
    Only changes inside the workdir are reflected back to the host; files
    written elsewhere in the sandbox (e.g. /tmp) are not retrieved. The
    host's git control files (``.git/config``, hooks, ``info/``) are restored
    after the download, so the agent's git config never runs on the host.

    ``sandbox_profile`` (see :mod:`agentic_ci.sandbox_profile`) is stored on
    the backend. Its ``resources`` size the sandbox wherever the caller did
    not pass ``memory``, ``cpu`` or ``gpu`` explicitly, and its ``egress``
    presets open for the agent when the sandbox is created (the repo's
    ``.agentic-ci/openshell-policy.yml`` is then ignored).
    Its ``toolchains`` are provisioned after the workdir upload (see
    :meth:`_provision_toolchains`): the host downloads and verifies each
    archive and the sandbox extracts it under ``/sandbox/.local/toolchains``;
    :attr:`toolchain_env` then holds the variables the env script exports.
    :meth:`_set_egress_phase` switches the egress of the setup shim between
    the ``setup``, ``validate`` and ``agent`` phases. The shim is an extra
    layer, not isolation (see :data:`sandbox.SANDBOX_SETUP_SHIM`), so each
    switch also kills the processes earlier execs left running and, for the
    setup and validate phases, detaches the credential provider.

    Its ``setup`` steps run in the sandbox under the setup phase when the
    sandbox is created (:meth:`_run_setup_phase`), and
    ``/sandbox/.agentic-ci/ENVIRONMENT.md`` tells the agent what it has
    (:meth:`_write_environment`). After the agent, :meth:`run` deletes the
    harness credential files, runs the ``validate`` commands under the
    validate phase, moves the ``discard_before_download`` paths out of the
    workdir (the next run moves them back) and only then downloads the
    workdir. The host writes the results to
    ``<run_dir>/sandbox-setup.json``, ``sandbox-validation.json`` and
    ``sandbox-discard.json`` and writes them again after the download, so
    the agent cannot forge them.
    """

    collector_bind_address = "0.0.0.0"
    _ENV_SCRIPT = "/tmp/.agentic-ci-env.sh"

    def __init__(
        self,
        workdir=".",
        image=None,
        policy=None,
        extra_env=None,
        approval_mode=None,
        memory=None,
        cpu=None,
        gpu=None,
        *,
        harness: Harness,
        sandbox_profile: SandboxProfile | None = None,
        allow_host_setup: bool = False,
    ):
        super().__init__(
            workdir=workdir, image=image, harness=harness, allow_host_setup=allow_host_setup
        )
        self.policy_path = policy
        self._extra_env = extra_env or {}
        self.approval_mode = approval_mode
        self.memory = memory
        self.cpu = cpu
        self.gpu = gpu
        self.sandbox_profile = sandbox_profile
        # Set by _provision_toolchains(); empty until then and without toolchains.
        self.toolchain_env = toolchains.ToolchainEnv()
        self.toolchain_results: tuple[toolchains.ToolchainResult, ...] = ()
        self._toolchain_records: dict[str, str] = {}
        # Set by setup() for a profile with setup steps (run now, or saved
        # when a reused sandbox was created), and by each run() for a profile
        # with validate commands or skips and discard paths; run() starts
        # with none, so a run never reports an earlier run's results.
        self.setup_records: tuple[steps.StepRecord, ...] = ()
        self.validation_records: tuple[steps.StepRecord, ...] = ()
        self.discard_records: tuple[steps.DiscardRecord, ...] = ()
        # Whether validation ran in the current run() (not for a classifier
        # run); only then is sandbox-validation.json written.
        self._validation_ran = False
        # Set when the sandbox left the agent phase and has not been switched
        # back successfully; run() switches it before anything else then.
        self._agent_phase_pending = False
        # Once a strict stop() could not confirm the reclaim, the wedged
        # gateway is the only surviving attribution of the leftovers (the
        # identity file stores no sandbox id), so later stop() runs keep it
        # running until a reclaim confirms the leftovers are gone. The
        # success paths of stop() (a reclaim that reports, a confirmed
        # not-found record, a clean delete, "No sandbox to stop") clear it.
        # The preserve is durable across CLI invocations: a pending-reclaim
        # sidecar next to the saved identity records it, and this backend
        # starts with the flag set when one exists. The loaded sandbox id
        # is kept for the confirmation flow to re-capture; the record read
        # is authoritative. containers_confirmed records whether the
        # containers were confirmed gone (only the gateway lingers); False
        # marks an outstanding, unattributed cleanup.
        pending = _load_pending_reclaim()
        self._gateway_preserved_for_reclaim = pending is not None
        pending_id = pending.get("sandbox_id") if pending else None
        self._pending_reclaim_id: str | None = pending_id if isinstance(pending_id, str) else None
        self._pending_reclaim_confirmed: bool = (
            bool(pending.get("containers_confirmed")) if pending else False
        )
        # Whether this run's stop() flow confirmed the cleanup (set in stop()).
        self._cleanup_confirmed_this_run: bool = False
        # Set when a pending-reclaim sidecar could not be removed from
        # disk (a failed unlink, e.g. EACCES or a directory at the path)
        # while the in-memory obligation was discharged: a fresh invocation
        # then loads the stale sidecar and its settlement aborts through
        # the socket record the teardown would drop. The teardown is
        # skipped while this is set (the socket record and the podman
        # service survive for the retry).
        self._pending_clear_failed: bool = False
        # Loaded from the saved identity on first use when this backend did
        # not create the sandbox itself.
        self._main_process: sandbox.MainProcess | None = None
        self._explicit_resources = {
            name: value for name, value in (("memory", memory), ("cpu", cpu), ("gpu", gpu)) if value
        }
        self._apply_profile_resources()

    def _apply_profile_resources(self):
        """Fill ``memory``, ``cpu`` and ``gpu`` from the sandbox profile.

        Explicit constructor values win. Logs once where each value came from.
        A value is "set" by the same truthiness test ``sandbox.create`` uses,
        so an explicit ``""`` or ``0`` does not hide the profile's value and
        the log names only limits that are actually applied.
        """
        profile = self.sandbox_profile
        if profile is None or profile.resources is None:
            return
        sources = []
        for name in ("memory", "cpu", "gpu"):
            explicit = getattr(self, name)
            from_profile = getattr(profile.resources, name)
            if explicit:
                sources.append(f"{name}={explicit} (explicit)")
            elif from_profile:
                setattr(self, name, from_profile)
                sources.append(f"{name}={from_profile} (sandbox profile)")
        if sources:
            log.info(f"Sandbox resources: {', '.join(sources)}")

    def _save_pending_reclaim_state(
        self, record_id: str | None, *, containers_confirmed: bool = False
    ) -> None:
        """Persist *record_id* as the pending reclaim; keep a known id over a null.

        Writes both the sidecar and the in-memory id and confirmation
        state, so a later confirmation in this process and the next CLI
        invocation honor the same obligation. The save is tolerant like
        the module-level helper (a failed write is logged and survived,
        the in-memory id is recorded either way). A known outstanding id
        is never overwritten: a None *record_id* (a failed read is not
        evidence the old id is wrong) or a *different* one (a replacement
        record under the same name must not clear the outstanding
        obligation; the newer id is re-captured from its record while it
        exists, and the confirmation reclaims this one) both keep the
        existing id - and its confirmation state, since the kept id's
        containers may still be unconfirmed even when the passed
        *containers_confirmed* says otherwise. *containers_confirmed*
        defaults to False: the containers are unconfirmed unless a
        confirmed cleanup is being recorded.
        """
        if isinstance(self._pending_reclaim_id, str) and record_id != self._pending_reclaim_id:
            # A failed read is not evidence the old id is wrong, and neither
            # is a replacement record under the same name; keep it, with the
            # kept id's own confirmation state.
            record_id = self._pending_reclaim_id
            containers_confirmed = self._pending_reclaim_confirmed
        _save_pending_reclaim(record_id, containers_confirmed)
        self._pending_reclaim_id = record_id
        self._pending_reclaim_confirmed = containers_confirmed

    def _clear_pending_reclaim_state(self) -> None:
        """Clear the pending-reclaim state (sidecar, in-memory id and confirmation state).

        The on-disk unlink outcome is captured in ``_pending_clear_failed``:
        on failure the flag is set (on success it is cleared), so the
        teardown can be kept from stranding a stale sidecar on disk.
        The in-memory id and confirmation state are reset either way.
        """
        self._pending_clear_failed = not _clear_pending_reclaim()
        self._pending_reclaim_id = None
        self._pending_reclaim_confirmed = False

    def _confirm_pending_reclaim_before_clear(
        self,
        confirmed_id: str | None,
        *,
        strict_reclaim: bool,
        settlement_only: bool = False,
        just_reclaimed: str | None = None,
    ) -> bool:
        """Confirm the pending-reclaim id's containers before the pending state is cleared.

        The pending id is an outstanding obligation an earlier strict
        stop recorded. *just_reclaimed* names an id whose resources the
        calling flow just reclaimed (all of them, confirmed), so it is
        not reclaimed again. A confirmation flow that confirmed a *different*
        sandbox (a replacement record under the same name) must not
        clear it, so the containers of the pending id are reclaimed as
        well. Returns True when the pending state may be cleared: no
        obligation is recorded at all (no sidecar at load time, none
        saved in this process), the obligation's resources are already
        confirmed gone (containers_confirmed is set: the cleanup is done
        and only the gateway lingers), or its containers, volumes and
        secrets are confirmed gone by the reclaim. On failure the pending
        state is preserved exactly like the
        record-gone confirmation path (flag and sidecar kept, the caller
        keeps the gateway), and a strict run raises. An unconfirmed
        obligation recorded without an id is unresolvable on the dead
        gateway (*settlement_only*): it is never cleared - the stalled
        containers cannot be attributed, so manual podman cleanup is
        needed - and is preserved with the same guidance logged (raised
        under strict). On the live gateway a null-id obligation is
        discharged by this run's own confirmation: the record the
        preserved gateway served was the single stalled sandbox, and its
        confirmed deletion (or confirmed absence) proves the containers
        went with it.
        """
        if (
            not self._gateway_preserved_for_reclaim
            and self._pending_reclaim_id is None
            and not self._pending_reclaim_confirmed
        ):
            # No obligation was recorded at all (the sidecar is absent):
            # proceed as a confirmed stop.
            return True
        if self._pending_reclaim_confirmed:
            # The cleanup is already confirmed done; only the gateway
            # lingers. The containers need no reclaim and no podman
            # service, so the pending state may be cleared.
            return True
        pending_id = self._pending_reclaim_id
        if pending_id is None and not settlement_only and confirmed_id is None:
            # On the live gateway this run's own confirmation just proved
            # the (single) stalled sandbox gone - its record was read and
            # confirmed absent - so the obligation is discharged: the
            # recovery model is one 'ci' sandbox, and the record the
            # preserved gateway served was that sandbox. No id exists to
            # reclaim by (the record was already gone), so nothing more
            # can be confirmed - but the pinned driver's own volume and
            # secret removal is warn-only, so the operator should know
            # leftovers may linger with no attribution to reclaim them
            # by. Only the dead-gateway settlement lacks the attribution
            # to say this, and it never clears a null-id obligation.
            # The notice is best effort: a stdout write failure (a closed
            # pipe raises BrokenPipeError) must not prevent the pending
            # marker from being cleared - stranding the {null, false}
            # sidecar wedges every later run on the unresolvable path.
            try:
                recorded_socket = gateway.driver_socket()
            except (OSError, UnicodeDecodeError):
                recorded_socket = None
            if recorded_socket:
                # The default socket's service is killed by this very
                # teardown, so its commands must not pin it (plain podman
                # reads the same rootless store with no service needed).
                # A custom override's service is operator-managed and
                # survives, so its commands pin the recorded socket -
                # percent-encoded, because the podman CLI decodes URL
                # escapes in --url (the reclaim path encodes for exactly
                # this reason).
                xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
                default_socket = f"{xdg}/podman/podman.sock"
                if recorded_socket == default_socket:
                    # --remote=false bypasses the operator's ambient
                    # CONTAINER_HOST/CONTAINER_CONNECTION (which a bare
                    # podman follows, sending the listing to another store
                    # that answers empty); plain podman stays local with
                    # the env vars unset.
                    podman_ls = "podman --remote=false"
                else:
                    podman_ls = f"podman --url unix://{quote(recorded_socket, safe='/')}"
                volume_hint = (
                    f"{podman_ls} volume ls --filter label={sandbox._SANDBOX_ID_LABEL}"
                    " (the label every driver volume carries)"
                )
                secret_hint = f"{podman_ls} secret ls" + (" (openshell-<kind>-<id> names)")
            else:
                volume_hint = (
                    f"podman volume ls --filter label={sandbox._SANDBOX_ID_LABEL}"
                    " (the label every driver volume carries; the recorded socket is"
                    " unavailable, so pin the store the gateway used by hand)"
                )
                secret_hint = (
                    "podman secret ls (openshell-<kind>-<id> names; the recorded"
                    " socket is unavailable, so pin the store the gateway used by"
                    " hand)"
                )
            try:
                log.info(
                    "  The stalled sandbox's record is gone, so its obligation"
                    " is discharged with no id to reclaim by; its volumes or"
                    f" secrets may still linger (the driver removes them warn-only)"
                    f" - check {volume_hint} and {secret_hint}."
                )
            except OSError:
                pass
            return True
        if pending_id is None and not settlement_only:
            # A null-id obligation with a recovered id: the retry's own
            # record read succeeded where the first stall's failed, so the
            # recovered id IS the stalled sandbox's. A successful delete
            # proves the record and containers gone, but the pinned
            # driver's volume/secret removal is warn-only - so the full
            # reclaim runs by the recovered id, fail-closed like the
            # pending-id path below. Persist the recovered id BEFORE the
            # reclaim: the handlers below catch only RuntimeError and
            # OSError, so an interrupt (BaseException) during the call
            # must not lose it - the next stop then reclaims by the
            # recorded id through the pinned-id path instead of
            # discharging a null-id marker it cannot attribute.
            self._save_pending_reclaim_state(confirmed_id, containers_confirmed=False)
            pending_id = confirmed_id
        if pending_id is None:
            # Unresolvable: the stall was recorded without an id, so
            # there is no attribution to reclaim by and an absent record
            # proves nothing. Never cleared; the guidance is logged
            # either way and raised under strict.
            guidance = (
                "the stalled sandbox's containers could not be attributed"
                " (the pending-reclaim state holds no sandbox id) and"
                " could not be confirmed gone; manual podman cleanup is"
                f" needed: list the leftovers with podman ps filtered by"
                f" the {sandbox._SANDBOX_ID_LABEL} label, remove them by"
                f" hand, then delete the pending-reclaim sidecar at"
                f" {loggable(_pending_reclaim_path())}"
            )
            log.info(f"WARNING: {guidance}")
            self._gateway_preserved_for_reclaim = True
            self._save_pending_reclaim_state(None, containers_confirmed=False)
            if strict_reclaim:
                raise RuntimeError(guidance)
            return False
        # The equality shortcut on *confirmed_id* is deliberately absent:
        # a successful delete proves the record and the containers gone,
        # but the pinned driver's own volume and secret removal is
        # warn-only, so volumes and secrets can survive it. An unconfirmed
        # pending obligation therefore runs the full reclaim. The one
        # exception is *just_reclaimed*: an id whose resources the flow
        # itself just reclaimed (containers, volumes and secrets
        # confirmed gone moments ago) - re-running the reclaim for it
        # would only repeat six podman calls to learn they are gone.
        if pending_id == just_reclaimed:
            return True
        try:
            reclaimed = sandbox.reclaim_stalled_containers(pending_id)
        # OSError (e.g. PermissionError from the podman calls) must not
        # escape stop() either: stop() runs unguarded at the very end of
        # the run (cli.py), and an escaping exception would mask the
        # agent's exit code.
        except (RuntimeError, OSError) as reclaim_err:
            log.info(
                "WARNING: the pending containers could not be"
                f" confirmed gone: {reclaim_err}; keeping the"
                " pending-reclaim state for a retry"
            )
            self._gateway_preserved_for_reclaim = True
            self._save_pending_reclaim_state(pending_id, containers_confirmed=False)
            if strict_reclaim:
                raise RuntimeError(
                    "the pending containers could not be confirmed reclaimed"
                ) from reclaim_err
            return False
        if reclaimed:
            log.info(
                "  Stopped and removed the pending sandbox's containers"
                f" by label: {', '.join(reclaimed)}"
            )
        else:
            log.info("  The pending reclaim left no containers behind.")
        return True

    def _merged_env(self):
        return {**os.environ, **self._extra_env}

    def setup(self, otel_port=None):
        env = self._merged_env()
        auth_mode = self.harness.auth_mode_for_env(env)
        provider.validate_credentials(auth_mode, env)
        credential = provider.credential_fingerprint(auth_mode, env)

        if self._gateway_preserved_for_reclaim:
            # An earlier run could not confirm the reclaim, so it kept the
            # wedged gateway running as the only attribution of the
            # leftovers (the identity file stores no sandbox id). Confirm
            # it is gone before anything else: the strict stop is exactly
            # the form the flag documents, so it reuses that path rather
            # than duplicating it. It either confirms the leftovers are
            # gone (clearing the flag; setup then continues normally) or
            # preserves the gateway and raises, aborting this run too.
            # stop() re-checks the gateway port before any sandbox CLI call:
            # when the gateway process is actually gone (a preserve recorded
            # after the previous stop() unregistered the CLI entry), it
            # settles the pending obligation directly against the podman
            # store - the record read and the delete are never attempted -
            # and tears down as a confirmed stop, so this run continues to a
            # fresh gateway below; a reclaim failure raises out of stop()
            # and aborts this run. No separate port pre-check is needed
            # here: the confirmation inherits it through stop().
            # Reaching the branches below with the flag still set would
            # risk a fresh sandbox created over untracked leftovers, so
            # they are only reached once the confirmation clears it.
            log.section("A previous run left unconfirmed containers; confirming before this run")
            self.stop(strict_reclaim=True)

        if gateway.is_running() and not gateway.config_is_current():
            # The gateway reads gateway.toml only at startup, so a running
            # gateway would keep creating sandboxes with the old supervisor
            # and sandbox runtime images. Tear down the sandbox and gateway
            # so the new config takes effect. This path continues to a new
            # gateway and a new sandbox, so unconfirmed leftovers must abort
            # it; standalone stop() keeps the best-effort contract.
            log.section("OpenShell gateway config changed; restarting gateway")
            self.stop(strict_reclaim=True)

        if not gateway.is_running():
            log.section("Starting OpenShell gateway")
            gateway.start()
        else:
            log.section("OpenShell gateway already running")

        sandbox_exists = sandbox.exists()
        existing_provider = provider.provider_exists()
        existing_auth_mode = None
        if existing_provider:
            existing_auth_mode = provider.auth_mode()
            if existing_auth_mode is None:
                raise RuntimeError(
                    "Could not determine the existing OpenShell provider auth mode; "
                    "run agentic-ci stop before switching harnesses"
                )

        profile_updated = False
        if existing_provider and existing_auth_mode == auth_mode:
            # The reused provider composes its sandbox rule from the gateway's
            # copy of its profile, which an older agentic-ci or a hand edit may
            # have left binding other binaries. OpenShell v0.1.2 recomposes the
            # rule of a running sandbox when the profile changes, but a sandbox
            # that ran under the drifted rule is not reused anyway: recreating
            # it does not depend on that runtime behavior.
            profile_updated = provider.ensure_auth_mode_profile(auth_mode)

        if sandbox_exists:
            # Read the record once, tolerantly: a pre-wedged record in
            # phase Deleting must not be reused (the reuse probe is a no-op
            # without a profile), and the id is needed before the delete.
            # A read failure is tolerated: the reuse decision then follows
            # the identity as before, and the stall path fails closed
            # without the id. A spawn-level OSError (PermissionError,
            # EAGAIN, ENOMEM) is a read failure like any other, not an abort.
            # A successful not-found read is not a read failure: it means the
            # sandbox is gone (a background deletion finished after exists()
            # ran), which the reuse gate and the deletion below both honor.
            record_absent = False
            try:
                record = sandbox.record()
            except (RuntimeError, OSError) as record_err:
                log.info(f"WARNING: could not read the existing sandbox record: {record_err}")
                record = None
            else:
                record_absent = record is None
            record_id = sandbox.record_id(record)
            mid_deletion = sandbox.record_is_deleting(record)
            identity = _load_sandbox_identity()
            if identity is None:
                raise RuntimeError(
                    "Could not determine the existing OpenShell sandbox identity; "
                    "run agentic-ci stop before switching harnesses"
                )
            if not existing_provider:
                # Provider-less auth modes are only recorded in the sandbox identity.
                existing_auth_mode = identity.get("auth_mode")
                if not isinstance(existing_auth_mode, str) or provider.requires_provider(
                    existing_auth_mode
                ):
                    raise RuntimeError(
                        "The existing OpenShell sandbox has no identifiable provider; "
                        "run agentic-ci stop before switching harnesses"
                    )
            expected_identity = _sandbox_identity(
                self.harness.name,
                self.image,
                auth_mode,
                credential=credential,
                profile=self.sandbox_profile,
            )
            # A profile sandbox saved without its main process (by an earlier
            # agentic-ci) cannot have its leftover processes killed, so it is
            # recreated rather than reused.
            main_known = self.sandbox_profile is None or (
                sandbox.MainProcess.from_record(identity.get(_MAIN_PROCESS_KEY)) is not None
            )
            identity_matches = (
                existing_auth_mode == auth_mode and _identity_fields(identity) == expected_identity
            )
            # A successfully-read absence means the sandbox is gone; reuse
            # would return success with nothing behind it, so the flow must
            # create instead.
            if (
                identity_matches
                and main_known
                and not profile_updated
                and not mid_deletion
                and not record_absent
                and self._reuse_sandbox()
            ):
                # Toolchains this sandbox already has (by the host's record and
                # the marker) are skipped.
                if self._provision_toolchains(_toolchain_records(identity)):
                    identity[_TOOLCHAINS_KEY] = self._toolchain_records
                    _save_sandbox_identity(identity)
                # Setup steps ran when this sandbox was created; their effects
                # are still in it, so they are reported, not run again.
                self.setup_records = _saved_setup_records(identity)
                self._write_setup_records()
                self._write_environment()
                return

            if existing_auth_mode != auth_mode:
                log.section("Auth mode changed; recreating OpenShell sandbox and provider")
            elif profile_updated:
                log.section("Provider profile updated; recreating OpenShell sandbox")
            elif identity_matches and not main_known:
                log.section("Sandbox has no recorded main process; recreating OpenShell sandbox")
            elif identity_matches and mid_deletion:
                log.section("Sandbox is mid-deletion; recreating OpenShell sandbox")
            elif identity_matches:
                log.section("Sandbox could not be reused; recreating OpenShell sandbox")
            else:
                log.section("Sandbox identity changed; recreating OpenShell sandbox")
            if record_absent:
                # The record is confirmed gone (the bounded read above
                # succeeded and reported not-found): the deletion already
                # finished, so there is nothing to delete and nothing to
                # attribute. Skip the delete and the reclaim entirely and
                # proceed directly to provider handling and a fresh create.
                log.info("  The sandbox is gone; creating a fresh one")
            else:
                # Capture the record's id before the deletion. A concurrent
                # process can recreate a sandbox named 'ci' at any time during
                # the delete wait, so the reclaim must target the record that
                # existed before the delete, never whatever the name resolves to
                # later. The record was read at the top of this block; a failed
                # or id-less read left record_id None, and the flow below then
                # fails closed at the stall instead of guessing.
                try:
                    sandbox.delete()
                except RuntimeError as err:
                    # self.stop() is not reused here: it calls sandbox.delete()
                    # first, which would run a full delete attempt again (up to
                    # its 60s accept bound plus its 60s wait) before the same
                    # gateway restart.
                    # Only RuntimeError is caught, deliberately. A record already
                    # in phase "Deleting" is idempotently accepted by the gateway
                    # (openshell-server's delete_sandbox_inner maps
                    # BeginDelete::AlreadyDeleting to DeletionOutcome::Accepted),
                    # so a pre-wedged record enters the same delete-wait and
                    # raises the same RuntimeError. A CalledProcessError from the
                    # initial delete command is a different failure family
                    # (gateway not running, sandbox-not-found race, workspace
                    # authz) where a gateway restart is not the remedy.
                    log.info(f"Sandbox deletion did not finish: {err}\n{_STALLED_DELETE_NOTE}")
                    if record_id is None:
                        # The id could not be captured before the delete, so
                        # nothing can be attributed to the stalled sandbox: fail
                        # closed with no gateway restart and no new sandbox over
                        # untracked leftovers.
                        log.info(
                            "  The sandbox id could not be captured before the"
                            " delete; the cleanup cannot be confirmed"
                        )
                        # The automatic backstop stop() then retries the
                        # delete and reclaim instead of tearing the record away.
                        self._gateway_preserved_for_reclaim = True
                        self._save_pending_reclaim_state(None, containers_confirmed=False)
                        raise RuntimeError(
                            "sandbox deletion did not finish and the sandbox id could"
                            " not be captured before the delete; the cleanup cannot"
                            " be confirmed and the containers cannot be attributed"
                            " to the stalled sandbox"
                        ) from err
                    # Stop and remove the stalled sandbox's containers before the
                    # gateway restart. Fail closed: a RuntimeError here propagates
                    # out of setup(), so no new sandbox is created over untracked
                    # leftovers.
                    # The flag is set BEFORE the call and cleared once the
                    # reclaim confirms the leftovers are gone, because the
                    # skill session's backstop catches BaseException from
                    # setup() (a KeyboardInterrupt during the reclaim is a
                    # supported path) and then calls stop(): with the flag
                    # set, that stop() retries the delete and reclaim instead
                    # of tearing the record away on its own failure.
                    self._gateway_preserved_for_reclaim = True
                    self._save_pending_reclaim_state(record_id, containers_confirmed=False)
                    reclaimed = sandbox.reclaim_stalled_containers(record_id)
                    self._gateway_preserved_for_reclaim = False
                    # A pending id, if any, is a separate obligation (in the
                    # normal flow it equals record_id or is None, so this
                    # runs no extra reclaim); confirm it too before
                    # clearing the pending state. Raises on failure under
                    # the strict contract.
                    self._confirm_pending_reclaim_before_clear(
                        record_id, strict_reclaim=True, just_reclaimed=record_id
                    )
                    self._clear_pending_reclaim_state()
                    if self._pending_clear_failed:
                        # The on-disk sidecar could not be removed, so a
                        # retry loads the stale record and its settlement
                        # reclaims through the socket record and the podman
                        # service the teardown would drop. Reuse the
                        # survivor branch's handling: keep the gateway (no
                        # teardown, no restart) so the retry can settle.
                        # The containers are already confirmed gone (the
                        # reclaim above reported), so only the gateway
                        # lingers and the sidecar records the cleanup as
                        # confirmed.
                        log.info(
                            "  The pending-reclaim state could not be cleared"
                            " on disk; keeping the gateway for a retry"
                        )
                        self._gateway_preserved_for_reclaim = True
                        self._save_pending_reclaim_state(record_id, containers_confirmed=True)
                        raise RuntimeError(
                            "the pending-reclaim state could not be cleared"
                            " on disk after a stalled sandbox deletion;"
                            " the recovery will be retried once it stops"
                        )
                    if reclaimed:
                        log.info(
                            "  Stopped and removed the stalled sandbox's containers"
                            f" by label: {', '.join(reclaimed)}"
                        )
                    else:
                        log.info("  The stalled sandbox left no containers behind.")
                    log.section("Restarting OpenShell gateway after a stalled sandbox deletion")
                    # The reclaim above confirmed the containers are gone,
                    # so nothing is outstanding and the normal teardown
                    # kills the podman service.
                    if not gateway.stop(keep_podman_service=False):
                        # The old gateway survived the teardown: a
                        # replacement cannot bind while the wedged
                        # process holds the port, and the CLI
                        # registration may attach to it with its
                        # Deleting record. Keep the pending state (flag
                        # and sidecar) so a retry reclaims before any
                        # new gateway starts over it. The containers are
                        # already confirmed gone (the reclaim above
                        # reported), so only the gateway lingers and the
                        # sidecar records the cleanup as confirmed.
                        log.info(
                            "  The old gateway survived the teardown;"
                            " the recovery will be retried once it is gone"
                        )
                        self._gateway_preserved_for_reclaim = True
                        self._save_pending_reclaim_state(record_id, containers_confirmed=True)
                        raise RuntimeError(
                            "the old OpenShell gateway survived the teardown"
                            " after a stalled sandbox deletion; the recovery"
                            " will be retried once it stops"
                        )
                    gateway.start()
                    # The fresh gateway has no provider record, so the provider
                    # delete below (gated on *existing_provider*) must not run;
                    # provider.setup() recreates the provider and its profile.
                    existing_provider = False

        if existing_provider and existing_auth_mode != auth_mode:
            provider.delete()

        log.section("Configuring provider")
        provider.setup(auth_mode=auth_mode, env=env)

        image_info = f", image: {self.image}" if self.image else ""
        log.section(f"Creating sandbox ({image_info.lstrip(', ') or 'default image'})")

        # Drop any identity left by an earlier sandbox before creating a new one.
        # It is only saved once setup succeeds, and for provider-less auth modes
        # it is the only record of the sandbox's auth mode.
        _clear_sandbox_identity()
        self._main_process = None
        # A new sandbox starts in the agent phase.
        self._agent_phase_pending = False
        sandbox.create(
            image=self.image,
            policy_path=self.policy_path,
            otel_port=otel_port,
            workdir=self.workdir,
            approval_mode=self.approval_mode,
            auth_mode=auth_mode,
            memory=self.memory,
            cpu=self.cpu,
            gpu=self.gpu,
            **self._profile_kwargs(),
        )
        if self.sandbox_profile is not None:
            # Nothing else runs yet, so this is the process every phase
            # switch spares when it kills leftovers.
            self._main_process = sandbox.find_main_process()

        self._run_setup_steps()

        log.section("Uploading workdir")
        sandbox.upload(self.workdir)

        provisioned = self._provision_toolchains({})
        self._run_setup_phase()
        self._write_environment()

        self._upload_sandbox_config(otel_enabled=otel_port is not None)
        identity = _sandbox_identity(
            self.harness.name,
            self.image,
            auth_mode,
            credential=credential,
            profile=self.sandbox_profile,
        )
        if self._main_process is not None:
            identity[_MAIN_PROCESS_KEY] = self._main_process.to_record()
        if provisioned:
            identity[_TOOLCHAINS_KEY] = self._toolchain_records
        if self.sandbox_profile is not None and self.sandbox_profile.setup:
            identity[_SETUP_KEY] = [record.to_dict() for record in self.setup_records]
        _save_sandbox_identity(identity)

    def _reuse_sandbox(self) -> bool:
        """Prepare the existing sandbox for this run; return False if it must be recreated.

        An earlier run may have stopped in the setup or validate phase, with
        shim rules live, the provider detached or processes still running;
        the agent must start with none of that. When the switch to the agent
        phase fails (a survivor, a stale main process record, an attach that
        is never confirmed), every later run would fail the same way on this
        sandbox, so it is recreated instead.
        """
        log.section("Sandbox already exists")
        self._warn_unapplied_resources()
        try:
            self._set_egress_phase("agent")
        except RuntimeError as exc:
            log.info(f"WARNING: could not prepare the existing sandbox: {exc}")
            return False
        return True

    def _provision_toolchains(self, recorded: dict[str, str]) -> bool:
        """Install the sandbox profile's toolchains in the sandbox; return whether it ran.

        No-op (False) without a profile or without toolchains. The host
        resolves each version (reading repo files for ``auto``), downloads the
        archive from the tool's official host, verifies it against the
        official checksum and caches it; the sandbox extracts it under
        ``/sandbox/.local/toolchains/<name>-<version>``. One that *recorded*
        (the host's record from the saved identity) and the in-sandbox marker
        both show as installed with the same sha256 is skipped. A toolchain
        that fails is recorded and skipped, and the run goes on. The results
        go to ``<run_dir>/toolchains.json`` (when the caller set
        :attr:`run_dir`) and the job log, the variables of the provisioned
        ones to :attr:`toolchain_env`, and the updated record to
        :attr:`_toolchain_records` for the saved identity.
        """
        profile = self.sandbox_profile
        if profile is None or not profile.toolchains:
            return False
        log.section("Provisioning toolchains")
        provisioned = toolchains.provision(
            profile.toolchains,
            workdir=Path(self.workdir),
            installer=OpenShellInstaller(recorded=recorded),
        )
        self.toolchain_results = provisioned.results
        self.toolchain_env = provisioned.env
        records = dict(recorded)
        for result in provisioned.results:
            if not result.resolved:
                continue
            target = toolchains.sandbox_dir(result.name, result.resolved)
            if result.status in ("installed", "present"):
                records[target] = result.sha256
            else:
                # A failed install may have replaced or removed the directory.
                records.pop(target, None)
        self._toolchain_records = records
        failed = sum(1 for r in provisioned.results if r.status == "failed")
        if failed:
            log.info(f"WARNING: {failed} toolchain(s) not provisioned; the run continues")
        self._write_toolchain_results()
        return True

    def _write_toolchain_results(self) -> None:
        """Write :attr:`toolchain_results` to ``<run_dir>/toolchains.json`` on the host.

        Only for a profile with toolchains (see :meth:`_write_run_record`).
        """
        profile = self.sandbox_profile
        if profile is None or not profile.toolchains:
            return
        results = self.toolchain_results
        self._write_run_record(
            _TOOLCHAIN_RECORD, lambda path: toolchains.write_results(path, results)
        )

    def _write_setup_records(self) -> None:
        """Write :attr:`setup_records` to ``<run_dir>/sandbox-setup.json`` (profile with setup)."""
        profile = self.sandbox_profile
        if profile is None or not profile.setup:
            return
        self._write_json_record(_SETUP_RECORD, [record.to_dict() for record in self.setup_records])

    def _write_run_records(self) -> None:
        """Write this run's records again after the workdir download; remove every other one.

        The download brings the sandbox's copy of ``_run`` back, so anything
        the agent wrote there arrives with it. First a symlink or other
        non-directory at the run directory is replaced by an empty directory
        (see :meth:`_reclaim_run_dir`). Then the records this run holds are
        written again, and every other host record name (:data:`_RUN_RECORDS`)
        is removed, whatever the profile: a validation record is kept only
        when validation ran in this run, and a record the host has nothing to
        write for (a forged ``sandbox-validation.json`` for a profile without
        validate, say) never survives. No-op without a run_dir.
        """
        if self.run_dir is None or not self._reclaim_run_dir():
            return
        profile = self.sandbox_profile
        records: dict[str, Callable[[Path], None]] = {}
        if profile is not None and profile.toolchains:
            results = self.toolchain_results
            records[_TOOLCHAIN_RECORD] = lambda path: toolchains.write_results(path, results)
        if profile is not None and profile.setup:
            records[_SETUP_RECORD] = _json_writer(self.setup_records)
        if self._validation_ran:
            records[_VALIDATION_RECORD] = _json_writer(self.validation_records)
        if profile is not None and profile.discard_before_download:
            records[_DISCARD_RECORD] = _json_writer(self.discard_records)
        for name in _RUN_RECORDS:
            if name in records:
                self._write_run_record(name, records[name])
            else:
                self._remove_run_record(name)

    def _reclaim_run_dir(self) -> bool:
        """Make the run directory a real directory again after the download; return success.

        The agent can replace the workdir's ``_run`` with a symlink to a
        directory it controls, or with a file; consumers would then read its
        records through it. The link or file is removed (never its target)
        and an empty directory created in its place. A missing run directory
        is left missing.
        """
        run_dir = Path(str(self.run_dir))
        try:
            if run_dir.is_symlink() or (run_dir.exists() and not run_dir.is_dir()):
                log.info("WARNING: the run directory was not a directory after the download")
                run_dir.unlink()
                run_dir.mkdir()
        except OSError as exc:
            log.detail("run directory error", f"{type(exc).__name__}: {exc}")
            log.info("WARNING: the run directory could not be restored; run records not written")
            return False
        return True

    def _write_json_record(self, name: str, data: object) -> None:
        self._write_run_record(name, lambda path: steps.write_json(path, data))

    def _clear_run_record_path(self, name: str) -> Path | None:
        """``<run_dir>/<name>`` with nothing left at it, or None when it cannot be written.

        None without a run_dir or when the run directory is a symlink
        (nothing is ever removed or written through it). A directory or any
        other entry at that path is removed, a symlink itself, never its
        target. Raises ``OSError`` when the removal fails.
        """
        if self.run_dir is None:
            return None
        run_dir = Path(self.run_dir)
        if run_dir.is_symlink():
            log.info(f"WARNING: the run directory is a symlink; {name} not written")
            return None
        path = run_dir / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.is_symlink() or path.exists():
            path.unlink()
        return path

    def _write_run_record(self, name: str, write: Callable[[Path], None]) -> None:
        """Write ``<run_dir>/<name>`` on the host with *write*; no-op without a run_dir.

        ``run()`` calls it again after the workdir download, which would
        otherwise replace the host's record with whatever the sandbox holds at
        that path (the workdir's ``_run`` is downloaded back too). Best
        effort: a directory or other non-file the agent left at that path is
        removed first, and a write that still fails is logged, never raised,
        so it cannot replace the run's exit code or hide a download error.
        """
        try:
            path = self._clear_run_record_path(name)
            if path is not None:
                write(path)
        except OSError as exc:
            log.detail(f"{name} write error", f"{type(exc).__name__}: {exc}")
            log.info(f"WARNING: {name} could not be written")

    def _remove_run_record(self, name: str) -> None:
        """Remove ``<run_dir>/<name>``, a record this run did not write (best effort)."""
        if self.run_dir is None:
            return
        path = Path(self.run_dir) / name
        try:
            if not (path.is_symlink() or path.exists()):
                return
            if self._clear_run_record_path(name) is not None:
                log.info(f"Removed {name} from the run directory: this run did not write it")
        except OSError as exc:
            log.detail(f"{name} removal error", f"{type(exc).__name__}: {exc}")
            log.info(f"WARNING: {name} could not be removed from the run directory")

    def _step_env(self) -> dict[str, str]:
        """The environment of setup steps and validate commands (see :func:`steps.build_env`)."""
        profile = self.sandbox_profile
        return steps.build_env(
            self.toolchain_env.path,
            self.toolchain_env.variables,
            profile.env if profile is not None else {},
        )

    def _sandbox_workdir(self) -> str:
        return f"/sandbox/{os.path.basename(self.workdir)}"

    def _run_setup_phase(self) -> None:
        """Run the profile's setup steps in the sandbox under the setup phase, then switch to agent.

        No-op without setup steps, so no phase is switched. Each step runs in
        order through the setup shim with its own timeout, in the workdir, with
        :meth:`_step_env` (no credential: the env script does not exist yet).
        A step that fails or times out is recorded and the next one still
        runs; the records go to :attr:`setup_records` and
        ``<run_dir>/sandbox-setup.json``. When the setup phase cannot be
        opened, no step runs and each is recorded as ``not_run``. The switch
        back to the agent phase must succeed: it raises, and setup fails,
        rather than let the agent start with setup egress open.
        """
        profile = self.sandbox_profile
        if profile is None or not profile.setup:
            return
        log.section(f"Running {len(profile.setup)} setup step(s) in the sandbox")
        records: list[steps.StepRecord] = []
        try:
            self._set_egress_phase("setup")
        except RuntimeError as exc:
            log.detail("setup phase error", str(exc))
            log.info("WARNING: the setup phase could not be opened; setup steps not run")
            records = [
                steps.StepRecord(step.name, "not_run", reason="the setup phase could not be opened")
                for step in profile.setup
            ]
        else:
            env = self._step_env()
            secrets = secret_values(self._merged_env())
            for step in profile.setup:
                records.append(
                    steps.run_step(
                        step.name,
                        step.run,
                        step.timeout,
                        env=env,
                        cwd=self._sandbox_workdir(),
                        secrets=secrets,
                    )
                )
        self.setup_records = tuple(records)
        failed = sum(1 for record in records if record.status != "passed")
        if failed:
            log.info(f"WARNING: {failed} setup step(s) did not pass; the run continues")
        self._write_setup_records()
        self._set_egress_phase("agent")

    def _write_environment(self) -> None:
        """Write ``ENVIRONMENT.md`` and ``environment.json`` to ``/sandbox/.agentic-ci``.

        For every sandbox profile, before the agent starts (see
        :mod:`agentic_ci.backends.openshell.environment`). Best effort: a
        failure is logged and the run goes on without the files.
        """
        profile = self.sandbox_profile
        if profile is None:
            return
        data = environment.build(
            profile,
            toolchain_results=self.toolchain_results,
            toolchain_env=self.toolchain_env,
            setup_records=self.setup_records,
            workdir=self._sandbox_workdir(),
        )
        local_dir = tempfile.mkdtemp(prefix=".agentic-ci-environment-")
        try:
            Path(local_dir, environment.ENVIRONMENT_MD).write_text(
                environment.render_markdown(data), encoding="utf-8"
            )
            steps.write_json(Path(local_dir, environment.ENVIRONMENT_JSON), data)
            sandbox.upload(local_dir, timeout=steps.ENVIRONMENT_TIMEOUT_SECONDS)
            written = steps.install_environment_files(
                f"/sandbox/{os.path.basename(local_dir)}",
                environment.SANDBOX_ENVIRONMENT_DIR,
                [environment.ENVIRONMENT_MD, environment.ENVIRONMENT_JSON],
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            log.detail("environment files error", type(exc).__name__)
            written = False
        finally:
            shutil.rmtree(local_dir, ignore_errors=True)
        if written:
            log.info(f"Wrote {environment.SANDBOX_ENVIRONMENT_DIR}/{environment.ENVIRONMENT_MD}")
        else:
            log.info("WARNING: ENVIRONMENT.md could not be written; the run continues")

    def _credential_files(self) -> list[str]:
        """Harness credential files and the env script, which validate must not read."""
        files = getattr(self.harness, "sandbox_credential_files", ())
        if not isinstance(files, (tuple, list)):
            files = ()
        paths = [f for f in files if isinstance(f, str) and f.startswith("/")]
        return list(dict.fromkeys([*paths, self._ENV_SCRIPT]))

    def _wipe_credentials(self) -> None:
        """Delete the harness credential files in the sandbox (raises when not confirmed)."""
        steps.wipe_files(self._credential_files())

    def _run_validation(self) -> bool:
        """Run the profile's validate commands after the agent; return whether phases switched.

        Opens the validate phase, which kills every process left in the
        sandbox and then deletes the harness credential files (such as Codex's
        ``$CODEX_HOME/auth.json``) before it detaches the provider and applies
        the validate policy. Each command runs through the setup shim with
        :meth:`_step_env` and its timeout; then the sandbox returns to the
        agent phase so a reused sandbox starts clean. Declared ``skips`` are
        recorded as ``skipped``. When the validate phase cannot be opened
        (including a wipe that cannot be confirmed), no command runs and each
        is recorded as ``not_run``. Nothing here raises: validation never
        changes the run's exit code. Returns True when it switched phases
        (with validate commands), which kills every leftover process.
        """
        profile = self.sandbox_profile
        if profile is None or not (profile.validate or profile.skips):
            return False
        self._validation_ran = True
        records: list[steps.StepRecord] = []
        if profile.validate:
            log.section(f"Running {len(profile.validate)} validate command(s) in the sandbox")
            try:
                self._set_egress_phase("validate", before_open=self._wipe_credentials)
            except RuntimeError as exc:
                log.detail("validate phase error", str(exc))
                log.info("WARNING: the validate phase could not be opened; validation not run")
                records = [
                    steps.StepRecord(
                        step.name,
                        "not_run",
                        kind=step.kind,
                        reason="the validate phase could not be opened",
                    )
                    for step in profile.validate
                ]
            else:
                env = self._step_env()
                secrets = secret_values(self._merged_env())
                for step in profile.validate:
                    records.append(
                        steps.run_step(
                            step.name,
                            step.run,
                            step.timeout,
                            env=env,
                            cwd=self._sandbox_workdir(),
                            secrets=secrets,
                            kind=step.kind,
                        )
                    )
            try:
                self._set_egress_phase("agent")
            except RuntimeError as exc:
                # _agent_phase_pending stays set: the next run() or setup()
                # switches the sandbox to the agent phase first (setup()
                # recreates it when that fails) and never starts the agent
                # without it.
                log.detail("agent phase error", str(exc))
                log.info(
                    "WARNING: could not return the sandbox to the agent phase after validation"
                )
        records.extend(
            steps.StepRecord(skip.match, "skipped", kind="skip", reason=skip.reason)
            for skip in profile.skips
        )
        self.validation_records = tuple(records)
        return bool(profile.validate)

    def _stop_leftovers_before_download(self) -> None:
        """Kill the processes the agent left, when no phase switch did.

        Without a phase switch (a classifier run skips validation), a
        process the killed agent left running survives its exec and shares
        the workdir with the next run: whatever it writes would come back
        with the download. Best effort: a failure is logged and the
        download still runs.
        """
        try:
            sandbox.stop_leftover_processes(self._sandbox_main_process(), "download")
        except RuntimeError as exc:
            log.detail("leftover processes error", str(exc))
            log.info("WARNING: the processes left in the sandbox could not all be stopped")

    def _restore_discarded(self) -> None:
        """Put back what the previous run on this sandbox discarded, before the agent starts.

        :meth:`_discard_before_download` moves the paths out of the workdir
        instead of deleting them, so a later run (the skill after a classifier
        run, or a retry) still has what the setup steps installed. Best
        effort; no-op without discard paths.
        """
        profile = self.sandbox_profile
        if profile is None or not profile.discard_before_download:
            return
        if steps.restore_discarded(self._sandbox_workdir()) is None:
            log.info("WARNING: the paths discarded by the previous run could not be restored")

    def _discard_before_download(self) -> None:
        """Move the profile's ``discard_before_download`` paths out of the sandbox workdir."""
        profile = self.sandbox_profile
        if profile is None or not profile.discard_before_download:
            return
        log.section("Removing discard_before_download paths")
        self.discard_records = tuple(
            steps.discard_paths(self._sandbox_workdir(), profile.discard_before_download)
        )

    def _profile_kwargs(self) -> dict:
        """``profile=`` for ``sandbox.create``, passed only when a profile is set."""
        return {} if self.sandbox_profile is None else {"profile": self.sandbox_profile}

    def _sandbox_main_process(self) -> sandbox.MainProcess:
        """Return the main process recorded when the sandbox was created.

        Loaded from the saved identity when this backend did not create the
        sandbox. Raises ``RuntimeError`` when there is no usable record.
        """
        if self._main_process is None:
            identity = _load_sandbox_identity() or {}
            self._main_process = sandbox.MainProcess.from_record(identity.get(_MAIN_PROCESS_KEY))
        if self._main_process is None:
            raise RuntimeError(
                "The OpenShell sandbox's main process was not recorded; "
                "run agentic-ci stop to recreate the sandbox"
            )
        return self._main_process

    def _set_egress_phase(
        self, phase: str, *, before_open: Callable[[], None] | None = None
    ) -> None:
        """Open the sandbox profile's egress for *phase* to the setup shim.

        ``setup`` and ``validate`` bind the endpoints of the profile's presets
        open in that phase, plus its raw egress, to the setup shim only, and
        park the agent's rules so no process matches them; ``agent`` strips
        every shim-bound rule and restores the agent's rules. No-op without a
        sandbox profile.

        The shim lets setup and validate reach preset hosts without widening
        the agent's egress, but it is not a boundary against the agent, which
        could run it while its rules are live. So every switch, in order:

        - ``setup``/``validate``: kills every process an earlier exec left
          running (the agent, its daemons, earlier steps); for openai,
          api-key and vertex auth, makes sure a fresh exec gets the
          credential placeholder (attaching the provider first if not) and
          detaches the provider;
          applies the phase policy, which, issued after the detach, also
          confirms the provider's composed rule is gone when the policy
          changes; then waits until a fresh exec no longer gets the
          placeholder.
        - ``agent``: kills leftovers as well, applies the agent policy,
          attaches the provider again and waits until the placeholder is
          back, so the agent can authenticate.

        Killing on the way into the agent phase too means every phase starts
        with only the sandbox's main process running. A setup leftover has
        already lost the shim's egress by then, but it could still write the
        workdir while the agent works, and on a reused sandbox the previous
        run's processes would otherwise run next to this agent. Setup cannot
        start services for the agent or for validate; validate kills them
        anyway.

        *before_open* runs right after the kill, while nothing else runs in
        the sandbox and before the provider or policy changes; an exception
        it raises stops the switch. The validate phase deletes the harness
        credential files there, so no leftover can write them again.

        Every step is idempotent, so switching to the phase already in effect
        is safe, and a reused sandbox left mid-phase (provider detached) is
        repaired by the switch to ``agent``; :meth:`setup` recreates one it
        cannot repair. Raises ``RuntimeError`` when a step fails, and the
        caller must then not run the phase.

        A policy change closes every open proxied connection in the sandbox,
        so call this only while nothing runs there. The agent phase must be
        in effect before the agent starts, because the agent can run the shim.
        """
        profile = self.sandbox_profile
        if profile is None:
            return
        endpoints = [] if phase == "agent" else phase_endpoints(profile, phase)
        key_env_vars = provider.provider_env_vars(
            self.harness.auth_mode_for_env(self._merged_env())
        )
        log.section(f"Switching sandbox egress to the {phase} phase")
        if phase != "agent":
            # Cleared only by a switch back to agent that succeeds.
            self._agent_phase_pending = True
        sandbox.stop_leftover_processes(self._sandbox_main_process(), phase)
        if before_open is not None:
            before_open()
        if phase == "agent":
            sandbox.apply_phase_policy(phase, endpoints)
            if key_env_vars:
                sandbox.attach_provider(phase)
                sandbox.wait_for_provider_env(key_env_vars, attached=True, phase=phase)
            self._agent_phase_pending = False
            return
        if key_env_vars:
            # A DETACHED probe proves a detach only as a change from an
            # observed ATTACHED; otherwise a probe that cannot see the
            # placeholder would confirm it at once. A sandbox not seen
            # attached (setup straight to validate, or an odd probe) is
            # attached first; nothing runs in it now, so that is harmless.
            if sandbox.provider_env_state(key_env_vars) != "ATTACHED":
                sandbox.attach_provider(phase)
                sandbox.wait_for_provider_env(key_env_vars, attached=True, phase=phase)
            sandbox.detach_provider(phase)
        # Issued after the detach, so when the policy changes, "policy set
        # --wait" returns only once the supervisor has loaded a policy the
        # gateway composed without the provider's rule.
        sandbox.apply_phase_policy(phase, endpoints)
        if key_env_vars:
            sandbox.wait_for_provider_env(key_env_vars, attached=False, phase=phase)

    def _warn_unapplied_resources(self):
        """Say so when a reused sandbox keeps an allocation the caller did not ask for.

        Resource limits are fixed when the sandbox is created, so reuse silently
        discards whatever ``memory``, ``cpu`` or ``gpu`` this backend was given.
        Left unsaid, that is the same failure the limits themselves cause: work
        runs against a ceiling nobody chose and the symptom appears somewhere else
        entirely.

        A warning rather than an error, because reuse is a deliberate feature and
        the existing allocation may already be correct. Verifying that would mean
        parsing ``openshell sandbox get`` and comparing units -- ``1``, ``1000m``
        and ``1.0`` are the same CPU -- which is a contract worth adding only once
        something needs to depend on it.

        Values taken from the sandbox profile are not reported: the profile's
        hash is part of the sandbox identity, so a reused sandbox was created
        with them.
        """
        asked_for = self._explicit_resources
        if not asked_for:
            return
        values = ", ".join(f"{k}={v}" for k, v in asked_for.items())
        log.info(
            f"WARNING: {values} not applied -- resource limits are set at creation "
            f"and this sandbox already exists. Delete it to apply new values."
        )

    @classmethod
    def _agent_command(cls, sandbox_workdir, agent_args):
        """Build the in-sandbox command that sources the env script and execs the agent.

        The env script is removed as soon as it has been sourced so API keys
        it exports are not left readable on disk for the agent to find.
        """
        return [
            "bash",
            "-c",
            f"cd {shlex.quote(sandbox_workdir)} && . {cls._ENV_SCRIPT}"
            f' && rm -f {cls._ENV_SCRIPT} && exec "$@"',
            "--",
            *agent_args,
        ]

    def _upload_sandbox_config(self, otel_enabled=False):
        """Write harness-specific config and upload it to the sandbox."""
        config_dir = tempfile.mkdtemp(prefix="agentic-ci-config-")
        try:
            self.harness.write_sandbox_config(config_dir, otel_enabled=otel_enabled)
            for host_path, container_path in self.harness.sandbox_config_mounts(config_dir):
                sandbox.upload(host_path)
                fname = os.path.basename(host_path)
                target_dir = os.path.dirname(container_path)
                sandbox.exec_cmd(["mkdir", "-p", target_dir])
                sandbox.exec_cmd(["mv", fname, container_path])
        finally:
            shutil.rmtree(config_dir, ignore_errors=True)

    def stop(self, *, strict_reclaim: bool = False):
        """Stop the sandbox and the gateway.

        Standalone callers (the end of a run) keep the best-effort
        contract: a stalled cleanup is logged and never re-raised, so a
        finished run's exit code stands. With *strict_reclaim* (used by
        setup()'s gateway-config-change path, which continues to a new
        gateway and a new sandbox), a stalled cleanup whose containers
        cannot be confirmed removed is re-raised instead of only logged,
        and a gateway that survives its stop() is kept with the pending
        state recorded, also re-raised.

        Once a strict stop could not confirm the reclaim, the wedged
        gateway is the only surviving attribution of the leftovers (the
        identity file stores no sandbox id), so stop() keeps the gateway
        running until a reclaim confirms the leftovers are gone (see
        ``_gateway_preserved_for_reclaim``); every success path clears it.
        The preserve is durable across CLI invocations via the
        pending-reclaim sidecar (see :func:`_pending_reclaim_path`), which
        a fresh backend instance honors until a confirmation point clears it.
        """
        keep_gateway = False
        # At the top: a strict stop sets this flag when the reclaim cannot
        # be confirmed, and every later stop() then keeps the gateway
        # running until a reclaim confirms the leftovers are gone.
        preserved = self._gateway_preserved_for_reclaim
        strict_or_preserved = strict_reclaim or preserved
        # Whether THIS run's flow confirmed the stalled cleanup done (a
        # successful reclaim, a confirmed-absent record, a clean delete).
        # The survivor branch in the finally records it honestly: True
        # only when the obligation was truly discharged, False on the
        # plain best-effort route that drops a failed obligation.
        self._cleanup_confirmed_this_run = False
        # The record id this stop() captured (the attribution the
        # survivor branch in the finally re-records for the retry).
        stop_record_id = None

        try:
            probe_failed = False
            # A probe that could not run (or whose output could not be
            # decoded) confirms nothing, for either mode: it is never read
            # as a dead gateway. The strict/preserved paths route it to the
            # port re-check and then the bounded record read below; a plain
            # standalone stop keeps the identity, the gateway and the record
            # untouched, because erasing the identity or tearing the gateway
            # down on a guess is exactly the unattributable-leftovers outcome,
            # and a later run can confirm and clean up safely.
            probe_unconfirmed = False
            try:
                gateway_up = gateway.is_running()
            except (OSError, UnicodeDecodeError):
                probe_unconfirmed = True
                gateway_up = True
            if probe_unconfirmed and not strict_or_preserved:
                log.info(
                    "WARNING: the OpenShell gateway state could not be"
                    " probed; keeping the sandbox identity and the gateway"
                    " for a later run to confirm"
                )
                keep_gateway = True
            if not gateway_up and strict_or_preserved:
                # is_running() returned False: on the limping gateway the
                # preserved flow exists for, a False answer is at its most
                # plausible a failed probe, so tearing the gateway down
                # here would destroy the wedged record the preserve exists
                # to protect. The port re-check below decides: the process
                # gone is settled directly, a live one falls to the
                # bounded, signature-checked record read.
                probe_failed = True
                gateway_up = True
            if probe_unconfirmed:
                probe_failed = True
            if gateway_up and not keep_gateway:
                # The port re-check must precede any sandbox CLI call: the
                # CLI registration may have been cleared by a previous
                # stop() while the process lives, and a record read against
                # an unregistered gateway name raises the unconfirmable
                # path that dead-ends. The port check is independent of the
                # registration, the same one gateway.stop() uses.
                if strict_or_preserved and not gateway._port_listening(gateway.GATEWAY_PORT):
                    # The gateway process is actually gone: the preserve the
                    # previous stop() recorded was written after it
                    # unregistered the CLI entry (see the survivor branch in
                    # the finally below), so is_running() answers False and
                    # the record read would fail against a dead gateway,
                    # dead-ending every later run in the unconfirmable
                    # preserve. Do not read the record by name and do not
                    # call sandbox.delete(): settle the pending obligation
                    # directly against the podman store, which needs no
                    # gateway.
                    if not self._confirm_pending_reclaim_before_clear(
                        None, strict_reclaim=strict_reclaim, settlement_only=True
                    ):
                        # Preserved (non-strict): keep the pending state
                        # for a retry (strict raises inside the
                        # confirmation). The teardown is skipped so the
                        # driver-socket record the reclaim needs stays.
                        # The unresolvable {null, unconfirmed} marker
                        # preserves the same way: no attribution to
                        # reclaim by, so the guidance is all a retry can
                        # act on.
                        keep_gateway = True
                    else:
                        # Settled (or nothing pending): clear the pending
                        # state and proceed with teardown as a confirmed
                        # stop; setup() can then start a fresh gateway.
                        self._cleanup_confirmed_this_run = True
                        self._no_sandbox_to_stop()
                elif strict_or_preserved:
                    # Strict and flag-honoring runs decide with the bounded,
                    # signature-checked record read (the same one setup()
                    # uses): exists() treats any failed get as absence, and
                    # under these paths an unconfirmed read must keep the
                    # gateway instead of cleaning the identity and tearing
                    # it down. The process is really alive (the port check
                    # above passed); a previous stop() may have unregistered
                    # the CLI while the process lives, which the record read
                    # alone cannot distinguish - that is the dead-end the
                    # port re-check above guards.
                    record_err: RuntimeError | OSError | None = None
                    record = None
                    try:
                        record = sandbox.record()
                    except (RuntimeError, OSError):
                        # The teardown removes the CLI registration before
                        # the kill, so a surviving gateway's CLI pointer
                        # may be missing and the record read fails against
                        # a live port. Attempt one registration restore
                        # ONLY when the registration is actually missing
                        # (the pinned CLI rejects a duplicate 'gateway add'
                        # with "Gateway 'ci' already exists", so an
                        # unconditional restore burns ~18s of retries on
                        # the common intact-registration path and never
                        # reaches the read retry), then retry the read
                        # once regardless of the restore's outcome: the
                        # first failure may have been transient, and the
                        # retry is what closes the dead-end a missing
                        # registration left. A spawn-level OSError
                        # (PermissionError, EAGAIN, ENOMEM) is an
                        # unconfirmed read like any other, for the first
                        # failure and the retry alike.
                        # The probe propagates spawn-level OSError and
                        # undecodable output deliberately (gateway.is_running);
                        # here it is only the restore check, so an
                        # unconfirmed probe skips the restore (the read
                        # retry below still runs) instead of escaping the
                        # handler and masking the run's exit code.
                        try:
                            registration_missing = not gateway.is_running()
                        except (OSError, UnicodeDecodeError):
                            registration_missing = False
                        if registration_missing:
                            # is_running() answers False for "No gateway
                            # configured" - the registration-missing case -
                            # and for an unhealthy gateway; a restore can
                            # fix both.
                            try:
                                gateway._register()
                            except (OSError, subprocess.SubprocessError) as restore_err:
                                log.info(
                                    f"WARNING: restoring the CLI registration failed: {restore_err}"
                                )
                        try:
                            record = sandbox.record()
                        except (RuntimeError, OSError) as retry_err:
                            log.info(
                                "WARNING: could not read the existing sandbox record"
                                f" after the registration restore attempt: {retry_err}"
                            )
                            record_err = retry_err
                        else:
                            record_err = None
                    if record_err is not None:
                        log.info(
                            f"WARNING: could not read the existing sandbox record: {record_err}"
                        )
                        # An unconfirmed read is not yet a preserve or an
                        # abort: delete() returns success only when its own
                        # poll loop sees the not-found signature, so a
                        # successful delete is a confirmation of absence.
                        # Attempt the bounded delete with no id (no reclaim
                        # is possible without one). A CalledProcessError from
                        # the delete command is a different failure family
                        # (a dead gateway, a delete race, workspace authz)
                        # and propagates, like everywhere else.
                        keep_gateway = self._delete_and_reclaim(
                            record_id=None,
                            record_gone=False,
                            strict_reclaim=strict_reclaim,
                            preserved=preserved,
                            unconfirmed_read=record_err,
                        )
                    else:
                        if probe_failed:
                            log.info(
                                "WARNING: the gateway status probe failed;"
                                " using the bounded record read instead"
                            )
                        if record is None:
                            # Confirmed gone (the not-found signature), like
                            # the delete flow's read. A pending reclaim means
                            # the record's absence proves nothing about the
                            # containers: a gateway restarted mid-reclaim
                            # serves a fresh database while the stalled
                            # deletion's containers still carry the saved id.
                            # Confirm against the containers before clearing -
                            # the saved id is the only attribution left - and
                            # preserve the pending state when that cannot be
                            # done.
                            if not self._confirm_pending_reclaim_before_clear(
                                None, strict_reclaim=strict_reclaim
                            ):
                                # Preserved (non-strict): keep the gateway
                                # (strict raises inside the confirmation);
                                # _no_sandbox_to_stop() below would clear the
                                # sidecar this just re-saved.
                                keep_gateway = True
                            else:
                                self._cleanup_confirmed_this_run = True
                                self._no_sandbox_to_stop()
                        else:
                            # The gate read already ran, so the delete flow
                            # uses its id and does not read the record again.
                            stop_record_id = sandbox.record_id(record)
                            keep_gateway = self._delete_and_reclaim(
                                record_id=stop_record_id,
                                record_gone=False,
                                strict_reclaim=strict_reclaim,
                                preserved=preserved,
                            )
                else:
                    # exists() stays the best-effort gate: its boolean
                    # tolerance is part of the standalone contract, while
                    # the strict and preserved paths above need the bounded,
                    # signature-checked record read.
                    if sandbox.exists():
                        # Capture the record's id before the deletion; see setup().
                        # A capture failure other than the not-found signature must
                        # not abort the pre-delete flow: log it, keep record_id
                        # None, and let the handler below deal with it if the delete
                        # stalls. The not-found signature means the deletion
                        # finished after all.
                        record_gone = False
                        try:
                            record = sandbox.record()
                        except (RuntimeError, OSError) as record_err:
                            # A spawn-level OSError (PermissionError, EAGAIN,
                            # ENOMEM) must not escape stop() either: stop() runs
                            # unguarded at the very end of the run (cli.py), and an
                            # escaping exception would mask the agent's exit code.
                            log.info(
                                f"WARNING: could not read the existing sandbox record: {record_err}"
                            )
                            record = None
                        else:
                            record_gone = record is None
                        stop_record_id = sandbox.record_id(record)
                        keep_gateway = self._delete_and_reclaim(
                            record_id=stop_record_id,
                            record_gone=record_gone,
                            strict_reclaim=False,
                            preserved=False,
                        )
                    else:
                        self._cleanup_confirmed_this_run = True
                        self._no_sandbox_to_stop()
            elif not keep_gateway and not gateway_up:
                self._cleanup_confirmed_this_run = True
                self._no_sandbox_to_stop()
        finally:
            # keep_gateway is the signal for the paths that preserve inline;
            # the flag covers the paths that preserve by raising out of the
            # delete flow (the raise skips the keep_gateway assignment);
            # _pending_clear_failed covers the discharge points whose
            # on-disk sidecar unlink failed: the in-memory obligation is
            # gone, but the stale sidecar a retry would load aborts
            # through the socket record and the podman service the
            # teardown drops, so the teardown is skipped either way.
            if keep_gateway or self._gateway_preserved_for_reclaim or self._pending_clear_failed:
                if self._pending_clear_failed:
                    log.info(
                        "WARNING: the pending-reclaim state could not be"
                        " cleared on disk; the gateway is kept for a retry"
                    )
                # Tearing the gateway down would destroy the only record of
                # the id and make the leftovers permanently unattributable; a
                # retry setup() then takes the mid-deletion path and attempts
                # the reclaim again. The standalone best-effort backstop that
                # runs at the end of the run honors the same flag instead of
                # tearing the gateway down: it no longer destroys the record
                # the strict stop preserved, and keeps trying until a reclaim
                # confirms the leftovers are gone.
                log.section("Gateway left running with the wedged record for a retry to reclaim")
                if self._pending_clear_failed and strict_reclaim:
                    raise RuntimeError(
                        "the pending-reclaim state could not be cleared on"
                        " disk (the sidecar unlink failed); the gateway is"
                        " kept for a retry to reclaim"
                    )
            else:
                # Keep the podman service alive while an unconfirmed obligation is
                # recorded: the settlement reclaims through the recorded socket, and
                # killing the service makes every retry fail with connection refused,
                # aborting forever even though a fresh gateway.start() would be the
                # only fix. The teardown only runs once the obligation has cleared
                # (the branch above skips it otherwise), so this is normally False;
                # it is passed explicitly to keep the contract on the teardown site.
                # The service must also stay when the survivor branch below
                # is about to re-record an unconfirmed obligation: the flow
                # captured an id but did not confirm the cleanup (the plain
                # best-effort route that drops a failed reclaim), and the
                # re-recorded obligation's retry reclaims through the
                # recorded socket - killing the service now dead-ends that
                # retry with connection refused forever.
                keep_service = (
                    self._gateway_preserved_for_reclaim and not self._pending_reclaim_confirmed
                ) or (stop_record_id is not None and not self._cleanup_confirmed_this_run)
                stopped = gateway.stop(keep_podman_service=keep_service)
                if stopped:
                    # Kill the deferred service before the log line: the
                    # print raises on a closed stdout (BrokenPipeError), and
                    # stop() runs unguarded at the end of the run - the kill
                    # must not be skipped by a broken pipe.
                    if keep_service and not self._gateway_preserved_for_reclaim:
                        # The gateway stopped cleanly and the survivor branch
                        # below never ran, so no obligation was re-recorded:
                        # the service this teardown kept for the retry is no
                        # longer needed.
                        gateway._kill_podman_service()
                    log.section("Gateway stopped")
                else:
                    # The gateway survived the teardown: keep the pending state
                    # so a retry reclaims before any new gateway starts over
                    # it, instead of binding over a wedged process whose
                    # record still says Deleting. Raise only under the strict
                    # paths (the recovery contract: no new sandbox over an
                    # unconfirmed state); a plain standalone stop keeps the
                    # best-effort contract. The cleanup this run performed is
                    # recorded at its own confirmation state: True when the
                    # reclaim or the confirmed absence discharged the
                    # obligation, and - on the plain best-effort route, where
                    # a failed reclaim deliberately drops the obligation
                    # before the teardown - the cleanup is NOT confirmed, so
                    # the marker keeps the id this flow held as an
                    # unconfirmed obligation for the retry to reclaim.
                    self._gateway_preserved_for_reclaim = True
                    # Record the obligation honestly: the captured id (the
                    # attribution the retry reclaims by), confirmed only
                    # when this run's flow actually discharged the cleanup
                    # (a successful reclaim, a confirmed-absent record, a
                    # clean delete). The plain best-effort route that drops
                    # a failed obligation records it unconfirmed, so the
                    # retry reclaims rather than trusting a false flag.
                    self._save_pending_reclaim_state(
                        stop_record_id, containers_confirmed=self._cleanup_confirmed_this_run
                    )
                    log.section(
                        "The old gateway survived the teardown;"
                        " the recovery will be retried once it is gone"
                    )
                    if strict_reclaim:
                        raise RuntimeError(
                            "the old OpenShell gateway survived the teardown;"
                            " the recovery will be retried once it stops"
                        )

    def _no_sandbox_to_stop(self):
        _clear_sandbox_identity()
        self._gateway_preserved_for_reclaim = False
        self._clear_pending_reclaim_state()
        log.section("No sandbox to stop")

    def _delete_and_reclaim(
        self,
        *,
        record_id: str | None,
        record_gone: bool,
        strict_reclaim: bool,
        preserved: bool,
        unconfirmed_read: BaseException | None = None,
    ) -> bool:
        """Delete the sandbox and handle a stalled cleanup; return keep_gateway.

        *record_gone* (the not-found signature at the pre-delete read) means
        the deletion finished after all; the delete is not attempted at all
        and the identity is cleared like every other stop path. *record_id*
        is what the reclaim attributes the leftover containers to. *preserved*
        is the value of
        ``_gateway_preserved_for_reclaim`` at the top of the calling stop():
        a standalone run honoring a preserve an earlier strict stop recorded
        keeps the gateway on an unconfirmable failure instead of tearing it
        down (a strict run additionally re-raises). *unconfirmed_read* is
        the error of a pre-delete record read that failed (set only on the
        path where the read failed and the delete ran without an id): a
        stalled delete then reaches the same unconfirmable-capture outcome
        an unconfirmed read used to give directly: a strict run raises the
        'could not be confirmed' error chained from the read failure, a
        flag-honoring standalone run preserves the gateway without
        re-raising. A successful delete confirms absence in both cases. A
        CalledProcessError from the delete command is a different failure
        family and propagates unchanged.
        """
        keep_gateway = False
        if record_gone:
            # The pre-delete read already reported the not-found
            # signature, so the deletion finished after all. Deleting a
            # confirmed-absent record would surface the CLI's not-found
            # error as a CalledProcessError - a different failure family
            # that stop() deliberately does not swallow - so confirmed
            # absence is handled without a delete, mirroring setup()'s
            # confirmed-absence routing. A pending id is a separate
            # obligation: confirm its containers before clearing the
            # pending state, exactly like the other confirmation points.
            if not self._confirm_pending_reclaim_before_clear(
                record_id, strict_reclaim=strict_reclaim
            ):
                return True
            _clear_sandbox_identity()
            self._gateway_preserved_for_reclaim = False
            self._clear_pending_reclaim_state()
            self._cleanup_confirmed_this_run = True
            log.info("  The sandbox record is gone: the deletion finished after the wait deadline.")
            return keep_gateway
        # A null-id pending obligation whose retry recovered the record's
        # id is persisted BEFORE the delete: the delete erases the record
        # that supplied the id, and an interrupt during the (up to 120s)
        # delete must not leave an unattributable null-id marker that the
        # next stop would discharge. The save is best effort like every
        # other; the confirmation helper's own persist becomes idempotent.
        if (
            self._gateway_preserved_for_reclaim
            and self._pending_reclaim_id is None
            and not self._pending_reclaim_confirmed
            and record_id is not None
        ):
            self._save_pending_reclaim_state(record_id, containers_confirmed=False)
        try:
            sandbox.delete()
        except RuntimeError as err:
            # A stalled cleanup must not flip a finished run's exit
            # code. On the standalone paths the gateway is stopped
            # right below, so its record of the sandbox goes with it
            # and the next setup() starts from a fresh gateway; with
            # strict_reclaim, the gateway is kept running instead (see
            # the finally below) so the wedged record stays available
            # for a retry to reclaim. While the gateway is still
            # running and still serves the record, attempt the same
            # reclaim the setup() recovery path runs: with
            # strict_reclaim (setup()'s config-change path, which
            # continues to a new gateway and a new sandbox), an
            # unconfirmed reclaim is re-raised instead of only
            # logged; standalone stop() honoring the preserved flag
            # keeps the gateway without re-raising, and a plain
            # standalone run keeps the best-effort contract: a failure
            # is logged, never re-raised.
            log.info(f"Sandbox deletion did not finish: {err}\n{_STALLED_DELETE_NOTE}")
            if record_id is None:
                log.info(
                    "  Reclaim attempt in stop() failed: the sandbox id"
                    " could not be captured before the delete;"
                    " the cleanup cannot be confirmed"
                )
                log.info("  Leftover sandbox containers may remain untracked")
                if strict_reclaim or preserved:
                    keep_gateway = True
                    self._gateway_preserved_for_reclaim = True
                    self._save_pending_reclaim_state(None, containers_confirmed=False)
                    if strict_reclaim:
                        if unconfirmed_read is not None:
                            # The pre-delete read failed, so the delete ran
                            # without an id and stalled: absence is still
                            # unconfirmable, the same outcome the read
                            # failure used to give directly.
                            raise RuntimeError(
                                "the OpenShell sandbox state could not be confirmed; the"
                                " cleanup cannot be confirmed and the containers cannot be"
                                " attributed to the stalled sandbox"
                            ) from unconfirmed_read
                        raise RuntimeError(
                            "sandbox deletion did not finish and the sandbox id"
                            " could not be captured before the delete; the"
                            " cleanup cannot be confirmed and the containers"
                            " cannot be attributed to the stalled sandbox"
                        ) from err
                    # A standalone run honoring the preserved flag keeps the
                    # gateway instead of tearing it down: the wedged record is
                    # the only surviving attribution of the leftovers.
            else:
                # Record the preserve BEFORE the reclaim, mirroring the
                # direct path in setup(): an interrupt (BaseException)
                # during the call skips the handlers below, and stop()'s
                # finally must then keep the gateway instead of tearing
                # it down with the cleanup unconfirmed. The confirmation
                # path clears it.
                self._gateway_preserved_for_reclaim = True
                self._save_pending_reclaim_state(record_id, containers_confirmed=False)
                try:
                    reclaimed = sandbox.reclaim_stalled_containers(record_id)
                # OSError (e.g. PermissionError from the podman calls)
                # must not escape stop() either: stop() runs unguarded
                # at the very end of the run (cli.py), and an escaping
                # exception would mask the agent's exit code.
                except (RuntimeError, OSError) as reclaim_err:
                    log.info(f"  Reclaim attempt in stop() failed: {reclaim_err}")
                    log.info("  Leftover sandbox containers may remain untracked")
                    if strict_reclaim or preserved:
                        keep_gateway = True
                        self._gateway_preserved_for_reclaim = True
                        self._save_pending_reclaim_state(record_id, containers_confirmed=False)
                        if strict_reclaim:
                            raise
                        # A standalone run honoring the preserved flag keeps
                        # the gateway so a retry can attribute the leftovers;
                        # no re-raise: the run's exit code stands.
                    else:
                        # A plain standalone run keeps the best-effort
                        # contract: the unconditional pre-set above does
                        # not apply, so clear it and let teardown proceed.
                        self._gateway_preserved_for_reclaim = False
                        self._clear_pending_reclaim_state()
                else:
                    # The reclaim reported, so the leftovers are confirmed
                    # attributed (removed, or none): a preserve recorded by
                    # an earlier strict stop is satisfied, and teardown
                    # proceeds. A pending id, if any, is a separate
                    # obligation - a replacement record under the same name
                    # must not clear it - so confirm it too before
                    # clearing the pending state.
                    if not self._confirm_pending_reclaim_before_clear(
                        record_id, strict_reclaim=strict_reclaim, just_reclaimed=record_id
                    ):
                        keep_gateway = True
                    else:
                        self._gateway_preserved_for_reclaim = False
                        self._clear_pending_reclaim_state()
                        self._cleanup_confirmed_this_run = True
                    if reclaimed:
                        log.info(
                            "  Stopped and removed the stalled sandbox's containers"
                            f" by label: {', '.join(reclaimed)}"
                        )
                    else:
                        log.info("  The stalled sandbox left no containers behind.")
        else:
            if self._confirm_pending_reclaim_before_clear(record_id, strict_reclaim=strict_reclaim):
                _clear_sandbox_identity()
                self._gateway_preserved_for_reclaim = False
                self._clear_pending_reclaim_state()
                self._cleanup_confirmed_this_run = True
                log.section("Sandbox deleted")
            else:
                keep_gateway = True
        return keep_gateway

    def _clear_workdir_parts(self, parts: tuple[str, ...]) -> bool:
        """Also remove the file from the sandbox's copy of the workdir.

        The agent's writes live in the sandbox and come back with the
        post-run download, so a host-side unlink alone would leave the
        sandbox's file to be restored. A reused sandbox keeps files from
        earlier runs even when the workdir is uploaded again, so the
        sandbox-side removal happens before the agent decision that the
        file evidences, not at upload time. The base hands over
        already-validated components, so the sandbox command cannot be
        given an absolute or traversing path. Best effort, like the base,
        but the return value tells the router whether the sandbox copy is
        really gone, so a failed removal can distrust the file instead of
        trusting a stale rating.
        """
        host_reason = unlink_parts(self.workdir, parts)
        if host_reason is not None:
            log.info(f"WARNING: {loggable('/'.join(parts))} could not be cleared: {host_reason}")
        try:
            result = sandbox.exec_python(
                "clear workdir file",
                _CLEAR_FILE_SCRIPT,
                [self._sandbox_workdir(), "/".join(parts)],
            )
        except Exception as exc:
            log.info(
                f"WARNING: {loggable('/'.join(parts))} could not be cleared in the sandbox: {exc}"
            )
            return False
        if result.returncode != 0 or "CLEARED" not in (result.stdout or "").split():
            log.info(f"WARNING: {loggable('/'.join(parts))} could not be cleared in the sandbox")
            return False
        return host_reason is None

    def run(
        self,
        prompt,
        model,
        streaming=True,
        otel_port=None,
        otel_rate_file=None,
        extra_args=None,
        traceparent=None,
        effort=None,
    ):
        env = self._merged_env()
        auth_mode = self.harness.auth_mode_for_env(env)
        self.validation_records = ()
        self.discard_records = ()
        self._validation_ran = False
        if self._agent_phase_pending:
            # An earlier switch back to the agent phase failed (after
            # validation, say): no credential reaches the sandbox, and no
            # agent starts, until it succeeds. Raises otherwise.
            log.info("The sandbox is not in the agent phase; switching it before the agent")
            self._set_egress_phase("agent")
        self._write_env_script(
            model,
            otel_port,
            otel_rate_file,
            traceparent=traceparent,
            env=env,
            auth_mode=auth_mode,
            effort=effort,
        )
        otel_endpoint = f"http://{_OPENSHELL_HOST}:{otel_port}" if otel_port else None
        agent_args = self.harness.build_args(
            prompt,
            model,
            extra_args,
            otel_endpoint=otel_endpoint,
            externally_sandboxed=True,
        )

        workdir_name = os.path.basename(self.workdir)
        sandbox_workdir = f"/sandbox/{workdir_name}"
        cmd = self._agent_command(sandbox_workdir, agent_args)
        self._restore_discarded()

        # The download below copies the sandbox's .git over the host repo, and
        # the agent can write that .git. Only the host can write the workdir
        # until then, so snapshot it here and restore it after the download.
        self._snapshot_host_git()

        stop_keepalive = threading.Event()
        keepalive: threading.Thread | None = None

        # The token-lapse race only affects the OpenShell gateway's minted
        # Vertex credential; the API-key auth path is unaffected.
        if auth_mode == "vertex":
            log.section("Starting GCP token keepalive")
            keepalive = threading.Thread(
                target=_token_keepalive, args=(stop_keepalive,), daemon=True
            )
            keepalive.start()

        try:
            proc = sandbox.exec_cmd_streaming(cmd)

            rc, stream_complete = self._process_stream(proc, streaming)
            self._wait_for_otel_flush(otel_port)

            # Repo code runs again here, after the agent: only with the
            # credential files deleted, under the validate phase. Then the
            # discarded paths go, so they are not downloaded.
            switched = False
            if self.validate_after_run:
                switched = self._run_validation()
            if not switched:
                # No phase switch killed the agent's leftovers; one could
                # otherwise keep writing the workdir the download delivers.
                self._stop_leftovers_before_download()
            self._discard_before_download()

            log.section("Downloading workdir")
            try:
                sandbox.download(sandbox_workdir, self.workdir)
            finally:
                # The download brings the sandbox's _run back too; the host's
                # records win over anything written there.
                self._write_run_records()

            rc = self._resolve_exit_code(rc, stream_complete)
            return rc
        finally:
            stop_keepalive.set()
            if keepalive:
                keepalive.join(timeout=5)
            self._restore_host_git(release=True)

    def _profile_script_lines(self, earlier: list[str]) -> list[str]:
        """The env script's toolchain and profile ``env`` exports, which follow *earlier*.

        A profile name that *earlier* exports, or that the caller passed in
        ``extra_env``, is left out, so agentic-ci's value is the one in
        effect; the profile's names are validated against the reserved
        names, so this only catches what that list misses.
        """
        lines = self.toolchain_env.script_lines()
        profile = self.sandbox_profile
        if profile is None or not profile.env:
            return lines
        taken = {m.group(1) for line in earlier if (m := _EXPORT_RE.match(line))}
        taken.update(self._extra_env)
        dropped = sorted(name for name in profile.env if name in taken)
        if dropped:
            log.detail("profile env not exported", ", ".join(dropped))
            log.info(
                f"WARNING: {len(dropped)} profile env variable(s) not exported to the agent: "
                "agentic-ci sets them"
            )
        lines.extend(
            f"export {key}={shlex.quote(value)}"
            for key, value in profile.env.items()
            if key not in taken
        )
        return lines

    def _write_env_script(
        self,
        model,
        otel_port=None,
        otel_rate_file=None,
        traceparent=None,
        env=None,
        auth_mode=None,
        effort=None,
    ):
        """Write env vars to a script inside the sandbox, sourced before the agent runs.

        Uses the harness's native env script (Vertex AI vars, API key, and
        OTEL vars). Provider credentials arrive as gateway-injected
        placeholders in the sandbox environment, so the script only wires
        the harness to them. The harness handles OTEL endpoint configuration
        using the gateway host address.
        """
        env = self._merged_env() if env is None else env
        auth_mode = self.harness.auth_mode_for_env(env) if auth_mode is None else auth_mode
        script_env = env
        if auth_mode == "openai":
            # The provider already sets OPENAI_API_KEY in the sandbox to an
            # OpenShell placeholder, and the proxy swaps it for the real key
            # only on requests to api.openai.com. Exporting the real key here
            # would also land in $CODEX_HOME/auth.json via codex login, where
            # any later sandbox process could read it.
            script_env = {k: v for k, v in env.items() if k not in _OPENAI_CREDENTIAL_ENV_VARS}
        lines = self.harness.build_env_script_lines(
            otel_port=otel_port,
            traceparent=traceparent,
            env=script_env,
        )
        if otel_port:
            # The harness sets the OTel endpoint to 10.200.0.1 (the gateway IP
            # used by the Podman backend). OpenShell sandboxes can't reach that
            # address — they resolve the host via host.openshell.internal.
            lines.append(f"export OTEL_EXPORTER_OTLP_ENDPOINT=http://{_OPENSHELL_HOST}:{otel_port}")
        if not otel_port and self.harness.name == "Claude Code":
            lines.append("export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1")

        if auth_mode == "vertex":
            max_retries = env.get("CLAUDE_CODE_MAX_RETRIES", _DEFAULT_MAX_RETRIES)
            lines.append(f"export CLAUDE_CODE_MAX_RETRIES={shlex.quote(max_retries)}")

        for key, val in self._extra_env.items():
            if auth_mode == "openai" and key in _OPENAI_CREDENTIAL_ENV_VARS:
                continue
            # Exported below from *effort*, so the agent only sees the effort in effect.
            if key == AGENT_EFFORT_ENV_VAR:
                continue
            lines.append(f"export {key}={shlex.quote(val)}")

        lines.append(f"export AGENT_MODEL={shlex.quote(model)}")
        if effort is not None:
            lines.append(f"export {AGENT_EFFORT_ENV_VAR}={shlex.quote(effort)}")

        lines.extend(
            [
                "if command -v agentic-ci >/dev/null 2>&1; then",
                "    agentic-ci enable-plugins",
                "fi",
            ]
        )
        # After enable-plugins, so the lookup sees only the plugins the agent gets.
        lines.extend(self.harness.skill_dir_script_lines(self.skill_name))

        # The toolchain variables and the profile's env (which the setup steps
        # and validate commands get too) come last, after every command the
        # script runs, so they reach the agent and never agentic-ci's own
        # commands. Both are empty without a profile.
        lines.extend(self._profile_script_lines(lines))

        script = "\n".join(lines) + "\n"

        with tempfile.NamedTemporaryFile(
            mode="w", prefix="agentic-ci-env-", suffix=".sh", delete=False
        ) as f:
            f.write(script)
            local_path = f.name

        sandbox.upload(local_path)
        sandbox.exec_cmd(
            ["bash", "-c", f"mv {shlex.quote(os.path.basename(local_path))} {self._ENV_SCRIPT}"]
        )
        os.unlink(local_path)
